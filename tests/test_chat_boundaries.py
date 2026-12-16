"""Model configuration, OpenCode messages and WorkPAL transport have separate limits."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.chat_context import TurnResources
from packages.adapters.model_config import parse_model_services
from packages.adapters.opencode import OpenCodeClient
from packages.domain.core import DomainError
from packages.site_settings import resolve_settings
from packages.workpal import configuration
from scripts.launch_opencode import configure_output_limit
from tests.fakes import FakeClient
from tests.test_office_native import assistant


def service(context, output):
    return parse_model_services(
        {
            "default": "test",
            "services": [
                dict(
                    id="test",
                    model="demo",
                    mode="local",
                    api_key="invalid",
                    base_url="http://localhost:8000/v1",
                    context_tokens=context,
                    output_tokens=output,
                    effort_field="reasoningEffort",
                )
            ],
        }
    ).default_service


@pytest.mark.parametrize("context,output", [(4096, 1024), (32768, 24576), (1048576, 196608)])
async def test_user_turn_model_and_tools_pass_through(context, output):
    item = service(context, output)
    model = item.connection
    assert model.provider_config()["provider"][model.provider]["models"]["demo"]["limit"] == {
        "context": context,
        "output": output,
    }
    client = OpenCodeClient(
        Settings(provider=model.provider, model=model.model, model_services=(item,))
    )
    client.ready = True
    client.create_session = AsyncMock(return_value="ses_example")
    client.verify_assistant = AsyncMock(return_value=True)
    client._chat_completion = AsyncMock(return_value="done")
    text = "正文" * 18000 + "中间的关键指令" + "其余材料" * 15000
    message = {"role": "user", "content": text}
    snapshot = {
        "id": "test",
        "content": {},
        "skills": [],
        "effort": "high",
    }
    try:
        await client.chat_turn(snapshot, message, [], "token", lambda _: None)
        request = client._chat_completion.await_args.args[1]
        assert request["parts"] == [{"type": "text", "text": text}]
        assert "system" not in request
        assert request["variant"] == "high"
        assert "tools" not in request
        assert not request.keys() & {"max_tokens", "maxOutputTokens", "steps", "limit"}
    finally:
        await client.close()


def test_only_authorized_file_metadata_is_sent(monkeypatch):
    monkeypatch.setitem(configuration()["transport"], "resource_page_chars", 400)
    files = [{"name": str(i), "id": str(i), "download_url": "/not-for-model"} for i in range(100)]
    snapshot = {"content": {}, "skills": []}
    resources = TurnResources(snapshot, files)
    parts = resources.parts(snapshot, {"content": "问题", "files": files[:50]})
    assert "attachments" in parts[1]["text"]
    for key, length in (("attachments", 50), ("files", 100)):
        page = resources.read(key)
        raw = page["text"]
        while page["next_offset"] is not None:
            page = resources.read(key, page["next_offset"])
            raw += page["text"]
        assert len(json.loads(raw)) == length and "download_url" not in raw


def test_native_callback_uses_transport_limit_and_still_requires_auth(tmp_path, monkeypatch):
    monkeypatch.setitem(configuration()["transport"], "request_bytes", 80000)
    monkeypatch.setenv("WORKPAL_TOOL_SECRET", "test-internal")
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient)
    with TestClient(app) as c:
        path = "/internal/v1/assistant/tools/run_python"
        payload = dict(
            session_id="ses_example",
            assistant_id="msg_example",
            call_id="c",
            arguments={"code": "x" * 41000},
        )
        app.state.chat.gateway.invoke = AsyncMock(return_value={"ok": True})
        assert c.post(path, json=payload).status_code == 404
        app.state.chat.gateway.invoke.assert_not_awaited()


async def test_operator_can_use_the_native_length_stop(monkeypatch):
    limits = resolve_settings({"transport": {"output_continuations": 0}})["transport"]
    monkeypatch.setitem(configuration(), "transport", limits)
    client = OpenCodeClient(Settings(provider="test", model="test"))
    client.api = AsyncMock(return_value=assistant("msg_initial", "length", "保留正文"))
    try:
        with pytest.raises(DomainError) as exc:
            await client._chat_completion(
                "ses_test", {"messageID": "msg_initial"}, on_continue=lambda *_: pytest.fail()
            )
        assert exc.value.partial_text == "保留正文"
        assert client.api.await_count == 1
    finally:
        await client.close()


def test_site_declares_model_capacity_once():
    entries = [
        dict(
            id=f"model-{n}",
            model="demo",
            mode="api",
            api_key="unused",
            base_url="http://localhost:8000/v1",
            context_tokens=262144,
        )
        for n in range(12)
    ]
    entries[1]["output_tokens"] = 196608
    models = parse_model_services({"default": "model-0", "services": entries})
    assert len(models.items) == 12
    assert models.default_service.connection.opencode_output_tokens == 65536
    env = {}
    configure_output_limit(models.items, env)
    key = "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"
    assert env[key] == "196608"
    env[key] = "12345"
    configure_output_limit(models.items, env)
    assert env[key] == "12345"


@pytest.mark.parametrize("inline_tool", [True, False])
@pytest.mark.parametrize("continuation", ["接续部分", "正文开头接续部分"])
async def test_length_after_tool_preserves_written_answer(inline_tool, continuation):
    client = OpenCodeClient(Settings(provider="test", model="test"))
    requests = []

    def respond(method, path, json):
        requests.append(json)
        if len(requests) == 1:
            result = assistant(json["messageID"], "length", "正文开头")
            if inline_tool:
                result["parts"][:0] = [{"type": "text", "text": "处理中"}, {"type": "tool"}]
            return result
        return assistant(json["messageID"], "stop", continuation)

    client.api = AsyncMock(side_effect=respond)
    try:
        text = await client._chat_completion(
            "ses_test", {"messageID": "msg_initial", "variant": "high"}, on_continue=lambda *_: True
        )
        assert text == "正文开头接续部分"
        assert requests[1]["variant"] == "high"
        assert "不得重复写入" in requests[1]["parts"][0]["text"]
    finally:
        await client.close()


def test_long_private_skill_can_be_read_in_full(monkeypatch):
    monkeypatch.setitem(configuration()["transport"], "resource_page_chars", 500)
    text = "开头" + "核对步骤" * 2000 + "结尾"
    context = TurnResources({"skills": [{"id": "private", "markdown": text}]}, [])
    page = context.read("private")
    raw = page["text"]
    while page["next_offset"] is not None:
        page = context.read(page["resource"], page["next_offset"])
        raw += page["text"]
    assert raw == text


def compacted(replay):
    def row(role, name, parts, **fields):
        return {
            "info": dict(
                role=role, id="msg_" + name, sessionID="ses_test", agent="assistant", **fields
            ),
            "parts": parts,
        }

    original = {"type": "text", "text": "本轮原文"}
    answer = assistant("msg_resumed", "stop", "完成")
    answer["parts"][0].update(id="prt_text", messageID=answer["info"]["id"])
    resumed = (
        original
        if replay
        else {
            "type": "text",
            "text": "continue",
            "synthetic": True,
            "metadata": {"compaction_continue": True},
        }
    )
    summary = row("assistant", "summary", [], parentID="msg_auto", summary=True, finish="stop")
    summary["info"]["agent"] = "compaction"
    return [
        row("user", "original", [dict(original, id="prt_1")]),
        row("assistant", "overflow", [], parentID="msg_original"),
        row("user", "auto", [{"type": "compaction", "auto": True}]),
        summary,
        row("user", "resumed", [dict(resumed, id="prt_2")]),
        answer,
    ]


@pytest.mark.parametrize("replay", [True, False])
@pytest.mark.parametrize("disconnect", [True, False])
async def test_native_compaction_continues_and_only_sends_once(replay, disconnect):
    import httpx

    from packages.adapters.pipeline_output import ChatStep, PipelineOutput

    rows = compacted(replay)
    client = OpenCodeClient(Settings(provider="test", model="test"))

    async def api(method, path, **kwargs):
        if method == "GET":
            return rows
        if disconnect:
            raise httpx.ReadTimeout("network")
        return rows[-1]

    client.api = AsyncMock(side_effect=api)
    client.latest = AsyncMock(return_value=rows[-1])
    try:
        assert await client._chat_completion("ses_test", {"messageID": "msg_original"}) == "完成"
        assert sum(c.args[0] == "POST" for c in client.api.await_args_list) == 1
        output = PipelineOutput()
        step = ChatStep("run", "text", "assistant", "msg_original")
        output.steps["ses_test"] = step
        await output.seed(client, "ses_test", step, reconnect=True)
        assert step.parent_id == "msg_resumed" and step.public_text() == "完成"
    finally:
        await client.close()


@pytest.mark.parametrize(
    "change",
    [
        "manual",
        "incomplete",
        "wrong_session",
        "wrong_user",
        "missing",
        "forged",
        "later_user",
        "foreign_agent",
    ],
)
async def test_wrong_or_unverified_compaction_never_authorizes_a_reply(change):
    from packages.adapters.chat_sessions import belongs_to_turn

    rows = compacted(change == "wrong_user")
    answer = rows[-1]["info"]
    if change == "manual":
        rows[2]["parts"][0]["auto"] = False
    if change == "incomplete":
        rows[3]["info"]["finish"] = "length"
    if change == "wrong_session":
        rows[3]["info"]["sessionID"] = "ses_other"
    if change == "wrong_user":
        rows[4]["parts"][0]["text"] = "其他请求"
    if change == "missing":
        rows.pop(0)
    if change == "forged":
        rows[4]["parts"][0]["metadata"] = {}
    if change == "later_user":
        rows.append(rows[0])
    if change == "foreign_agent":
        rows[5]["info"]["agent"] = "another"
    client = Mock(api=AsyncMock(return_value=rows))
    assert not await belongs_to_turn(client, "ses_test", "msg_original", answer)


async def test_partial_registry_does_not_override_other_permissions_or_disable_native_tools():
    from tests.test_office_native import rules

    client = OpenCodeClient(Settings(provider="test", model="test"))
    client.ready = True
    client.isolated=True
    client.api = AsyncMock(
        side_effect=[[{"name": "assistant", "permission": rules()}], ["workpal_run_python"]]
    )
    client.create_session = AsyncMock(return_value="ses_test")
    client._chat_completion = AsyncMock(return_value="ok")
    try:
        await client.chat_turn(
            {"id": "agent", "content": {}, "skills": []},
            {"content": "计算"},
            [],
            "key",
            lambda _: None,
        )
        body = client._chat_completion.await_args.args[1]
        assert client.tools_ready is False
        assert "system" not in body and "variant" not in body
        assert "workpal_calculate" not in body.get("tools", {})
        assert body["parts"] == [{"type": "text", "text": "计算"}]
    finally:
        await client.close()


@pytest.mark.parametrize("filename,expected", [("照片.png", True), ("另一个.png", False)])
async def test_only_original_media_placeholders_may_replace_images(filename, expected):
    from packages.adapters.chat_sessions import belongs_to_turn

    rows = compacted(True)
    rows[0]["parts"].append(
        dict(type="file", mime="image/png", filename="照片.png", url="data:image/png;base64,AAA")
    )
    rows[4]["parts"].append(
        dict(type="text", sessionID="ses_test", text=f"[Attached image/png: {filename}]")
    )
    client = Mock(api=AsyncMock(return_value=rows))
    assert await belongs_to_turn(client, "ses_test", "msg_original", rows[-1]["info"]) is expected
