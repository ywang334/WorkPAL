"""Real upstream OpenCode and Linux namespaces, with deterministic local inference."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.assistant_sandbox import isolated_client
from packages.adapters.example import ExampleObservationSource
from packages.adapters.model_config import ModelService, ProjectModel
from packages.adapters.opencode import OpenCodeClient
from tests.fakes import FakeClient
from tests.test_office_platform import PASSWORD, headers, login, register, upload, wait_execution


def config(tmp_path, port=1, *, vision=True):
    model = ProjectModel(
        "demo",
        "Demo",
        f"http://127.0.0.1:{port}/v1",
        131072,
        {},
        "HOST-ONLY-TEST-KEY",
        provider="model-test",
        output_tokens=8192,
        vision=vision,
    )
    return Settings(
        provider=model.provider,
        model=model.model,
        model_services=(ModelService("test", "Demo", "local", model),),
        default_model_service="test",
        state_dir=tmp_path,
        catalog_root=Path.cwd() / "catalog",
    )


async def shell(client, sid, command):
    ans = await client.api(
        "POST",
        f"/session/{sid}/shell",
        json={
            "agent": "assistant",
            "command": "; ".join(x.strip() for x in command.splitlines() if x.strip()),
        },
    )
    tool = ans["parts"][0]["state"]
    assert tool["status"] == "completed"
    return tool["output"]


@pytest.mark.asyncio
async def test_native_namespaces_concurrent_users_and_restart(tmp_path):
    base = OpenCodeClient(config(tmp_path))
    marker = tmp_path / "host"
    marker.write_text("host secret")
    ready = asyncio.Barrier(2)

    async def exercise(owner, other):
        src = tmp_path / owner
        src.write_text(owner)
        state = tmp_path / (owner + ".db")
        files = {}

        async def save(products):
            files.update({name: p.read_text() for p, name in products})

        async with isolated_client(
            base, sources=[(src, "/inputs/my/file.txt")], history=state, publish=save
        ) as c:
            sid = await c.create_session(owner)
            await shell(c, sid, f"echo {owner} > /tmp/mine")
            await asyncio.wait_for(ready.wait(), 20)
            out = await shell(
                c,
                sid,
                f"""
                echo OK | grep OK
                awk 'BEGIN {{print 14*3}}'
                ls /skills/pdf/FORMS.md
                test -r /usr/bin/bash && echo offline-shell
                cat /tmp/mine /inputs/my/file.txt
                test ! -e '{marker}' && echo private
                test ! -e '{Path(__file__).resolve().parents[1]}' && echo clean
                if echo changed >> /inputs/my/file.txt; then echo WRITABLE; fi
                cat opencode.json
                python3 -c 'import openpyxl;print(6*7)'
                node -e 'console.log("slide-api",typeof require("pptxgenjs"))'
                echo {owner} > /output/结果.txt
            """,
            )
            assert owner in out and other not in out
            assert all(
                x in out
                for x in (
                    "OK",
                    "private",
                    "clean",
                    "42",
                    "offline-shell",
                    "/skills/pdf/FORMS.md",
                    "slide-api function",
                )
            ), out
            assert all(x not in out for x in ("HOST-ONLY-TEST-KEY", "WRITABLE", "host secret"))
        assert src.read_text() == owner and files == {"结果.txt": owner + "\n"}
        async with isolated_client(base, history=state) as c:
            assert (await c.api("GET", f"/session/{sid}"))["id"] == sid
            assert "fresh" in await shell(
                c, sid, "test ! -e /tmp/mine && test ! -e /inputs/my && echo fresh"
            )
            assert [s["id"] for s in await c.api("GET", "/session")] == [sid]

    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(exercise("alice-private", "bob-private"))
            group.create_task(exercise("bob-private", "alice-private"))
    finally:
        await base.close()


@pytest.fixture
def model():
    observed = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            observed.append((self.path, self.headers.get("authorization"), req))
            names = [t["function"]["name"] for t in req.get("tools", [])]
            messages = req["messages"]
            calls = sum(m["role"] == "tool" for m in messages)
            tool = None
            if "跨语言工作区" in str(messages) and names:
                steps = [
                    (
                        "workpal_load_tools",
                        {
                            "names": [
                                "bash",
                                "workpal_run_python",
                                "workpal_run_javascript",
                                "workpal_run_document",
                            ]
                        },
                    ),
                    (
                        "bash",
                        {
                            "command": "pwd > wd; readlink /proc/self/ns/mnt > /tmp/shared; "
                            "bwrap --unshare-all --ro-bind / / --proc /proc --tmpfs /tmp -- /bin/bash -c 'echo nested-ok' > nested",
                            "description": "测试子沙箱",
                        },
                    ),
                    (
                        "workpal_run_python",
                        {
                            "file_ids": ["doc"],
                            "code": """
import subprocess, os
from pathlib import Path
assert Path('wd').read_text().strip() == os.getcwd()
assert Path('/tmp/shared').read_text().strip() == os.readlink('/proc/self/ns/mnt')
Path('one').write_text(Path(inputs[0]).read_text() + subprocess.check_output(['cat','nested'],text=True))
""",
                        },
                    ),
                    (
                        "workpal_run_javascript",
                        {
                            "code": """
const namespace = fs.readFileSync('/tmp/shared', 'utf8').trim()
if (fs.readlinkSync('/proc/self/ns/mnt') !== namespace) throw Error('different namespace')
const content = require('node:child_process').execFileSync('cat', ['one'])
await fs.promises.writeFile('two', content + 'Node')
"""
                        },
                    ),
                    (
                        "workpal_run_document",
                        {
                            "commands": [
                                [
                                    "bash",
                                    "-ec",
                                    'test "$(readlink /proc/self/ns/mnt)" = "$(cat /tmp/shared)" && cat two > /output/结果.txt',
                                ],
                            ]
                        },
                    ),
                    ("bash", {"command": "cat /output/结果.txt", "description": "检查交付物"}),
                ]
                if calls < len(steps):
                    tool = steps[calls]
            elif "skill" in names and calls == 0:
                tool = ("skill", {"name": "pdf"})
            elif "read" in names and calls == 0:
                tool = ("workpal_load_tools", {"names": ["bash", "workpal_read_resource"]})
            elif "bash" in names and calls == 1:
                tool = (
                    "bash",
                    {
                        "command": "echo hello; echo 14 | awk '{print $1*3}' > /output/回读.txt; cat /inputs/*/*.txt >> /output/回读.txt",
                        "description": "检查附件",
                    },
                )
            elif "bash" in names and calls == 2:
                tool = ("workpal_read_resource", {"resource": "files"})
            delta = {"role": "assistant"}
            if tool:
                delta["tool_calls"] = [
                    dict(
                        index=0,
                        id=f"call_{calls}",
                        type="function",
                        function={
                            "name": tool[0],
                            "arguments": json.dumps(tool[1], ensure_ascii=False),
                        },
                    )
                ]
            else:
                delta["content"] = "检查完成"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for body, finish in [(delta, None), ({}, "tool_calls" if tool else "stop")]:
                event = dict(
                    id="chatcmpl-test",
                    object="chat.completion.chunk",
                    model="demo",
                    created=1234,
                    choices=[dict(index=0, delta=body, finish_reason=finish)],
                )
                self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield server.server_port, observed
    finally:
        server.shutdown()
        server.server_close()
        t.join()


def test_chat_native_bash_callback_delivery_and_followup(tmp_path, model):
    port, observed = model
    cfg = config(tmp_path, port)
    app = create_app(
        cfg, client_factory=lambda _: FakeClient(), source_factory=ExampleObservationSource
    )
    with TestClient(app) as c:
        app.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(c)
        base = OpenCodeClient(cfg)
        base.ready = True
        chat = app.state.chat
        chat.client = base
        chat.isolate = chat.sessions.isolate = True
        try:
            fid = upload(c, "数据.txt", "中文内容".encode())["id"]
            cid = c.post(
                "/api/v1/conversations",
                headers=headers(c),
                json={"agent_id": "builtin-agent-general-assistant"},
            ).json()["id"]
            url = f"/api/v1/conversations/{cid}"

            def send(message, ids):
                r = c.post(
                    url + "/messages",
                    headers=headers(c),
                    json={"content": message, "attachment_ids": ids},
                )
                assert r.status_code == 202, r.text
                result = wait_execution(c, r.json()["id"])
                assert result["status"] == "succeeded", (result, len(observed))
                return result

            greeting = send("你好", [])
            assert not greeting["files"]
            first = send("读取我的文件", [fid])
            labels = [event["label"] for event in first["events"]]
            pos = -1
            for stage in (
                "正在准备独立工作环境", "正在思考", "正在加载所需工具", "正在沙箱中执行命令",
                "正在读取授权资料", "正在保存会话和文件", "任务已完成",
            ):
                pos = labels.index(stage, pos + 1)
            assert len(first["files"]) == 1
            download = first["files"][0]["download_url"]
            assert c.get(download).content == "42\n中文内容".encode()
            again = send("复述上一轮的回答", [])
            assert again["result"]["message"] == "检查完成" and not again["files"]
            requests = [
                r
                for path, auth, r in observed
                if path == "/v1/chat/completions"
                and auth == "Bearer HOST-ONLY-TEST-KEY"
                and r.get("tools")
            ]
            assert len(requests) == 6
            assert all(
                name in str(requests[-1]["messages"])
                for name in ("读取我的文件", "复述上一轮的回答", "hello", fid)
            )
            names = [{t["function"]["name"] for t in r["tools"]} for r in requests]
            loader = {"workpal_load_tools"}
            active = loader | {"read", "bash", "workpal_read_resource"}
            assert names == [loader, loader | {"read"}, active, active, active, loader]
            index = requests[0]["tools"][0]["function"]["parameters"]["properties"]["names"][
                "items"
            ]["enum"]
            assert {
                "bash",
                "skill",
                "write",
                "workpal_run_python",
                "workpal_inspect_visual",
            } <= set(index)
            assert "workpal_load_tools" not in index
            assert len(json.dumps(requests[0]["tools"], ensure_ascii=False).encode()) < 1200
            assert c.get("/api/v1/tools").status_code == 404
            assert c.delete(url, headers=headers(c)).is_success
            c.portal.call(chat.sessions.cleanup)
            assert not list((tmp_path / "native").rglob("*.db"))
            register(c, "another")
            assert c.get(download).status_code == 404
        finally:
            c.portal.call(base.close)


@pytest.mark.asyncio
async def test_cancel_and_reject_symlink_keep_previous_snapshot(tmp_path):
    from packages.domain.core import DomainError

    base = OpenCodeClient(config(tmp_path))
    state = tmp_path / "thread.db"
    started = asyncio.Event()
    delivered = []

    async def save(products):
        delivered.extend(products)

    async def interrupt():
        async with isolated_client(base, history=state, publish=save) as c:
            await shell(c, sid, "echo incomplete > /output/partial.txt")
            started.set()
            await shell(c, sid, "sleep 60")

    try:
        async with isolated_client(base, history=state) as c:
            sid = await c.create_session("keep")
            assert not c.pipeline_output.connected.is_set()
        old = state.read_bytes()
        task = asyncio.create_task(interrupt())
        await asyncio.wait_for(started.wait(), 50)
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert not delivered and state.read_bytes() == old
        with pytest.raises(DomainError) as err:
            async with isolated_client(base, history=state, publish=save) as c:
                await shell(c, sid, "ln -s /history.db /output/unsafe.txt")
        assert err.value.code == "DELIVERY_FAILED"
        assert not delivered and state.read_bytes() == old

        async def quota(products):
            assert len(products) == 1
            raise DomainError("STORAGE_QUOTA_EXCEEDED", "已满", 413)

        with pytest.raises(DomainError) as err:
            async with isolated_client(base, history=state, publish=quota) as c:
                await shell(c, sid, "echo quota > /output/quota.txt")
        assert err.value.code == "STORAGE_QUOTA_EXCEEDED"
        assert state.read_bytes() == old
        async with isolated_client(base, history=state, publish=save) as c:
            assert "done" in await shell(c, sid, "test ! -e /output/partial.txt && echo done")
    finally:
        await base.close()


@pytest.mark.asyncio
async def test_private_relay_rejects_unbound_model_and_other_turn(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx

    from apps.orchestrator.chat_gateway import ChatGateway
    from packages.adapters.assistant_relay import routes

    connection = config(tmp_path).model_services[0].connection
    transport = AsyncMock()
    gateway = ChatGateway(SimpleNamespace())
    gateway.attach("ses_another", "msg_parent", "other-owner")

    async def invoke(name, body):
        return await gateway.invoke(name, body, expected_handle="this-owner")

    app = routes(connection, invoke, transport, "turn-key")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        assert (await c.post("/v1/chat/completions", json={"model": "other"})).status_code == 403
        assert (await c.get("/api/v1/files")).status_code == 404
        assert (await c.post("/internal/v1/tools/probe", json={})).status_code == 404
        tool_url = "/internal/v1/assistant/tools/read_resource"
        assert (await c.post(tool_url, json={})).status_code == 403
        body = {
            "session_id": "ses_another",
            "assistant_id": "msg_1",
            "call_id": "t",
            "arguments": {"resource": "files"},
        }
        assert (
            await c.post(tool_url, headers={"X-WorkPAL-Tool-Key": "turn-key"}, json=body)
        ).status_code == 403
        for name in ("run_python", "run_javascript", "run_document"):
            response = await c.post(
                "/internal/v1/assistant/tools/" + name,
                headers={"X-WorkPAL-Tool-Key": "turn-key"},
                json=body,
            )
            assert response.status_code == 403
    transport.send.assert_not_called()
    assert gateway.pending == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True], ids=["attachment", "selection"])
async def test_document_skill_loaded_by_opencode_with_code_and_vision_disabled(
    tmp_path, model, monkeypatch, explicit
):
    from packages.adapters.chat_context import TurnResources
    from packages.workpal import configuration
    from tests.pdf_fixtures import table_pdf

    monkeypatch.setitem(configuration()["code_execution"], "enabled", False)
    port, observed = model
    base = OpenCodeClient(config(tmp_path, port, vision=False))
    base.ready = True
    pdf = tmp_path / "input.pdf"
    pdf.write_bytes(table_pdf())
    files = [{"id": "doc", "name": "input.pdf", "mime": "application/pdf"}]
    snapshot = {"id": "general", "content": {}, "skills": []}
    message = {"content": "看看附件适合用什么技能", "files": files}
    if explicit:
        files = []
        ref = {"id": "builtin-skill-pdf", "version": 1}
        snapshot["skills"] = [{**ref, "title": "PDF 文档", "native": "pdf"}]
        message = {"content": "检查文档处理方法", "skill": ref}
    resources = TurnResources(snapshot, files)
    snapshot["_resources"] = resources
    try:
        async with isolated_client(
            base,
            sources=[] if explicit else [(pdf, "/inputs/doc/input.pdf")],
            history=tmp_path / "document.db",
            tools=resources.tools,
        ) as client:
            text = await client.chat_turn(
                snapshot,
                message,
                files,
                "test",
                lambda _: None,
            )
        assert text == "检查完成"
        requests = [r for _, _, r in observed if r.get("tools")]
        assert len(requests) == 2
        assert "PDF Processing Guide" not in str(requests[0]["messages"])
        assert "PDF Processing Guide" in str(requests[1]["messages"])
        for r in requests:
            tools = {t["function"]["name"]: t["function"] for t in r["tools"]}
            assert set(tools) == {"workpal_load_tools", "skill"}
            allowed = tools["workpal_load_tools"]["parameters"]["properties"]["names"]["items"][
                "enum"
            ]
            assert "read" in allowed
            assert not set(allowed) & {
                "bash",
                "edit",
                "write",
                "workpal_inspect_visual",
                "workpal_run_document",
                "workpal_run_python",
                "workpal_run_javascript",
            }
    finally:
        await base.close()


@pytest.mark.asyncio
async def test_plugins_share_native_workspace_and_can_start_nested_bwrap(
    tmp_path, model, monkeypatch
):
    from packages.adapters.chat_context import TurnResources
    from packages.adapters.sandbox_runner import KIT

    port, observed = model
    base = OpenCodeClient(config(tmp_path, port))
    base.ready = True
    source = tmp_path / "source.txt"
    source.write_text("读取附件\n")
    files = [{"id": "doc", "name": "source.txt", "mime": "text/plain"}]
    snapshot = {"id": "general", "content": {}, "skills": []}
    resources = TurnResources(snapshot, files)
    snapshot["_resources"] = resources
    launched, callbacks, delivered = [], [], {}
    original = asyncio.create_subprocess_exec

    async def record(*args, **kwargs):
        if args[0] == str(KIT / "bwrap"):
            launched.append(args[0])
        return await original(*args, **kwargs)

    async def invoke(name, body):
        callbacks.append(name)
        raise AssertionError("Local plugins do not use the resource gateway")

    async def publish(products):
        delivered.update({name: p.read_text() for p, name in products})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    try:
        async with isolated_client(
            base,
            sources=[(source, "/inputs/doc/source.txt")],
            history=tmp_path / "state.db",
            tools=resources.tools,
            invoke=invoke,
            publish=publish,
        ) as client:
            await client.chat_turn(
                snapshot, {"content": "跨语言工作区", "files": files}, files, "test", lambda _: None
            )
        answers = [
            m["content"]
            for _, _, r in observed
            if r.get("tools")
            for m in r["messages"][-1:]
            if m["role"] == "tool"
        ]
        assert len(launched) == 1 and not callbacks
        assert delivered == {"结果.txt": "读取附件\nnested-ok\nNode"}, answers
        assert "nested-ok" in str(answers[-1])
    finally:
        await base.close()
