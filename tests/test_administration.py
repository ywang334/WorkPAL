"""End-to-end account controls with the same isolated DB and native sandbox as chat."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from packages.adapters.administration import invites
from packages.adapters.token_usage import observe, token_count
from tests.test_chat_instructions import native as native_fixture
from tests.test_chat_instructions import start, steer
from tests.test_lychee import post
from tests.test_lychee import site as lychee_fixture
from tests.test_office_platform import (
    PASSWORD,
    headers,
    login,
    register,
    wait_execution,
)
from tests.test_office_platform import (
    office as office_fixture,
)

native, office, site = native_fixture, office_fixture, lychee_fixture

ADMIN = "/api/v1/admin"


def write(c, path, body=None, method="POST"):
    return c.request(method, ADMIN + path, json=body, headers=headers(c))


def overview(c):
    response = c.get(ADMIN + "/overview")
    assert response.status_code == 200, response.text
    return response.json()


def join(c, name, code=None):
    payload = dict(username=name, display_name=name, password=PASSWORD)
    if code is not None:
        payload["registration_code"] = code
    return c.post("/api/v1/auth/register", headers=headers(c), json=payload)


def control(c, eid, action, source="chat"):
    r = write(c, "/tasks/" + eid, dict(source=source, action=action))
    assert r.status_code == 200, r.text


def test_code_policy_race_and_access(office):
    app, c = office
    anon = TestClient(app)
    assert join(anon, "nocode").status_code == 422
    assert join(anon, "invalid", "zz").status_code == 422
    assert c.post(ADMIN + "/invitations", json={}).status_code == 403
    g = write(c, "/groups", dict(name="研发", concurrency=2, storage_gb=3)).json()["id"]
    assert write(c, "/groups", dict(name=" 研发 ")).status_code == 409
    assert write(c, "/groups", dict(name="测试", concurrency=0)).status_code == 422
    codes = write(c, "/invitations", dict(group_id=g, count=3, days=1)).json()["codes"]
    snap = overview(c)
    assert all(code not in str(snap) for code in codes)
    assert "password_hash" not in str(snap) and "digest" not in str(snap)
    assert write(c, "/groups/" + g, method="DELETE").status_code == 409

    def claim(i):
        return join(TestClient(app), "tester" + str(i), codes[0]).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, range(2))) == [201, 422]
    assert join(anon, "admin", codes[1]).status_code == 409
    uid = join(anon, "test-user", codes[1]).json()["id"]
    login(anon, "test-user")
    assert anon.get(ADMIN + "/overview").status_code == 403
    assert anon.get(ADMIN + "/users/" + uid + "/usage").status_code == 403
    for path, payload in [
        ("/invitations", {}),
        ("/groups", {"name": "foo"}),
        ("/tasks/x", dict(action="cancel", source="chat")),
    ]:
        assert write(anon, path, payload).status_code == 403

    def member():
        return next(u for u in overview(c)["users"] if u["id"] == uid)

    assert member()["effective_concurrency"] == 2 and member()["effective_storage_gb"] == 3
    assert member()["group_id"] == g
    assert anon.get("/api/v1/storage").json()["quota_bytes"] == 3 * 1024**3
    assert write(c, "/users/" + uid + "/policy", dict(group_id=g, concurrency=1), "PUT").is_success
    assert write(
        c, "/groups/" + g, dict(name="研究所", concurrency=4, storage_gb=7), "PUT"
    ).is_success
    assert member()["effective_concurrency"] == 1 and member()["effective_storage_gb"] == 7
    assert anon.get("/api/v1/storage").json()["quota_bytes"] == 7 * 1024**3
    assert write(c, "/membership", dict(members=[uid], group_id=None), "PUT").is_success
    assert member()["effective_concurrency"] == 1 and member()["group_id"] is None
    key = next(r["id"] for r in snap["invitations"] if r["suffix"] == codes[2][-4:])
    assert write(c, "/invitations/" + key, method="DELETE").is_success
    assert join(anon, "others", codes[2]).status_code == 422
    code = write(c, "/invitations", {}).json()["codes"][0]
    with app.state.db.engine.begin() as db:
        db.execute(invites.update().values(expires=0))
    assert join(anon, "expired", code).status_code == 422
    assert (
        write(c, "/users/" + app.state.platform.admin_id(), {"disabled": True}, "PATCH").status_code
        == 409
    )


def test_queue_holds_and_disable(office):
    app, c = office

    async def never(*args):
        await asyncio.Event().wait()

    app.state.chat.client.chat_turn = never
    member = TestClient(app)
    owner = register(member, "member")["id"]
    group = write(c, "/groups", dict(name="一组", concurrency=1)).json()["id"]
    assert write(c, "/membership", dict(members=[owner], group_id=group), "PUT").is_success
    first = start(member, "first")[1]

    def state(key):
        return member.get("/api/v1/executions/" + key).json()["status"]

    def await_running(key):
        for _ in range(100):
            if state(key) == "running":
                return
            time.sleep(0.05)
        raise AssertionError(state(key))

    await_running(first)
    second = start(member, "second")[1]
    assert state(second) == "queued"
    control(c, second, "pause")
    control(c, first, "cancel")
    assert state(first) == "cancelled" and state(second) == "paused"
    control(c, second, "resume")
    await_running(second)
    third = start(member, "third")[1]
    assert state(second) == "running" and state(third) == "queued"
    assert write(
        c, "/users/" + owner + "/policy", dict(group_id=group, concurrency=2), "PUT"
    ).is_success
    for _ in range(80):
        if state(third) == "running":
            break
        time.sleep(0.05)
    assert state(third) == "running"
    control(c, third, "pause")
    assert steer(member, third, "more").status_code == 409
    assert (
        write(member, "/tasks/" + third, {"action": "resume", "source": "chat"}).status_code == 403
    )
    assert write(c, "/users/" + owner, dict(disabled=True), "PATCH").is_success
    assert member.get("/api/v1/conversations").status_code == 401
    assert not overview(c)["tasks"]
    assert write(c, "/users/" + owner, dict(disabled=False), "PATCH").is_success
    assert member.get("/api/v1/conversations").status_code == 401
    login(member, "member")
    assert state(third) == state(second) == "cancelled"


def test_pause_real_sandbox(native):
    app, c, started, proceed, seen = native
    _, eid = start(c, "测试暂停")
    assert started.wait(25)
    control(c, eid, "pause")
    proceed.set()
    time.sleep(0.6)
    assert c.get("/api/v1/executions/" + eid).json()["status"] == "paused"
    control(c, eid, "resume")
    assert wait_execution(c, eid)["status"] == "succeeded"
    assert overview(c)["users"][0]["tokens"] >= 50
    assert overview(c)["users"][0]["tokens"] % 50 == 0


def test_tokens(office):
    app, c = office
    owner = app.state.platform.admin_id()
    for total in (12, 40, 40, 1):
        observe(
            app.state.db.engine,
            owner,
            dict(role="assistant", id="abc", tokens={"total": total, "output": 7}),
        )
    assert token_count(dict(input=3, output=5, reasoning=1, cache={"read": 2})) == 11
    assert overview(c)["users"][0]["tokens"] == 40
    assert c.get(ADMIN + "/users/" + owner + "/usage").json()[0]["tokens"] == 40


def test_lychee_account_activity(site, monkeypatch, tmp_path):
    (tmp_path / "lychee-corpus").mkdir()
    with TestClient(site) as c:
        user = site.state.platform.initialize_admin("admin", "管理员", PASSWORD)["id"]
        login(c)
        service = site.state.lychee_service
        project = service.list_projects()[0]["id"]

        def create():
            return post(c, f"/projects/{project}/sessions", title="测试").json()["data"]["id"]

        first, second = create(), create()
        monkeypatch.setattr(service.sessions, "schedule", lambda *a: None)

        def send(sid):
            snap = service.get_session_snapshot(sid)
            return post(
                c,
                f"/sessions/{sid}/messages",
                content="hello",
                expected_revision=snap["session"]["revision"],
            )

        assert write(c, "/users/" + user + "/policy", dict(concurrency=1), "PUT").is_success
        r = send(first)
        assert r.status_code == 202, r.text
        assert send(second).status_code == 409
        task = overview(c)["tasks"][0]
        assert task["source"] == "lychee"
        with service._connection(write=True) as db:
            db.execute(
                "UPDATE run_details SET usage_json=? WHERE id=?",
                ('{"input_tokens":10,"output_tokens":15}', task["id"]),
            )
        assert overview(c)["users"][0]["tokens"] == 25
        control(c, task["id"], "pause", "lychee")
        assert overview(c)["tasks"][0]["status"] == "stopping"
        service.sessions.interrupt(first, task["id"], "TEST_INTERRUPT")
        assert overview(c)["tasks"][0]["status"] == "paused"
        assert send(first).status_code == 409
        control(c, task["id"], "resume", "lychee")
        next_id = overview(c)["tasks"][0]["id"]
        assert next_id != task["id"]
        assert send(second).status_code == 409
        control(c, next_id, "cancel", "lychee")
        service.sessions.interrupt(first, next_id, "TEST_INTERRUPT")
        assert not overview(c)["tasks"]
        assert send(second).status_code == 202


def test_cancel_frozen_guest(native):
    app, c, started, proceed, _ = native
    _, eid = start(c, "暂停后终止")
    assert started.wait(25)
    control(c, eid, "pause")
    control(c, eid, "cancel")
    proceed.set()
    assert wait_execution(c, eid)["status"] == "cancelled"
    assert not app.state.chat.guests and not app.state.chat.pauses
    assert not overview(c)["tasks"]


def test_import_existing_history_once(office):
    import sqlite3

    from packages.adapters.storage import settings
    from packages.adapters.token_usage import import_history

    app, c = office
    owner = app.state.platform.admin_id()
    path = app.state.chat.sessions.history_path(owner, "history")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE message(id text,time_created integer,data text)")
    db.execute(
        "INSERT INTO message VALUES ('old', 1735732800000, ?)",
        ('{"role":"assistant","tokens":{"input":250,"output":11}}',),
    )
    db.commit()
    db.close()
    with app.state.db.engine.begin() as conn:
        conn.execute(settings.delete().where(settings.c.key == "admin.usage.history"))
    import_history(app.state.platform)
    path.unlink()
    import_history(app.state.platform)
    assert overview(c)["users"][0]["tokens"] == 261
    assert c.get(ADMIN + "/users/" + owner + "/usage").json() == [
        {"day": "2025-01-01", "tokens": 261, "source": "chat"}
    ]


def test_pause_during_native_command(native):
    app, c, _, proceed, seen = native
    proceed.set()
    _, key = start(c, "检查文件")
    for _ in range(300):
        status = c.get("/api/v1/executions/" + key).json()
        if any(e["label"] == "正在沙箱中执行命令" for e in status["events"]):
            break
        time.sleep(0.05)
    else:
        raise AssertionError(status)
    control(c, key, "pause")
    requests = len(seen)
    time.sleep(2.3)
    assert len(seen) == requests
    control(c, key, "resume")
    result = wait_execution(c, key)
    assert result["status"] == "succeeded", result
    assert c.get(result["files"][0]["download_url"]).content == b"preserved\n"


def test_upgrade_keeps_accounts_sessions_and_data(tmp_path):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from packages.adapters.administration import effective
    from packages.adapters.platform_store import Platform
    from packages.adapters.storage import Store
    from packages.workpal import configuration

    db = Store(tmp_path)
    try:
        config = Config()
        config.set_main_option(
            "script_location", str(Path(__file__).resolve().parents[1] / "migrations")
        )
        config.attributes["engine"] = db.engine
        command.downgrade(config, "0015")
        assert not inspect(db.engine).has_table("platform_usage")
        platform = Platform(db, tmp_path)
        user = platform.create_user("legacy", "原有成员", PASSWORD)
        cookie, _, _ = platform.login("legacy", PASSWORD)
        db.migrate()
        assert platform.session(cookie)[0]["id"] == user["id"]
        with db.engine.connect() as conn:
            row = conn.execute(effective()).one()
            assert row.effective_concurrency == configuration()["scheduling"]["per_user"]
            assert (
                row.effective_storage_gb == configuration()["user_management"]["storage_quota_gb"]
            )
    finally:
        db.close()


def test_research_and_chat_share_one_limit(site, tmp_path, monkeypatch):
    from packages.adapters.platform_store import executions
    from packages.contracts.common import now, uid

    (tmp_path / "lychee-corpus").mkdir()
    with TestClient(site) as c:
        owner = site.state.platform.initialize_admin("admin", "管理员", PASSWORD)["id"]
        login(c)
        chat = site.state.chat
        service = site.state.lychee_service
        project = service.list_projects()[0]["id"]
        sid = post(c, f"/projects/{project}/sessions", title="并发测试").json()["data"]["id"]
        monkeypatch.setattr(service.sessions, "schedule", lambda *args: None)
        assert write(c, "/users/" + owner + "/policy", {"concurrency": 1}, "PUT").is_success
        task = uid()
        with chat.p.engine.begin() as conn:
            conn.execute(
                executions.insert().values(
                    id=task,
                    owner_id=owner,
                    status="queued",
                    data={"created_at": now(), "conversation_id": uid()},
                )
            )

        def send():
            revision = service.get_session_snapshot(sid)["session"]["revision"]
            return post(c, f"/sessions/{sid}/messages", content="hello", expected_revision=revision)

        assert chat.scheduler.claim()["id"] == task
        assert send().status_code == 409
        chat.scheduler.slots.pop(task)
        with chat.p.engine.begin() as conn:
            conn.execute(executions.update().where(executions.c.id == task).values(status="queued"))
        response = send()
        assert response.status_code == 202, response.text
        assert not chat.scheduler.claim()
        assert overview(c)["users"][0]["occupied"] == 1
        service.sessions.interrupt(sid, response.json()["data"]["run_id"], "TEST_INTERRUPT")
        assert chat.scheduler.claim()["id"] == task
