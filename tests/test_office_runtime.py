"""Cross-boundary regressions for native transport, isolation and recovery."""

import asyncio
import json
import threading
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.orchestrator.chat_service import ChatService
from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.chat_sessions import receipts, turns
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.platform_store import executions, messages
from packages.contracts.common import uid
from packages.contracts.office import AssistantToolCall
from packages.domain.core import DomainError
from packages.site_settings import resolve_settings, site_settings
from packages.workpal import configuration
from tests.workspace import sample_turn
from tests.fakes import FakeClient
from tests.test_office_conversion_review import conversation, turn
from tests.test_office_platform import PASSWORD, headers, login, register, upload, wait_execution
from tests.test_office_platform import office as office_fixture

office = office_fixture


def test_site_configuration_is_sparse_and_preserves_real_overrides():
    source = {
        "models": {"services": [{"id": "x"}]},
        "chat": {
            "task_seconds": 1,
            "tool_calls": 1,
            "file_bytes": 1234,
            "message_chars": 3,
            "history_messages": 10,
        },
        "workflows": {"source_bytes": 4086},
        "office_limits": {"worker_output_bytes": 2048},
        "code_execution": {"enabled": False},
    }
    result = site_settings(source)
    assert result == {
        "uploads": {"file_bytes": 1234},
        "engineering": {"source_bytes": 4086},
        "tools": {"worker_output_bytes": 2048},
        "code_execution": {"enabled": False},
    }
    settings = resolve_settings(result)
    assert not {"chat", "office_limits", "workflows"} & settings.keys()
    assert site_settings(settings) == result
    with pytest.raises(ValueError):
        resolve_settings({"scheduling": {"per_model": 0}})


def test_disabled_modules_have_no_workers_or_endpoints(tmp_path, monkeypatch):
    monkeypatch.setitem(
        configuration(), "modules", dict.fromkeys(configuration()["modules"], False)
    )
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient)
    with TestClient(app) as c:
        app.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(c)
        assert not app.state.workflow.engines
        assert not any((app.state.engine, app.state.tuning, app.state.st_code, app.state.live))
        assert not any(c.get("/api/v1/auth/me").json()["modules"].values())
        for path in (
            "scheduler",
            "runs",
            "tuning-runs",
            "st-runs",
            "requirements/tasks",
            "pipeline/tasks",
        ):
            error = c.get("/api/v1/" + path)
            assert error.status_code == 404 and error.json()["error"]["code"] == "MODULE_DISABLED"
        assert c.get("/api/v1/health").json()["ready"]
        app.state.client.chat_turn = AsyncMock(return_value="你好")
        assert turn(c, conversation(c), "早上好")["result"]["message"] == "你好"


def submit(c, cid, label, key=None):
    return c.post(
        f"/api/v1/conversations/{cid}/messages", headers=headers(c, key), json={"content": label}
    )


@pytest.mark.parametrize("capacity", [1, 2])
def test_concurrent_accounts_one_job_per_chat_independent_tool_and_cancel(office, capacity):
    app, c = office
    engine = app.state.chat
    engine.scheduler.limits = {**engine.scheduler.limits, "per_model": capacity}
    started = threading.Event()

    async def reply(snapshot, message, *args):
        if message["content"] == "A":
            started.set()
            await asyncio.Event().wait()
        result = await sample_turn(engine, args[1], "run_python", {"code":"print(6*7)"})
        assert result["stdout"].strip() == "42"
        return "B完成"

    app.state.client.chat_turn = reply
    chat = conversation(c)
    first = submit(c, chat, "A", "send-A").json()["id"]
    assert started.wait(4)
    assert submit(c, chat, "A", "send-A").json()["id"] == first
    assert submit(c, chat, "another").status_code == 409
    register(c, "bobby")
    assert c.get("/api/v1/executions/" + first + "/output").status_code == 404
    second = submit(c, conversation(c), "B").json()["id"]
    calc = c.post(
        "/api/v1/tool-executions",
        headers=headers(c),
        json={"tool": "calculate", "arguments": {"expression": "6*7"}},
    )
    assert calc.status_code in (404, 405)
    if capacity == 2:
        assert wait_execution(c, second)["status"] == "succeeded"
    else:
        assert c.get("/api/v1/executions/" + second).json()["status"] == "queued"
    login(c)
    assert c.get("/api/v1/executions/" + first).json()["status"] == "running"
    assert (
        c.post("/api/v1/executions/" + first + "/cancel", headers=headers(c)).json()["status"]
        == "cancelled"
    )
    login(c, "bobby")
    assert wait_execution(c, second)["status"] == "succeeded"
    stream = c.get("/api/v1/executions/" + second + "/output")
    frames = [
        json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")
    ]
    assert frames[-1]["execution"]["status"] == "succeeded" and second not in engine.feed.listeners


def native_response(parent, session="ses_one", text="完成"):
    return {
        "info": {
            "role": "assistant",
            "agent": "assistant",
            "parentID": parent,
            "id": "msg_" + uid(),
            "sessionID": session,
            "time": {"completed": 1},
            "finish": "stop",
        },
        "parts": [{"type": "text", "text": text}, {"type": "reasoning", "text": "private"}],
    }


@pytest.mark.parametrize("mismatch", [False, True])
def test_restart_recovers_only_confirmed_current_response_without_sending(tmp_path, mismatch):
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    with TestClient(app) as c:
        owner = app.state.platform.initialize_admin("admin", "管理员", PASSWORD)["id"]
        login(c)
        cid = conversation(c)
        eid = submit(c, cid, "确认当前回复").json()["id"]
        engine = app.state.chat
        engine.update(eid, "running", session_id="ses_one")
        snap = engine.resources.snapshot("builtin-agent-general-assistant", 1, owner)
        binding = engine.sessions.bind(owner, cid, snap, eid)
        engine.sessions.record(binding, "ses_one")
        native = OpenCodeClient(Settings(provider="test", model="test"))
        native.version = "1.18.31"
        native.api = AsyncMock(side_effect=AssertionError("must not send"))
        native.latest = AsyncMock(
            return_value=native_response("other" if mismatch else binding["message_id"])
        )
        try:
            restored = ChatService(app.state.platform, native)
            c.portal.call(restored.recovery.run)
            c.portal.call(restored.recovery.run)
            result = restored.info(eid, owner)
            assert result.status == ("interrupted" if mismatch else "succeeded")
            history = c.get(f"/api/v1/conversations/{cid}/messages").json()["items"]
            assert len(history) == (1 if mismatch else 2)
            if not mismatch:
                assert history[-1]["content"] == "完成"
            native.api.assert_not_awaited()
        finally:
            c.portal.call(native.close)


def test_native_session_reuse_and_deletion_keep_shared_uploads(office):
    app, c = office
    native = OpenCodeClient(Settings(provider="test", model="test"))
    native.ready = True
    native.verify_assistant = AsyncMock(return_value=True)
    native.create_session = AsyncMock(side_effect=["ses_one", "ses_two"])
    native.delete_session = AsyncMock()
    posts = []

    async def api(method, path, **kw):
        if method == "GET":
            return {"id": path.split("/")[-1]}
        request = kw["json"]
        posts.append(request)
        return native_response(request["messageID"], path.split("/")[2])

    native.api = api
    engine = app.state.chat
    engine.client = engine.sessions.client = native
    try:
        first, second = conversation(c), conversation(c)
        shared = upload(c)
        job = turn(c, first, "FIRST_MARKER", [shared])
        turn(c, first, "SECOND_MARKER")
        turn(c, second, "OTHER_CHAT", [shared])
        assert native.create_session.await_count == 2
        assert len({p["messageID"] for p in posts}) == 3
        assert "FIRST_MARKER" not in json.dumps(posts[1:])
        assert "context_token" not in json.dumps(posts)
        for cid in (first, second):
            assert c.delete("/api/v1/conversations/" + cid, headers=headers(c)).status_code == 200
            assert c.get("/api/v1/executions/" + job["id"]).status_code == 404
            assert c.get(shared["download_url"]).status_code == (200 if cid == first else 404)
        with engine.p.engine.connect() as conn:
            for table in (messages, executions, turns, receipts):
                assert not conn.execute(select(table)).first()
    finally:
        c.portal.call(native.close)


def test_gateway_replay_uses_one_receipt_and_expires_with_parent(office):
    app, c = office
    engine = app.state.chat
    body = AssistantToolCall(
        session_id="ses_one",
        assistant_id="msg_answer",
        call_id="call_1",
        arguments={"resource":"files"},
    )
    original = engine.call
    engine.call = AsyncMock(wraps=original)
    app.state.client.api = AsyncMock(
        return_value={
            "info": dict(
                role="assistant",
                agent="assistant",
                sessionID="ses_one",
                id="msg_answer",
                parentID="msg_user",
            )
        }
    )

    async def reply(snapshot, message, files, handle, on_session):
        on_session("ses_one")
        engine.gateway.attach("ses_one", "msg_user", handle)

        async def call():
            return await engine.gateway.invoke("read_resource", body)

        result1, result2 = await asyncio.gather(call(), call())
        assert result1 == result2 == await call()
        with pytest.raises(DomainError):
            await engine.gateway.invoke(
                "read_resource", body.model_copy(update={"arguments": {"resource": "attachments"}})
            )
        return "42"

    app.state.client.chat_turn = reply
    assert turn(c, conversation(c), "请计算")["result"]["message"] == "42"
    engine.call.assert_awaited_once()
    with pytest.raises(DomainError):
        c.portal.call(engine.gateway.invoke, "read_resource", body)
    with engine.p.engine.connect() as conn:
        assert conn.execute(select(receipts.c.status)).scalars().all() == ["succeeded"]


def test_agent_may_clarify_an_ambiguous_target_before_creating_a_file(office):
    app, client = office
    app.state.client.chat_turn = AsyncMock(return_value="要合并哪些工作表？")
    result = turn(client, conversation(client), "合并成 Excel")
    assert not result["files"] and result["result"]["message"] == "要合并哪些工作表？"


def test_session_binding_follows_permissions_and_endpoint_not_model_name(office):
    from packages.adapters.model_selection import use_model

    app, c = office
    engine = app.state.chat
    cid = conversation(c)

    async def reply(snapshot, message, files, token, on_session):
        on_session("ses_model")
        return "记录"

    app.state.client.chat_turn = reply
    run = turn(c, cid, "记录本轮")
    with engine.p.engine.connect() as conn:
        owner = conn.execute(
            select(turns.c.owner_id).where(turns.c.execution_id == run["id"])
        ).scalar_one()
    snap = engine.resources.snapshot("builtin-agent-general-assistant", None, owner)
    with use_model({"model": "a", "endpoint": "shared"}):
        binding = engine.sessions.bind(owner, cid, snap, uid())
    with engine.p.engine.begin() as conn:
        conn.execute(
            turns.update()
            .where(turns.c.execution_id == run["id"])
            .values(signature=binding["signature"])
        )
    with use_model({"model": "b", "endpoint": "shared"}):
        assert engine.sessions.bind(owner, cid, snap, uid())["session_id"] == "ses_model"
        narrowed = {**snap, "version":snap["version"]+1}
        assert "session_id" not in engine.sessions.bind(owner, cid, narrowed, uid())
    with use_model({"model": "a", "endpoint": "different"}):
        assert "session_id" not in engine.sessions.bind(owner, cid, snap, uid())
