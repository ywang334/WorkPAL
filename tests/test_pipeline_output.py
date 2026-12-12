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
    from packages.adapters.pipeline_output import OfficeStep

    output = PipelineOutput()
    reported = []
    step = OfficeStep("run", "text", "office", "user", secret="test-secret", on_progress=reported.append)
    output.steps["session"] = step

    def message(identifier, parent="user"):
        output.accept({"type": "message.updated", "properties": {"info": {
            "id": identifier, "sessionID": "session", "parentID": parent,
            "agent": "office", "role": "assistant",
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
    assert reported == ["正在思考", "正在生成回答"]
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
