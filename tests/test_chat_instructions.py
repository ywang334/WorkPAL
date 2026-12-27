"""Exercise in-flight user messages against the bundled OpenCode server."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from apps.orchestrator.main import create_app
from packages.adapters.chat_protocol import ChatInputs
from packages.adapters.example import ExampleObservationSource
from packages.adapters.opencode import OpenCodeClient
from packages.workpal import configuration
from tests.fakes import FakeClient
from tests.test_office_conversion_review import conversation
from tests.test_office_native import assistant
from tests.test_office_platform import PASSWORD, headers, login, register, wait_execution
from tests.test_user_sandbox import config, model

QUESTIONS = [
    {
        "header": "金额",
        "question": "金额采用哪种单位？",
        "options": [
            {"label": "万元", "description": "便于汇总"},
            {"label": "元", "description": "保留原始精度"},
        ],
    },
    {
        "header": "范围",
        "question": "哪些区域需要汇总？",
        "multiple": True,
        "options": [
            {"label": "华东", "description": "东部地区"},
            {"label": "华南", "description": "南部地区"},
        ],
    },
]


@pytest.fixture
def native(tmp_path, monkeypatch):
    started, proceed = threading.Event(), threading.Event()

    def script(messages, names):
        if not names:
            return
        if not started.is_set():
            started.set()
            proceed.wait(20)
        if "确认口径" in str(messages):
            calls = sum(m["role"] == "tool" for m in messages)
            if calls == 0:
                return "workpal_load_tools", {"names": ["question"]}
            if calls == 1:
                if "同时" in str(messages):
                    return [("question", {"questions": [item]}) for item in QUESTIONS]
                return "question", {"questions": QUESTIONS}
        if "检查文件" in str(messages):
            calls = sum(m["role"] == "tool" for m in messages)
            if calls == 0:
                return "workpal_load_tools", {"names": ["bash", "workpal_read_resource"]}
            if calls == 1:
                return "bash", {
                    "description": "生成测试文件",
                    "command": "sleep 2; echo preserved > /output/result.txt",
                }
            if calls == 2:
                return "workpal_read_resource", {"resource": "files"}

    generator = model.__wrapped__(SimpleNamespace(param=script))
    port, seen = next(generator)
    monkeypatch.setitem(configuration()["scheduling"], "per_model", 1)
    cfg = config(tmp_path, port)
    app = create_app(
        cfg, client_factory=lambda _: FakeClient(), source_factory=ExampleObservationSource
    )
    try:
        with TestClient(app) as c:
            app.state.platform.initialize_admin("admin", "管理员", PASSWORD)
            login(c)
            chat = app.state.chat
            chat.client = OpenCodeClient(cfg)
            chat.client.ready = True
            chat.isolate = chat.sessions.isolate = True
            try:
                yield app, c, started, proceed, seen
            finally:
                proceed.set()
                c.portal.call(chat.client.close)
    finally:
        generator.close()


def start(c, content):
    path = f"/api/v1/conversations/{conversation(c)}/messages"
    response = c.post(path, headers=headers(c), json={"content": content})
    assert response.status_code == 202
    return path, response.json()["id"]


def steer(c, eid, text, key=None):
    return c.post(
        f"/api/v1/executions/{eid}/messages", headers=headers(c, key), json={"content": text}
    )


def wait_questions(c, eid, count=1):
    for _ in range(240):
        run = c.get(f"/api/v1/executions/{eid}").json()
        if len(run["questions"]) == count:
            return run
        assert run["status"] in ("queued", "running"), run
        time.sleep(0.05)
    pytest.fail(str(run["events"]))


def test_native_questions_and_answers(native):
    app, c, _, proceed, seen = native
    proceed.set()
    path, eid = start(c, "确认口径")
    run = wait_questions(c, eid)
    (question,) = run["questions"]
    assert set(question) == {"id", "questions"}
    assert question["questions"][0] == {**QUESTIONS[0], "multiple": False, "custom": True}
    assert question["questions"][1]["multiple"]
    assert "等待你确认" in [e["label"] for e in run["events"]]
    cid = run["conversation_id"]
    assert c.get(f"/api/v1/executions?conversation_id={cid}").json()[0]["questions"] == [question]
    url = f"/api/v1/executions/{eid}/questions/" + question["id"]
    body = {"answers": [["千元"], ["华东", "华南", "华北"]]}
    other = TestClient(app)
    register(other, "another")
    assert other.get(f"/api/v1/executions/{eid}").status_code == 404
    assert other.post(url, headers=headers(other), json=body).status_code == 404
    other.close()
    assert c.post(url + "stale", headers=headers(c), json=body).status_code == 409
    for invalid in (
        {},
        {"answers": []},
        {"answers": [[], ["华东"]]},
        {"answers": [["万元", "元"], ["华东"]]},
    ):
        assert c.post(url, headers=headers(c), json=invalid).status_code == 422
    assert wait_questions(c, eid)["questions"] == [question]
    assert c.post(url, headers=headers(c), json=body).status_code == 200
    assert c.post(url, headers=headers(c), json=body).status_code == 409
    result = wait_execution(c, eid)
    assert result["status"] == "succeeded" and not result["questions"]
    assert len(c.get(path).json()["items"]) == 2
    requests = [r for _, _, r in seen if r.get("tools")]
    assert len(requests) == 3
    reply = requests[-1]["messages"][-1]
    assert reply["role"] == "tool"
    assert all(text in reply["content"] for text in ("千元", "华东", "华南", "华北"))
    assert not app.state.chat.questions


def test_native_dismiss_with_supplement_and_stop(native, monkeypatch):
    app, c, _, proceed, seen = native
    proceed.set()
    _, eid = start(c, "确认口径")
    (question,) = wait_questions(c, eid)["questions"]
    channel = app.state.chat.questions[eid]
    api = channel.client.api
    order = []

    async def delayed(method, path, **kwargs):
        if path.endswith("/prompt_async"):
            await asyncio.sleep(0.25)
            order.append("instruction")
        if path.endswith("/reply"):
            order.append("reply")
        return await api(method, path, **kwargs)

    monkeypatch.setattr(channel.client, "api", delayed)
    assert steer(c, eid, "保留两种单位").status_code == 202
    url = f"/api/v1/executions/{eid}/questions/" + question["id"]
    assert c.post(url, headers=headers(c), json={"answers": None}).status_code == 200
    assert order == ["instruction", "reply"]
    result = wait_execution(c, eid)
    assert result["status"] == "succeeded" and not result["questions"]
    requests = [r for _, _, r in seen if r.get("tools")]
    assert "保留两种单位" in str(requests[-1]["messages"])
    assert any(
        str(m["content"]).count("Unanswered") == 2
        for m in requests[-1]["messages"]
        if m["role"] == "tool"
    )
    _, eid = start(c, "确认口径")
    (question,) = wait_questions(c, eid)["questions"]
    url = f"/api/v1/executions/{eid}"
    result = c.post(url + "/cancel", headers=headers(c)).json()
    assert result["status"] == "cancelled" and not result["questions"]
    assert (
        c.post(
            url + "/questions/" + question["id"], headers=headers(c), json={"answers": None}
        ).status_code
        == 409
    )
    assert not app.state.chat.questions


def test_parallel_questions_have_independent_results(native):
    app, c, _, proceed, seen = native
    proceed.set()
    _, eid = start(c, "同时确认口径")
    first, second = wait_questions(c, eid, 2)["questions"]
    url = f"/api/v1/executions/{eid}/questions/"
    for index, q in enumerate((second, first)):
        label = q["questions"][0]["options"][0]["label"]
        assert (
            c.post(url + q["id"], headers=headers(c), json={"answers": [[label]]}).status_code
            == 200
        )
        if not index:
            assert wait_questions(c, eid)["questions"] == [first]
    assert wait_execution(c, eid)["status"] == "succeeded"
    final = [r for _, _, r in seen if r.get("tools")][-1]["messages"]
    assert all(
        value in str([m for m in final if m["role"] == "tool"]) for value in ("万元", "华东")
    )


def test_instructions_join_the_running_model_call_without_replaying(native):
    app, c, started, proceed, seen = native
    path, eid = start(c, "初始任务")
    assert started.wait(15)
    other = TestClient(app)
    register(other, "another")
    assert steer(other, eid, "越权").status_code == 404
    other.close()
    assert steer(c, eid, "  ").status_code == 422
    key = "one-correction"
    sent = steer(c, eid, "改成表格", key)
    assert sent.status_code == 202, sent.text
    assert steer(c, eid, "改成表格", key).json() == sent.json()
    assert steer(c, eid, "不同内容", key).status_code == 409
    assert steer(c, eid, "金额用万元").status_code == 202

    async def native_text():
        chat = app.state.chat
        scope = next(iter(chat.scopes.values()))
        session = chat.get_row(eid)["data"]["session_id"]
        rows = await scope["client"].api("GET", f"/session/{session}/message")
        return [part["text"] for row in rows for part in row["parts"] if part["type"] == "text"]

    for _ in range(80):
        if "金额用万元" in c.portal.call(native_text):
            break
        time.sleep(0.05)
    assert c.portal.call(native_text) == ["初始任务", "改成表格", "金额用万元"]
    proceed.set()
    result = wait_execution(c, eid)
    assert result["status"] == "succeeded", result
    rows = c.get(path).json()["items"]
    assert [m["content"] for m in rows] == ["初始任务", "改成表格", "金额用万元", "检查完成"]
    assert {m["execution_id"] for m in rows} == {eid}
    requests = [r for _, _, r in seen if r.get("tools")]
    assert len(requests) == 2
    assert "- question — " in requests[0]["tools"][0]["function"]["description"]
    for text in ("初始任务", "改成表格", "金额用万元"):
        assert str(requests[-1]["messages"]).count(text) == 1
    assert steer(c, eid, "太迟了").status_code == 409
    assert steer(c, eid, "改成表格", key).json() == sent.json()
    assert not app.state.chat.inputs


def test_instruction_during_native_tool_preserves_delivery(native):
    app, c, started, proceed, seen = native
    proceed.set()
    path, eid = start(c, "检查文件")
    assert started.wait(15)
    for _ in range(120):
        labels = [e["label"] for e in c.get(f"/api/v1/executions/{eid}").json()["events"]]
        if "正在沙箱中执行命令" in labels:
            break
        time.sleep(0.05)
    assert "正在沙箱中执行命令" in labels
    assert steer(c, eid, "保留原始数据").status_code == 202
    result = wait_execution(c, eid)
    assert result["status"] == "succeeded", result
    assert len(result["files"]) == 1
    assert c.get(result["files"][0]["download_url"]).content == b"preserved\n"
    requests = [r for _, _, r in seen if r.get("tools")]
    assert "保留原始数据" in str(requests[2]["messages"])
    assert "正在读取授权资料" in [e["label"] for e in result["events"]]
    assert len(c.get(path).json()["items"]) == 3


def test_queued_instructions_survive_and_cancellation_stops_admission(native):
    app, c, started, proceed, seen = native
    _, active = start(c, "第一个会话")
    assert started.wait(20)
    path, queued = start(c, "第二个会话")
    assert c.get(f"/api/v1/executions/{queued}").json()["status"] == "queued"
    assert steer(c, queued, "按月整理").status_code == 202
    assert steer(c, active, "取消前的要求").status_code == 202
    cancelled = c.post(f"/api/v1/executions/{active}/cancel", headers=headers(c))
    assert cancelled.json()["status"] == "cancelled"
    assert steer(c, active, "不应接收").status_code == 409
    proceed.set()
    assert wait_execution(c, queued)["status"] == "succeeded"
    requests = [r for _, _, r in seen if r.get("tools")]
    final = str(requests[-1]["messages"])
    assert "第二个会话" in final and "按月整理" in final and "取消前的要求" not in final
    assert [m["content"] for m in c.get(path).json()["items"]] == [
        "第二个会话",
        "按月整理",
        "检查完成",
    ]
    assert not app.state.chat.inputs


async def test_instruction_at_completion_boundary_sends_only_delta(tmp_path):
    client = OpenCodeClient(config(tmp_path))
    bound = []
    inbox = ChatInputs(bound.append)
    submissions = []

    async def post(method, path, json):
        assert method == "POST" and path == "/session/ses_test/message"
        submissions.append(json)
        if len(submissions) == 1:
            inbox.add("调整要求")
            return assistant(json["messageID"], text="旧结果")
        return assistant(json["messageID"], text="已调整")

    client.api = post
    try:
        text = await client._chat_completion(
            "ses_test",
            {"messageID": "msg_test", "parts": [{"type": "text", "text": "初始"}]},
            inputs=inbox,
        )
        assert text == "已调整"
        assert [q["parts"][0]["text"] for q in submissions] == ["初始", "调整要求"]
        assert bound == [submissions[1]["messageID"]]
    finally:
        await client.close()


async def test_delayed_old_result_cannot_finish_newer_instruction(tmp_path):
    client = OpenCodeClient(config(tmp_path))
    inbox = ChatInputs(lambda _: None)
    accepted = asyncio.Event()
    calls = []

    async def api(method, path, **options):
        if method == "GET":
            return {"info": {"id": "msg_first"}}
        calls.append(options["json"])
        if path.endswith("/prompt_async"):
            accepted.set()
            return
        inbox.add("补充")
        await accepted.wait()
        return assistant("msg_first", text="旧结果")

    async def latest(session):
        return assistant(calls[-1]["messageID"], text="新结果")

    client.api, client.latest = api, latest
    try:
        text = await client._chat_completion("ses_test", {"messageID": "msg_first"}, inputs=inbox)
        assert text == "新结果" and len(calls) == 2
    finally:
        await client.close()


async def test_question_recovery_is_scoped_and_serializes_competing_replies():
    from packages.adapters.chat_questions import QuestionChannel
    from packages.adapters.pipeline_output import PipelineOutput
    from packages.domain.core import DomainError

    posted = []
    signal = asyncio.Event()
    output = PipelineOutput()
    root = "ses_root"
    items = [
        {
            "id": "que_" + sid,
            "sessionID": sid,
            "questions": [{**QUESTIONS[0], "header": "private-token", "custom": False}],
        }
        for sid in ("ses_child", "ses_other", "ses_cycle")
    ]

    async def api(method, path, **kwargs):
        if path == "/question":
            return items
        if path.startswith("/session/"):
            sid = path.split("/")[-1]
            return {"id": sid, "parentID": {"ses_child": root, "ses_cycle": "ses_cycle"}.get(sid)}
        posted.append((method, path, kwargs["json"]))
        await asyncio.sleep(0)
        return True

    channel = QuestionChannel(
        SimpleNamespace(api=api, pipeline_output=output),
        root,
        "private-token",
        lambda *a, **kw: signal.set(),
    )
    try:
        # A lost SSE event is recovered from the native list while disconnected.
        await asyncio.wait_for(signal.wait(), 4)
        assert list(channel.pending) == ["que_ses_child"]
        assert "private-token" not in channel.pending["que_ses_child"].model_dump_json()
        with pytest.raises(DomainError, match="选项"):
            await channel.respond("que_ses_child", [["其他"]], lambda: True)
        replies = await asyncio.gather(
            *(
                channel.respond("que_ses_child", [[choice]], lambda: True)
                for choice in ("元", "万元")
            ),
            return_exceptions=True,
        )
        assert len(posted) == 1 and posted[0][1] == "/question/que_ses_child/reply"
        assert sum(isinstance(x, DomainError) and x.status == 409 for x in replies) == 1
        assert not channel.pending
    finally:
        await channel.close()
    assert channel.task.done()
