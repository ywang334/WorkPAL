import asyncio
import json
from types import SimpleNamespace

import pytest

from packages.adapters.opencode import OpenCodeClient
from packages.adapters.pipeline_output import PipelineOutput, observe_output
from packages.adapters.pipeline_preview import format_preview


async def test_pipeline_output_streams_only_public_text_for_the_requested_run():
    output = PipelineOutput()
    session, run, step, role = "ses_test", "first-run", "document/plan", "strategy-analysis"
    message = "msg_assistant"

    async def latest(_session):
        return None

    client = SimpleNamespace(
        pipeline_output=output, message_id=OpenCodeClient.message_id, latest=latest,
    )

    def send(kind, **properties):
        output.accept({"type": kind, "properties": properties})

    def part(part_id, kind, **fields):
        send("message.part.updated", part={
            "id": part_id, "sessionID": session, "messageID": message,
            "type": kind, **fields,
        })

    def delta(part_id, text, message_id=message):
        send("message.part.delta", sessionID=session, messageID=message_id,
             partID=part_id, field="text", delta=text)

    async def operation():
        info = {"id": message, "sessionID": session, "role": "assistant", "agent": role}
        send("message.updated", info={**info, "parentID": "unrelated-request"})
        part("unrelated", "text", text="别的请求")
        assert output.snapshot(run) == {}
        send("message.updated", info={**info, "parentID": client.message_id(session)})
        part("reasoning", "reasoning", text="内部内容")
        part("synthetic", "text", text="系统内容", synthetic=True)
        part("text", "text", text="")
        delta("reasoning", "不可展示")
        delta("synthetic", "不可展示")
        delta("text", "错误消息", "msg_wrong")
        delta("text", '{"summary":"公开分析')
        with_stream = output.events(run)
        try:
            assert (await anext(with_stream)).startswith("retry:")
            first = await anext(with_stream)
            assert json.loads(first.removeprefix("data: ")) == {step: "分析摘要 · 公开分析"}
            delta("text", '摘要","receipt":"内部收据","blocks":[{"text":"正文')
            second = await asyncio.wait_for(anext(with_stream), 1)
            assert json.loads(second.removeprefix("data: ")) == {
                step: "分析摘要 · 公开分析摘要\n设计要点 · 正文",
            }
            assert output.snapshot("other-run") == {}
        finally:
            await with_stream.aclose()

    await observe_output(client, run, step, session, role, operation())
    assert output.snapshot(run) == {}


@pytest.mark.parametrize(("value", "expected"), [
    ({"requirements": [{"statement": "核对联锁条件", "id": "INTERNAL-ID"}]}, "需求要点 · 核对联锁条件"),
    ({"decisions": [{"proposal": "检查回路边界", "source_ids": [42]}]}, "设计建议 · 检查回路边界"),
    ({"groups": [{"purpose": "区分采样通道", "points": [{"name": "内部点表"}]}]}, "接口用途 · 区分采样通道"),
    ({"cases": [{"steps": ["检查启动许可"], "refs": ["内部引用"]}]}, "执行步骤 · 检查启动许可"),
    ({"findings": [{"issue": "检查初始状态", "line": 10}], "body": ["内部源代码"]}, "审查发现 · 检查初始状态"),
])
def test_preview_selects_readable_fields_for_all_pipeline_stages(value, expected):
    assert format_preview(json.dumps(value, ensure_ascii=False)) == expected


def test_preview_decodes_partial_text_and_keeps_only_recent_content():
    assert format_preview('```json\n{"summary":"一行\\n二行\\u4e') == "分析摘要 · 一行 二行"
    assert format_preview('未形成可展示的结构') is None
    assert format_preview('{"summary":"{\\"code\\":1}","tools":[{"summary":"内部摘要"}]}') == ""
    value = {"blocks": [{"text": f"第 {i} 段"} for i in range(30)]}
    rendered = format_preview(json.dumps(value, ensure_ascii=False)).splitlines()
    assert len(rendered) == 16 and rendered[0].endswith("第 14 段")
    assert rendered[-1].endswith("第 29 段")


def test_office_activity_tracks_only_current_assistant_and_public_answer():
    from packages.adapters.pipeline_output import ChatStep

    output = PipelineOutput()
    reported = []
    step = ChatStep("run", "text", "assistant", "user", secret="test-secret", on_progress=reported.append)
    output.steps["session"] = step

    def message(identifier, parent="user"):
        output.accept({"type": "message.updated", "properties": {"info": {
            "id": identifier, "sessionID": "session", "parentID": parent,
            "agent": "assistant", "role": "assistant",
        }}})

    def part(key, kind, *, session="session", message_id="first", **data):
        output.accept({"type": "message.part.updated", "properties": {"part": {
            "id": key, "sessionID": session, "messageID": message_id, "type": kind, **data,
        }}})

    def status(phase, text=""):
        assert output.snapshot("run") == {"activity": phase, "text": text}

    message("first")
    part("outside", "reasoning", session="other")
    part("outside", "tool", message_id="other", state={"status": "running"})
    status("reply")
    part("r1", "reasoning", time={"start": 2}, text="private sentinel")
    status("thinking")
    message("another", parent="other")
    part("t1", "tool", state={"status": "pending", "input": {"internal": "unpublished"}})
    part("t2", "tool", state={"status": "running"})
    part("t1", "tool", state={"status": "completed"})
    status("tool")
    part("t2", "tool", state={"status": "error"})
    status("thinking")
    part("r1", "reasoning", time={"start": 2, "end": 3})
    step.part({"id": "r1", "messageID": "first", "type": "reasoning", "time": {"start": 2}}, seed=True)
    part("answer", "text", text="公开回答")
    status("reply", "公开回答")
    message("second")
    part("r1", "reasoning")
    status("reply", "公开回答")
    assert output.snapshot("unrelated") == {}
    assert reported == ["正在思考", "正在准备调用工具", "正在执行工具", "正在思考", "正在生成回答"]
    part("t3", "tool", message_id="second", state={"status": "running"})
    status("tool", "公开回答")
    part("t3", "tool", message_id="second", state={"status": "completed"})
    part("r2", "reasoning", message_id="second", text="内部分析")
    status("thinking", "公开回答")
    part("r2", "reasoning", message_id="second", time={"end": 4})
    part("public", "text", message_id="second", text="")
    status("reply", "公开回答")
    step.append("public", "公开")
    status("reply", "公开")
    step.append("public", "文字")
    assert reported.count("正在生成回答") == 2
    message("third")
    status("reply", "公开文字")
    part("public", "text", message_id="third", text=" \n")
    status("reply", "公开文字")
    part("public", "text", message_id="third", text="test-sec")
    status("reply", "公开文字")
    part("public", "text", message_id="third", text="第三段")
    status("reply", "第三段")


def test_chat_progress_uses_the_remaining_tool_until_all_calls_finish():
    from packages.adapters.pipeline_output import ChatStep

    labels = []
    step = ChatStep("job", "text", "assistant", "user", on_progress=labels.append)
    step.begin_message("answer")

    def tool(name, phase):
        step.part({
            "type": "tool", "messageID": "answer", "id": name, "tool": name,
            "state": {"status": phase, "input": {"name": "pdf", "code": "private"}},
        })

    tool("workpal_run_python", "pending")
    assert labels[-1] == "正在准备运行 Python"
    tool("workpal_run_python", "running")
    tool("skill", "running")
    assert labels[-1] == "正在加载 Skill"
    tool("skill", "completed")
    assert labels[-2:] == ["已加载文档技能 · pdf", "正在隔离环境中运行 Python"]
    tool("workpal_load_tools", "running")
    assert labels[-1] == "正在加载所需工具"
    tool("workpal_read_resource", "running")
    tool("workpal_load_tools", "completed")
    assert labels[-1] == "正在读取授权资料"
    step.part({"type": "reasoning", "messageID": "answer", "id": "r", "time": {"start": 1}})
    assert labels[-1] == "正在读取授权资料"
    tool("workpal_read_resource", "error")
    assert labels[-1] == "正在隔离环境中运行 Python"
    tool("skill", "pending")
    tool("skill", "running")
    assert "正在思考" not in labels and "private" not in str(labels)
    tool("workpal_run_python", "completed")
    assert labels[-1] == "正在思考"
    step.begin_message("next")
    step.part({"type": "text", "messageID": "next", "id": "public", "text": "正文"})
    step.part({"type": "reasoning", "messageID": "next", "id": "late", "time": {"end": 2}})
    assert labels[-1] == "正在生成回答"


async def test_reconnect_after_stalled_event_headers_and_preserve_skill_progress(monkeypatch):
    from contextlib import asynccontextmanager, suppress

    from packages.adapters import pipeline_output

    monkeypatch.setattr(pipeline_output, "EVENT_CONNECT_SECONDS", .05)
    output = PipelineOutput()
    reported = []
    step = pipeline_output.ChatStep("task", "text", "assistant", "prompt", on_progress=reported.append)
    output.steps["session"] = step
    attempts = 0
    notified = asyncio.Event()

    async def latest(session):
        return None

    async def lines():
        yield "data: " + json.dumps({"type": "message.updated", "properties": {"info": {
            "sessionID": "session", "role": "assistant", "agent":"assistant", "parentID":"prompt", "id":"m"}}})
        event = {"type":"message.part.updated", "properties":{"part":{
            "id":"part","messageID":"m","sessionID":"session","type":"tool","tool":"skill",
            "state":{"status":"completed","input":{"name":"xlsx"}}}}}
        for _ in range(2):
            yield "data: " + json.dumps({"payload":event})
        notified.set()
        await asyncio.Event().wait()

    @asynccontextmanager
    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.Event().wait()
        yield SimpleNamespace(raise_for_status=lambda: None, aiter_lines=lines)

    task = asyncio.create_task(output.watch(SimpleNamespace(
        http=SimpleNamespace(stream=stream), latest=latest)))
    try:
        await asyncio.wait_for(notified.wait(), 4)
        assert attempts == 2 and output.connected.is_set()
        assert reported == ["已加载文档技能 · xlsx"]
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    assert not output.connected.is_set()
