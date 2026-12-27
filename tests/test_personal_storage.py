"""Account quota, artifact history, deletion and concurrent publication."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from packages.adapters import personal_storage
from packages.domain.core import DomainError
from packages.site_settings import resolve_settings
from scripts.package_workpal import site_config
from scripts.workpal_update import site_config as upgrade
from tests.test_office_conversion_review import conversation, turn
from tests.test_office_platform import headers, register, submit_agent, upload, wait_execution
from tests.test_office_platform import office as office_fixture
from tests.workspace import sample_turn

office = office_fixture
BASE = "/api/v1/storage"


def generate(client, arguments, succeeds=True):
    code = f"open({arguments['filename']!r},'w').write({arguments['content']!r})"
    resp = submit_agent(
        client, json={"tool": "python", "arguments": {"code": code}}, headers=headers(client)
    )
    result = wait_execution(client, resp.json()["id"])
    assert result["status"] == ("succeeded" if succeeds else "failed")
    return result


def remove(client, ids, key=None):
    return client.post(BASE + "/delete", json={"file_ids": ids}, headers=headers(client, key))


def test_quota_configuration():
    config = json.loads(site_config())
    assert config["user_management"] == {"storage_quota_gb": 50}
    assert resolve_settings({})["user_management"] == config["user_management"]
    assert upgrade(config, {})["user_management"] == config["user_management"]
    custom = {"user_management": {"storage_quota_gb": 9}}
    assert upgrade(config, custom)["user_management"] == custom["user_management"]
    for value in [0, -1, 0.5, "1", True]:
        with pytest.raises(ValueError):
            resolve_settings({"user_management": {"storage_quota_gb": value}})


def test_quota_exact_retry_isolation_delete_and_reuse(office, monkeypatch):
    app, client = office
    assert client.get(BASE).json()["quota_bytes"] == 50 * 1024**3
    monkeypatch.setattr(personal_storage, "quota_bytes", lambda c, owner: 5)
    data = {"file": ("账目.txt", b"12345")}

    def send():
        return client.post("/api/v1/files", files=data, headers=headers(client, "retry-upload"))

    first = send().json()
    assert send().json() == first
    assert client.get(BASE).json() == dict(
        count=1, quota_bytes=5, used_bytes=5, generated_bytes=0, uploaded_bytes=5
    )
    denied = client.post("/api/v1/files", files=data, headers=headers(client))
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "STORAGE_QUOTA_EXCEEDED"
    assert "清理" in denied.json()["error"]["message"]
    assert client.get(first["download_url"]).content == b"12345"
    other = TestClient(app)
    assert other.get(BASE).status_code == 401
    register(other, "other")
    assert other.get(BASE + "/files").json()["total"] == 0
    second = upload(other, raw=b"ABCDE")
    assert remove(other, [second["id"], first["id"]]).status_code == 404
    assert other.get(second["download_url"]).content == b"ABCDE"
    assert other.get(first["download_url"]).status_code == 404
    assert client.post(BASE + "/delete", json={"file_ids": [first["id"]]}).status_code in (
        400,
        403,
        422,
    )
    for _ in range(2):
        assert remove(client, [first["id"]], "once").status_code == 200
    assert client.get(first["download_url"]).status_code == 404
    assert client.get(BASE).json()["used_bytes"] == 0
    upload(client, raw=b"12345")
    for _ in range(50):
        if not list(app.state.chat.files.root.glob("*/" + first["id"] + ".*")):
            break
        time.sleep(0.02)
    assert not list(app.state.chat.files.root.glob("*/" + first["id"] + ".*"))


def test_tool_history_reuse_after_chat_and_filters(office):
    app, client = office
    original = upload(client, name="报告_%.txt", raw=b"abc")
    upload(client, name="报告ABC.txt", raw=b"xyz")
    output = generate(client, {"content": "中文结果", "filename": "合计.txt"})
    product = output["files"][0]
    assert client.get(BASE + "/files", params={"search": "_%"}).json()["total"] == 1
    page = client.get(BASE + "/files?origin=generated").json()
    assert page["total"] == 1 and page["items"][0]["id"] == product["id"]
    assert page["usage"]["generated_bytes"] == product["size"]
    assert page["usage"]["uploaded_bytes"] == 6
    assert client.get(BASE + "/files?origin=uploaded").json()["total"] == 2
    page = client.get(BASE + "/files?sort=size&limit=1").json()
    assert len(page["items"]) == 1 and page["items"][0]["id"] == product["id"]
    assert client.get(BASE + "/files?sort=size&limit=1&offset=1").json()["items"][0]["size"] == 3
    assert (
        client.delete(
            "/api/v1/conversations/" + output["conversation_id"], headers=headers(client)
        ).status_code
        == 200
    )
    item = client.get(BASE + "/files?origin=generated").json()["items"][0]
    assert item["conversation_title"] is None and client.get(item["download_url"]).is_success

    async def answer(*args):
        return "已阅读"

    app.state.client.chat_turn = answer
    cids = [conversation(client), conversation(client)]
    for cid in cids:
        turn(client, cid, "看一下", [product, original])
    assert client.get(BASE).json()["count"] == 3
    assert remove(client, [product["id"]]).status_code == 200
    for cid in cids:
        history = client.get(f"/api/v1/conversations/{cid}/messages").json()["items"]
        assert history[0]["files"] == [original] and history[0]["content"] == "看一下"
    assert client.get(product["download_url"]).status_code == 404


def test_delete_delivery_keeps_text(office):
    _, client = office
    out = generate(client, {"content": "sample", "filename": "报告.txt"})
    assert remove(client, [out["files"][0]["id"]]).status_code == 200
    result = client.get("/api/v1/executions/" + out["id"]).json()
    assert result["files"] == [] and "delivery" not in result["result"]
    assert result["result"]["message"]


def test_concurrent_writes_and_batch_all_or_nothing(office, monkeypatch, tmp_path):
    app, client = office
    service = app.state.chat.files
    owner = client.get("/api/v1/auth/me").json()["user"]["id"]
    monkeypatch.setattr(personal_storage, "quota_bytes", lambda c, owner: 5)
    path = tmp_path / "in.txt"
    path.write_bytes(b"123")
    with pytest.raises(DomainError, match="个人空间"):
        service.register_batch([(path, "a.txt"), (path, "b.txt")], owner, "eid")
    assert client.get(BASE).json()["count"] == 0
    barrier = threading.Barrier(6)

    def attempt(i):
        barrier.wait()
        try:
            service.register(path, f"{i}.txt", owner)
            return True
        except DomainError as exc:
            assert exc.code == "STORAGE_QUOTA_EXCEEDED"
            return False

    with ThreadPoolExecutor(max_workers=6) as executor:
        assert sum(executor.map(attempt, range(6))) == 1
    assert client.get(BASE).json()["used_bytes"] == 3
    assert len(list((service.root / owner).iterdir())) == 1


def test_full_space_allows_chat_protects_busy_input_and_signals_tool_failure(office, monkeypatch):
    import asyncio

    app, client = office
    file = upload(client, raw=b"123")
    monkeypatch.setattr(personal_storage, "quota_bytes", lambda c, owner: 2)
    ready, release = threading.Event(), threading.Event()

    async def answer(*args):
        ready.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return "文字正常"

    app.state.client.chat_turn = answer
    cid = conversation(client)
    job = client.post(
        f"/api/v1/conversations/{cid}/messages",
        headers=headers(client),
        json={"content": "继续", "attachment_ids": [file["id"]]},
    ).json()
    assert ready.wait(5)
    try:
        assert remove(client, [file["id"]]).json()["error"]["code"] == "FILE_IN_USE"
    finally:
        release.set()
    assert wait_execution(client, job["id"])["result"]["message"] == "文字正常"
    job = generate(client, {"content": "输出", "filename": "输出.txt"}, succeeds=False)
    assert "清理" in job["storage_warning"] and job["files"] == []
    assert client.get(BASE).json()["used_bytes"] == 3
    assert remove(client, [file["id"]]).status_code == 200


def test_real_sandbox_overflow_has_no_partial_artifacts(office, monkeypatch):
    app, client = office
    monkeypatch.setattr(personal_storage, "quota_bytes", lambda c, owner: 5)

    async def produce(snapshot, history, files, token, on_session):
        on_session("ses_storage")
        with pytest.raises(DomainError, match="个人空间"):
            await sample_turn(app.state.chat, token, "python",
                {"code": "open('a.txt','w').write('123'); open('b.txt','w').write('456')"},
            )
        return "请稍后重试。"

    app.state.client.chat_turn = produce
    result = turn(client, conversation(client), "生成两份文件")
    assert result["files"] == [] and "清理" in result["storage_warning"]
    assert client.get(BASE).json()["used_bytes"] == 0
    assert not list(app.state.chat.files.root.glob("*/*.txt"))


def test_conversation_folders_reuse_rename_delete_and_privacy(office):
    app, client = office

    async def answer(*args):
        return "收到"

    app.state.client.chat_turn = answer
    first, second = conversation(client), conversation(client)
    shared = upload(client, "共享.txt", b"abc")
    other = upload(client, "本次.txt", b"abcd")
    draft = upload(client, "草稿.txt", b"x")
    turn(client, first, "同名会话", [shared])
    turn(client, second, "同名会话", [shared, other])

    def groups(**params):
        result = client.get(BASE + "/groups", params=params)
        assert result.status_code == 200, result.text
        return result.json()

    def file_ids(group, **filters):
        page = client.get(BASE + "/files", params=dict(group_id=group, **filters)).json()
        return [item["id"] for item in page["items"]]

    page = groups(sort="size")
    assert page["total"] == 3
    assert [g["id"] for g in page["items"]] == [second, first, "unassigned"]
    assert [g["size"] for g in page["items"]] == [4, 3, 1]
    assert page["usage"]["used_bytes"] == 8
    assert file_ids(first) == [shared["id"]]
    assert file_ids(second) == [other["id"]]
    assert file_ids("unassigned") == [draft["id"]]
    assert groups(search="未关联会话")["items"] == page["items"][2:]
    assert groups(search="同名")["total"] == 2
    assert groups(search="共享")["items"][0]["id"] == first
    assert groups(origin="generated")["total"] == 0
    assert groups(sort="size", limit=1, offset=1)["items"] == page["items"][1:2]
    assert groups(offset=100)["total"] == 3
    assert client.patch(
        f"/api/v1/conversations/{first}", json={"title": "项目_%A"}, headers=headers(client)
    ).is_success
    assert groups(search="_%a")["items"][0]["title"] == "项目_%A"
    assert file_ids(first, search="项目_%") == [shared["id"]]
    assert groups(search="同名")["total"] == 1
    outsider = TestClient(app)
    assert outsider.get(BASE + "/groups").status_code == 401
    register(outsider, "folder-reader")
    assert outsider.get(BASE + "/groups").json()["items"] == []
    assert outsider.get(BASE + "/files", params={"group_id": first}).json()["total"] == 0
    assert client.delete(f"/api/v1/conversations/{first}", headers=headers(client)).is_success
    assert not file_ids(first)
    assert set(file_ids(second)) == {shared["id"], other["id"]}
    assert groups(search="项目")["total"] == 0
    assert client.delete(f"/api/v1/conversations/{second}", headers=headers(client)).is_success
    assert groups()["items"] == page["items"][2:]


def test_conversation_folder_spans_file_pages_and_retains_outputs(office, tmp_path):
    app, client = office
    cid = conversation(client)
    owner = client.get("/api/v1/auth/me").json()["user"]["id"]
    path = tmp_path / "result.txt"
    path.write_bytes(b"123")
    app.state.chat.files.register_batch(
        [(path, f"文档-{n}.txt") for n in range(73)], owner, "execution", cid
    )
    app.state.chat.files.register(path, "源文件.txt", owner, conversation_id=cid)
    upload(client, "未发送.txt", b"xyz")

    def folder(**params):
        page = client.get(BASE + "/groups", params={"sort": "size", **params}).json()
        return page["items"][0]

    summary = folder()
    assert summary["id"] == cid and summary["count"] == 74
    assert summary["generated_count"] == 73 and summary["size"] == 222
    assert folder(origin="generated")["count"] == 73
    assert folder(search="文档-7")["count"] == 4
    assert folder(search="源文件")["generated_count"] == 0
    pages = [
        client.get(BASE + "/files", params={"group_id": cid, "offset": n}).json()
        for n in (0, 50)
    ]
    assert [len(page["items"]) for page in pages] == [50, 24]
    assert len({f["id"] for page in pages for f in page["items"]}) == 74
    assert client.delete(f"/api/v1/conversations/{cid}", headers=headers(client)).is_success
    assert folder()["id"] == "unassigned" and folder()["title"] is None
    assert folder()["count"] == 74 and folder()["generated_count"] == 73
