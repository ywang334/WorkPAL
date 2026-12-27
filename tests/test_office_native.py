"""Regression tests for the native OpenCode route and the durable stage runtime."""

import asyncio
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.orchestrator.config import Settings
from apps.orchestrator.workflow import QueuedWorkflow, WorkflowRuntime
from packages.adapters.assistant_profile import (
    DOCUMENT_SKILLS,
    NATIVE_SKILLS,
    native_skills,
)
from packages.adapters.chat_context import ASSISTANT_TOOLS
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.pipeline_output import ChatStep
from packages.domain.core import DomainError
from packages.workpal import ROOT
from tests.test_office_conversion_review import conversation, turn
from tests.test_office_platform import office as office_fixture
from tests.workspace import sample_turn

office = office_fixture


def test_offline_wheels_match_bundled_python():
    # The developer interpreter can differ from the one shipped in the guest.
    check = """
from importlib.metadata import distributions
from packaging.tags import parse_tag, sys_tags
from pathlib import Path
supported = set(sys_tags())
for folder in ("python", "addons", "documents", "document-tools/python"):
    kit = Path("runtime/sandbox") / folder
    wheels = list(distributions(path=[str(kit)]))
    assert wheels, kit
    for wheel in wheels:
        tags = [line[5:].strip() for line in (wheel.read_text("WHEEL") or "").splitlines()
                if line.startswith("Tag: ")]
        assert any(parse_tag(tag) & supported for tag in tags), (folder, wheel.name, tags)
"""
    subprocess.run(
        [ROOT / "runtime/python/bin/python3", "-I", "-B", "-c", check],
        cwd=ROOT, timeout=60, check=True,
    )


def rules():
    return [{"permission": "*", "pattern": "*", "action": "allow"}]


def test_document_skill_mounts_use_the_full_bundled_tree():
    folders = dict(native_skills(ROOT / "catalog"))
    assert set(folders.values()) == {"/skills/" + name for name in NATIVE_SKILLS}
    for path, target in folders.items():
        directory = "workpal-skills" if target in ("/skills/batch-files", "/skills/skill-creator") else "document-skills"
        assert path == ROOT / "catalog" / directory / target.split("/")[-1]
        assert (path / "SKILL.md").read_text().count("```") % 2 == 0


async def test_profile_controls_tool_access_without_extra_prompt():
    client = OpenCodeClient(Settings(provider="test", model="test")).for_profile("assistant")
    client.ready = True
    client.isolated = True
    client.create_session = AsyncMock(return_value="ses_test")
    client.api = AsyncMock(side_effect=[[{"name": "assistant", "permission": rules()}], ["workpal_" + name for name in ASSISTANT_TOOLS]])
    client._chat_completion = AsyncMock(return_value="done")
    try:
        await client.chat_turn({"id":"test","content":{}, "skills":[]}, {}, [], "test_token", lambda _: None)
        body = client._chat_completion.await_args.args[1]
        assert body["agent"] == "assistant"
        assert "system" not in body and "tools" not in body
        assert "Adapted from" not in str(body)
    finally:
        await client.close()


def test_upstream_skills_keep_their_reference_material():
    assert set(DOCUMENT_SKILLS) == {"docx","xlsx","pptx","pdf"}
    root = ROOT / "catalog/document-skills/pdf"
    assert (root / "FORMS.md").is_file() and (root / "REFERENCE.md").is_file()
    assert (root / "scripts/extract_form_structure.py").is_file()


def test_host_rejects_execution_even_with_an_active_turn(office):
    app, c = office
    engine = app.state.chat

    async def reply(snapshot, message, files, token, on_session):
        on_session("ses_test")
        for name in ("python", "node", "bash"):
            with pytest.raises(DomainError) as error:
                await engine.call(token, name, {"code": "print(42)"})
            assert error.value.status == 403
        return "测试完成"

    app.state.client.chat_turn = reply
    turn(c, conversation(c), "检查可用工具")


def test_progress_reveals_only_document_skill_name_once():
    progress = []
    step = ChatStep("job", "text", "assistant", "parent", on_progress=progress.append)
    step.begin_message("msg")
    for name in ["pdf", "pdf", "private", None]:
        step.part(dict(id="part", messageID="msg", type="tool", tool="skill",
                       state={"status": "completed", "input": {"name": name, "token": "private"}}))
    assert progress == ["已加载文档技能 · pdf"]


def test_native_progress_keeps_commands_private():
    progress = []
    step = ChatStep("job", "text", "assistant", "parent", on_progress=progress.append)
    step.begin_message("msg")
    for status in ("pending", "running", "running", "completed", "completed"):
        step.part({
            "id": "local", "messageID": "msg", "type": "tool", "tool": "bash",
            "state": {"status": status, "input": {"command": "echo private", "description": "private"}},
        })
    assert progress == [
        "正在准备沙箱命令", "正在沙箱中执行命令", "已取得命令执行结果", "正在思考"
    ]
    step.begin_message("next")
    assert step.used_tools and not step.tool_parts


async def test_workflow_queue_survives_cancel_and_stops_on_shutdown():
    class Demo(QueuedWorkflow):
        def __init__(self, db, platform, client):
            self.init_queue()
            self.jobs = ["later", "earlier"]
            self.store = self
            self.events = asyncio.Queue()

        def list(self, **kwargs):
            assert kwargs == {"kind": "run", "status": "queued"}
            return [{"id": x, "data": {"public": {"created_at": x}}} for x in self.jobs]

        async def process(self, key):
            self.jobs.remove(key)
            self.events.put_nowait(key)
            await asyncio.Event().wait()

    stage = SimpleNamespace(name="demo", requires=(), engine=Demo)
    runtime = WorkflowRuntime([stage], None, None, lambda name: name)
    with pytest.raises(ValueError):
        WorkflowRuntime([stage, stage], None, None, lambda name: name)
    engine = runtime.engines["demo"]
    worker, = runtime.start()
    try:
        assert await asyncio.wait_for(engine.events.get(), 2) == "earlier"
        engine.active_task.cancel()
        assert await asyncio.wait_for(engine.events.get(), 2) == "later"
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert engine.active_task is engine.active_id is None


def test_configured_model_limits_and_process_ceiling():
    from packages.adapters.model_config import parse_model_services
    from scripts.launch_opencode import configure_output_limit
    values = [("small", 32768, None), ("general", 262144, None), ("large", 262144, 131072),
              ("constrained", 262144, 8192)]
    services = parse_model_services({
        "default": "general",
        "services": [
            dict(id=name, name=name, model=name, context_tokens=context, mode="local",
                 base_url="http://localhost:8000/v1", api_key="test",
                 **({"output_tokens": cap} if cap else {})) for name, context, cap in values
        ],
    })
    assert [s.connection.opencode_output_tokens for s in services.items] == [16384, 65536, 131072, 8192]
    key = "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"
    env = {}
    configure_output_limit(services.items, env)
    assert env[key] == "131072"
    env[key] = "14000"
    configure_output_limit(services.items, env)
    assert env[key] == "14000"


def assistant(parent, finish="stop", text="done"):
    return {
        "info": {"sessionID": "ses_test", "parentID": parent, "agent": "assistant", "id":"msg_result", "role":"assistant",
                 "time": {"completed": 1}, "finish": finish,
                 "tokens": {"input": 50, "output": 100, "reasoning": 120, "secret": "hidden"}},
        "parts": [{"type": "text", "text": text}, {"type": "reasoning", "text": "hidden"}],
    }


async def test_continue_same_session_without_replaying_original(caplog):
    client = OpenCodeClient(Settings(provider="test", model="test"))
    posted = []
    def answer(method, path, json):
        posted.append(json)
        assert path == "/session/ses_test/message"
        if len(posted) == 1:
            return assistant(json["messageID"], "length", "第一段")
        return assistant(json["messageID"], "stop", "第二段")
    client.api = AsyncMock(side_effect=answer)
    resumes = []
    body = {"messageID": "msg_initial", "variant": "high", "parts": [{"text": "private request"}], "tools": {"workpal_calculate": False}}
    try:
        text = await client._chat_completion("ses_test", body,
                                               on_continue=lambda *args: resumes.append(args))
        assert text == "第一段第二段"
        assert len(posted) == 2 and posted[1]["variant"] == "high"
        assert posted[1]["messageID"] != posted[0]["messageID"]
        assert resumes == [(posted[1]["messageID"], 1, 2)]
        assert "private request" not in str(posted[1]["parts"]) and "hidden" not in caplog.text
        assert "reasoning" in caplog.text
    finally:
        await client.close()


@pytest.mark.parametrize("reason,expected,total", [
    ("length", "OFFICE_OUTPUT_TRUNCATED", 3), ("content-filter", "OFFICE_MODEL_STOPPED", 1),
    ("mismatched", "RESULT_UNKNOWN", 1), ("pending", "RESULT_UNKNOWN", 1),
])
async def test_bounded_recovery_and_unsafe_stops(reason, expected, total):
    client = OpenCodeClient(Settings(provider="test", model="test"))
    def answer(method, path, json):
        parent = "another" if reason == "mismatched" else json["messageID"]
        return assistant(parent, "content-filter" if reason == "content-filter" else "length")
    def resume(*args):
        if reason == "pending":
            raise DomainError("RESULT_UNKNOWN")
        return True
    client.api = AsyncMock(side_effect=answer)
    try:
        with pytest.raises(DomainError) as exc:
            await client._chat_completion("ses_test", {"messageID": "m"}, on_continue=resume)
        assert exc.value.code == expected and client.api.await_count == total
    finally:
        await client.close()


async def test_transport_interruption_only_polls_no_second_send(monkeypatch):
    import httpx
    client = OpenCodeClient(Settings(provider="test", model="test"))
    client.api = AsyncMock(side_effect=httpx.ReadTimeout("interrupted"))
    client.latest = AsyncMock(side_effect=[httpx.ReadTimeout("unknown")]*7 + [assistant("m")])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    try:
        assert await client._chat_completion("ses_test", {"messageID":"m"}) == "done"
        assert client.api.await_count == 1 and client.latest.await_count == 8
    finally:
        await client.close()


@pytest.mark.parametrize("exhausted", [False, True])
def test_tool_outputs_survive_length_without_duplicate_writes(office, exhausted):
    from tests.test_office_platform import headers, wait_execution
    app, c = office
    runtime = OpenCodeClient(Settings(provider="test", model="test"))
    runtime.ready = True
    runtime.isolated = True
    runtime.create_session = AsyncMock(return_value="ses_test")
    sent = []
    async def api(method, path, **kw):
        if path == "/agent":
            return [{"name":"assistant", "permission":rules()}]
        if path == "/experimental/tool/ids":
            return ["workpal_" + name for name in ASSISTANT_TOOLS]
        body = kw["json"]
        sent.append(body["messageID"])
        assert "context_token" not in str(body) and token not in str(body)
        if len(sent) == 1:
            await sample_turn(app.state.chat, token, "python", {
                "code": "from docx import Document; doc=Document(); doc.add_paragraph('任务材料'); doc.save('记录.docx')"
            })
        result = assistant(body["messageID"], "length" if len(sent)==1 or exhausted else "stop", "完成")
        if len(sent) == 1:
            result["parts"].insert(0, {"type": "tool", "tool": "bash"})
        return result
    runtime.api = api
    token = None
    async def capture(snapshot, message, files, handle, on_session):
        nonlocal token
        token = handle
        return await runtime.chat_turn(snapshot, message, files, handle, on_session)
    app.state.client.chat_turn = capture
    try:
        chat = conversation(c)
        resp = c.post(f"/api/v1/conversations/{chat}/messages", headers=headers(c), json={"content":"整理材料"})
        end = wait_execution(c, resp.json()["id"])
        assert len(end["files"]) == 1 and len(set(sent)) == (3 if exhausted else 2), end
        assert c.get(end["files"][0]["download_url"]).content.startswith(b"PK")
        assert any("接续" in e["label"] for e in end["events"])
        if exhausted:
            assert end["status"]=="failed" and "保留 1 个文件" in end["error"]
            assert end["result"]["partial"] is True
            assert end["result"]["message"] == "【未完成的正文】\n\n完成"
        else:
            assert end["status"]=="succeeded" and end["result"]["message"]=="完成"
    finally:
        asyncio.run(runtime.close())


def test_exhausted_text_retains_public_partial_without_credential(office):
    from tests.test_office_platform import headers, wait_execution
    app, c = office

    async def truncated(snapshot, message, files, token, on_session):
        error = DomainError("OFFICE_OUTPUT_TRUNCATED", "未完成", 503)
        error.partial_text = "第一部分 " + token + " 第二部分 " + token[:20]
        raise error

    app.state.client.chat_turn = truncated
    chat = conversation(c)
    response = c.post(f"/api/v1/conversations/{chat}/messages", headers=headers(c),
                      json={"content":"请写一段文章"})
    run = wait_execution(c, response.json()["id"])
    assert run["status"] == "failed" and run["result"]["partial"]
    assert run["result"]["message"].strip() == "【未完成的正文】\n\n第一部分 [已隐藏执行凭证] 第二部分"
    assert not run["files"]


async def test_stale_message_after_disconnect_is_not_replayed(monkeypatch):
    import httpx

    client = OpenCodeClient(Settings(provider="test", model="test"))
    stale = assistant("m", "length", "正文")
    parent = "msg_next"
    monkeypatch.setattr("packages.adapters.chat_protocol.message_id",lambda: parent)
    client.api = AsyncMock(side_effect=[stale, httpx.ReadTimeout("unknown")])
    client.idle = AsyncMock(return_value=False)
    client.latest = AsyncMock(side_effect=[stale, assistant(parent, "stop", "结束")])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    try:
        text = await client._chat_completion("ses_test", {"messageID":"m"}, on_continue=lambda *a: False)
        assert text == "正文结束"
        assert client.api.await_count == 2 and client.latest.await_count == 2
    finally:
        await client.close()


async def test_transport_preserves_large_responses_for_each_profile():
    import httpx

    client = OpenCodeClient(Settings(provider="test", model="test"))
    await client.close()
    raw = "x" * 2_100_000
    client.http = httpx.AsyncClient(
        base_url="http://models.invalid",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"body":raw})),
    )
    try:
        assert (await client.for_profile("assistant").api("GET", "/test"))["body"] == raw
        assert (await client.for_profile("detail").api("GET","/test"))["body"] == raw
    finally:
        await client.close()


def test_existing_general_conversation_uses_current_profile_and_keeps_prior_messages(office):
    from sqlalchemy import select

    from packages.adapters.platform_store import resources, versions
    from packages.adapters.resource_library import GENERAL_AGENT
    from tests.test_office_platform import headers

    app, client = office
    chat = conversation(client)
    app.state.client.chat_turn = AsyncMock(return_value="已记录事项。")
    turn(client, chat, "请记下星期三的会议")
    library = app.state.chat.resources
    with app.state.platform.engine.begin() as conn:
        row = conn.execute(select(resources).where(resources.c.id == GENERAL_AGENT)).mappings().one()
        skill = {**row["draft"], "instructions": "obsolete-prompt"}
        conn.execute(versions.update().where(
            versions.c.resource_id == GENERAL_AGENT, versions.c.version == row["published_version"]
        ).values(content=skill))
        conn.execute(resources.update().where(resources.c.id == GENERAL_AGENT).values(draft=skill))
    library.seed(row["owner_id"])
    version = library.get(GENERAL_AGENT, row["owner_id"]).published_version
    assert version > 1
    library.seed(row["owner_id"])
    assert library.get(GENERAL_AGENT, row["owner_id"]).published_version == version

    async def current(snapshot, message, files, token, on_session):
        assert snapshot["version"] == version
        assert "obsolete-prompt" not in str(snapshot["skills"])
        assert "部门办公助手" not in str(snapshot)
        return "继续处理。"

    app.state.client.chat_turn = current
    turn(client, chat, "继续")
    base = f"/api/v1/conversations/{chat}"
    messages = client.get(base + "/messages").json()["items"]
    assert len(messages) == 4 and "星期三" in messages[0]["content"]
    assert client.patch(base, headers=headers(client), json={"title":"会议"}).status_code == 200
    assert client.request("DELETE",base,headers=headers(client)).status_code in (200,204)
    assert client.get(base + "/messages").status_code == 404

