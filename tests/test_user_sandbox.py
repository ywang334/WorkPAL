"""Real upstream OpenCode and Linux namespaces, with deterministic local inference."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.assistant_sandbox import isolated_client, start
from packages.adapters.example import ExampleObservationSource
from packages.adapters.model_config import ModelService, ProjectModel
from packages.adapters.opencode import OpenCodeClient
from packages.domain.core import DomainError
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
async def test_startup_retries_stalled_health_read_and_waits_for_positive_confirmation():
    timeouts = []

    def health(request):
        assert request.method == "GET" and request.url.path == "/global/health"
        timeouts.append(request.extensions["timeout"]["read"])
        if len(timeouts) <= 5:
            raise httpx.ReadTimeout("listener is starting")
        if len(timeouts) == 6:
            return httpx.Response(200, json={"healthy": False})
        return httpx.Response(200, json={"healthy": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(health), base_url="http://test"
    ) as http:
        await start(SimpleNamespace(http=http), SimpleNamespace(returncode=None))
    assert len(timeouts) == 7
    assert timeouts[0] < 0.5
    assert timeouts == sorted(timeouts) and timeouts[-1] == 2


@pytest.mark.asyncio
async def test_startup_stops_when_process_exits_or_task_is_cancelled():
    proc = SimpleNamespace(returncode=1)
    pending = asyncio.Event()

    async def wait_for_server(request):
        pending.set()
        await asyncio.Future()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(wait_for_server), base_url="http://test"
    ) as http:
        client = SimpleNamespace(http=http)
        with pytest.raises(DomainError) as err:
            await start(client, proc)
        assert err.value.code == "SANDBOX_UNAVAILABLE" and not pending.is_set()
        proc.returncode = None
        task = asyncio.create_task(start(client, proc))
        await asyncio.wait_for(pending.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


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
def model(request):
    scripted = getattr(request, "param", None)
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
            user = next((str(m["content"]) for m in messages if m["role"] == "user"), "")
            if scripted is not None:
                tool = scripted(messages, names)
            elif "委派工具验证" in user and names:
                if calls == 0:
                    tool = ("workpal_load_tools", {"names": ["task"]})
                elif calls == 1 and "task" in names:
                    tool = (
                        "task",
                        {
                            "description": "核对命令结果",
                            "subagent_type": "general",
                            "prompt": "子任务工具验证",
                        },
                    )
            elif "子任务工具验证" in user and names:
                if calls == 0:
                    tool = ("workpal_load_tools", {"names": ["bash"]})
                elif calls == 1 and "bash" in names:
                    tool = ("bash", {"command": "echo child-sandbox-42", "description": "验证命令"})
            elif "跨语言工作区" in str(messages) and names:
                steps = [
                    ("workpal_load_tools", {"names": ["bash"]}),
                    (
                        "bash",
                        {
                            "command": "pwd > wd; readlink /proc/self/ns/mnt > /tmp/shared; "
                            "bwrap --unshare-all --ro-bind / / --proc /proc --tmpfs /tmp -- /bin/bash -c 'echo nested-ok' > nested",
                            "description": "测试子沙箱",
                        },
                    ),
                    (
                        "bash",
                        {
                            "description": "用 Python 读取授权附件，生成工作簿",
                            "command": """python3 - <<'PYCODE'
import subprocess, os
from pathlib import Path
import openpyxl
assert Path('wd').read_text().strip() == os.getcwd()
assert Path('/tmp/shared').read_text().strip() == os.readlink('/proc/self/ns/mnt')
source = Path('/inputs/doc/source.txt').read_text()
Path('one').write_text(source + subprocess.check_output(['cat','nested'],text=True))
book = openpyxl.Workbook()
book.active.title = '核对表'
book.active.append([source.strip()])
book.save('/tmp/表 格.xlsx')
PYCODE""",
                        },
                    ),
                    (
                        "bash",
                        {
                            "description": "用 Node.js 继续处理临时文件",
                            "command": """node - <<'JSCODE'
const fs = require('node:fs')
const namespace = fs.readFileSync('/tmp/shared', 'utf8').trim()
if (fs.readlinkSync('/proc/self/ns/mnt') !== namespace) throw Error('different namespace')
const content = require('node:child_process').execFileSync('cat', ['one'])
fs.writeFileSync('two', content + 'Node')
JSCODE""",
                        },
                    ),
                    (
                        "bash",
                        {
                            "description": "核对工作表和单元格，写入交付目录",
                            "command": "set -e; command -v markitdown; "
                            'markitdown "/tmp/表 格.xlsx" -o /tmp/result.md; '
                            "grep 核对表 /tmp/result.md; grep 读取附件 /tmp/result.md; "
                            'test "$(readlink /proc/self/ns/mnt)" = "$(cat /tmp/shared)"; '
                            "cat two > /output/结果.txt",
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
                choices = tool if isinstance(tool, list) else [tool]
                delta["tool_calls"] = [
                    dict(
                        index=i,
                        id=f"call_{calls + i}",
                        type="function",
                        function={
                            "name": name,
                            "arguments": json.dumps(arguments, ensure_ascii=False),
                        },
                    )
                    for i, (name, arguments) in enumerate(choices)
                ]
            else:
                delta["content"] = "检查完成"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunks = [(delta, None), ({}, "tool_calls" if tool else "stop")]
            if tool and not calls and any("读取我的文件" in str(m.get("content")) for m in messages):
                chunks[:0] = [
                    ({"reasoning_content": "先检查"}, None),
                    ({"reasoning_content": "文件格式。"}, None),
                    ({"content": "我会核对附件。"}, None),
                ]
            for body, finish in chunks:
                event = dict(
                    id="chatcmpl-test",
                    object="chat.completion.chunk",
                    model="demo",
                    created=1234,
                    choices=[dict(index=0, delta=body, finish_reason=finish)],
                )
                if finish:
                    event["usage"] = dict(prompt_tokens=37, completion_tokens=13, total_tokens=50)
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
            assert "正在准备独立工作环境" in [event["label"] for event in greeting["events"]]
            key = (app.state.platform.admin_id(), cid)
            sandbox = chat.sandboxes.idle[key][0]
            pid = sandbox.proc.pid
            assert not (sandbox.turn_dir / "relay.sock").exists()
            first = send("读取我的文件", [fid])
            assert chat.sandboxes.idle[key][0].proc.pid == pid
            labels = [event["label"] for event in first["events"]]
            assert "正在准备独立工作环境" not in labels
            pos = -1
            for stage in (
                "正在载入本轮附件",
                "正在思考",
                "正在加载所需工具",
                "正在沙箱中执行命令",
                "正在读取授权资料",
                "正在保存会话和文件",
                "任务已完成",
            ):
                pos = labels.index(stage, pos + 1)
            assert len(first["files"]) == 1
            record = f"/api/v1/executions/{first['id']}/notes"
            notes = c.get(record).json()
            assert [(n["kind"], n["text"]) for n in notes] == [
                ("reasoning", "先检查文件格式。"), ("message", "我会核对附件。")
            ]
            download = first["files"][0]["download_url"]
            assert c.get(download).content == "42\n中文内容".encode()
            again = send("复述上一轮的回答", [])
            assert again["result"]["message"] == "检查完成" and not again["files"]
            assert c.get(f"/api/v1/executions/{again['id']}/notes").json() == []
            assert c.get(record).json() == notes
            assert chat.sandboxes.idle[key][0].proc.pid == pid
            assert not any("恢复会话" in e["label"] or "独立工作环境" in e["label"]
                           for e in again["events"])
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
                "task",
                "workpal_inspect_visual",
            } <= set(index)
            assert "question" in index
            assert {n for n in index if n.startswith("workpal_")} == {
                "workpal_inspect_visual",
                "workpal_read_resource",
            }
            description = requests[0]["tools"][0]["function"]["description"]
            assert all(f"- {name} — " in description for name in index)
            assert all(hint in description for hint in ("Python 3", "Node.js", "agent"))
            assert "Usage:" not in description
            assert len(json.dumps(requests[0]["tools"], ensure_ascii=False).encode()) < 2048
            assert "- bash — " not in requests[2]["tools"][0]["function"]["description"]
            assert description == requests[-1]["tools"][0]["function"]["description"]
            assert c.get("/api/v1/tools").status_code == 404
            assert c.post(
                "/api/v1/storage/delete", headers=headers(c), json={"file_ids": [fid]}
            ).is_success
            assert sandbox.proc.returncode is not None and not chat.sandboxes.idle
            assert not Path(sandbox.inputs.name).exists()
            restored = send("继续刚才的对话", [])
            assert "正在恢复会话并载入文件" in [event["label"] for event in restored["events"]]
            sandbox = chat.sandboxes.idle[key][0]
            assert sandbox.proc.pid != pid and fid not in sandbox.files
            assert c.get(download).content == "42\n中文内容".encode()
            assert c.delete(url, headers=headers(c)).is_success
            assert c.get(record).status_code == 404
            assert not chat.sandboxes.idle and sandbox.proc.returncode is not None
            c.portal.call(chat.sessions.cleanup)
            assert not list((tmp_path / "native").rglob("*.db"))
            register(c, "another")
            assert c.get(download).status_code == 404
        finally:
            c.portal.call(base.close)


@pytest.mark.asyncio
async def test_cancel_and_reject_symlink_keep_previous_snapshot(tmp_path):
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
    from unittest.mock import AsyncMock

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
        for name in ("python", "node", "bash"):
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
            }
            catalog = tools["workpal_load_tools"]["description"]
            assert "- read — " in catalog
            assert all(
                n not in catalog for n in ("- bash — ", "Python", "inspect_visual", "- skill — ")
            )
    finally:
        await base.close()


@pytest.mark.asyncio
async def test_native_subagent_can_discover_and_load_shell(tmp_path, model):
    from packages.adapters.chat_context import TurnResources

    port, observed = model
    base = OpenCodeClient(config(tmp_path, port))
    base.ready = True
    snapshot = {"id": "general", "content": {}, "skills": []}
    resources = TurnResources(snapshot, [])
    snapshot["_resources"] = resources
    try:
        async with isolated_client(base, tools=resources.tools, stream_events=True) as chat:
            answer = await chat.chat_turn(
                snapshot, {"content": "委派工具验证", "files": []}, [], "test", lambda _: None
            )
        assert answer == "检查完成"
        requests = [r for _, _, r in observed if r.get("tools")]
        assert {r["model"] for r in requests} == {"demo"}
        assert "- task — " in requests[0]["tools"][0]["function"]["description"]
        child = [
            r
            for r in requests
            if any(
                m["role"] == "user" and "子任务工具验证" in str(m["content"]) for m in r["messages"]
            )
        ]
        assert "- bash — " in child[0]["tools"][0]["function"]["description"]
        assert all(t["function"]["name"] != "bash" for t in child[0]["tools"])
        assert any(t["function"]["name"] == "bash" for t in child[1]["tools"])
        assert "child-sandbox-42" in child[-1]["messages"][-1]["content"]
        assert 'state="completed"' in requests[-1]["messages"][-1]["content"]
    finally:
        await base.close()


@pytest.mark.asyncio
async def test_native_bash_shares_workspace_with_python_node_and_document_commands(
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
        raise AssertionError("Native commands do not use the resource gateway")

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
        assert all(s in str(answers[-2]) for s in ("/bin/markitdown", "核对表", "读取附件"))
    finally:
        await base.close()
