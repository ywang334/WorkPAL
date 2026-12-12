import json

from tests.test_office_platform import office  # noqa: F401
from packages.adapters.office_context import OfficeContext, search_tools


def test_long_task_and_skills_are_searchable_without_losing_the_original():
    request = "请查明项目金额。"+ "正文" * 50000 + "项目金额为三元。" + "尾" * 2000
    skill = "资料" * 10000 + "审批规则"
    ctx = OfficeContext({"content": {}, "skills": [{"markdown": skill}]},
                        [{"role": "user", "content": request}], [])
    prompt = ctx.prompt(2048)
    assert len(prompt.encode()) <= 2048
    assert json.loads(prompt)["current_request"]["section"] == "current_request"
    assert ctx.read("current_request", query="项目金额为")["text"].startswith("项目金额为三元")
    assert "审批规则" in ctx.read("skills", query="审批规则")["text"]
    page = ctx.tool_result("k", {"text": request})
    assert page["next_offset"]
    assert ctx.read(page["section"], query="项目金额为")["text"].startswith("项目金额为三元")


def test_tool_discovery_uses_only_enabled_tools_and_returns_exact_schema():
    assert [t["tool"] for t in search_tools("", {"calculate"})["tools"]] == ["calculate"]
    assert not search_tools("extract_archive", {"calculate"})["tools"]
    result = search_tools("calculate", {"calculate"})
    assert "expression" in result["tools"][0]["parameters"]["properties"]


def test_narrow_assistant_discovers_an_unbound_tool_and_rechecks_admin_state(office):
    from packages.domain.core import DomainError
    from tests.test_office_platform import headers, wait_execution

    app, client = office
    agent = next(item for item in client.get("/api/v1/agents").json()["items"]
                 if "calculate" not in item["content"]["tools"])
    task = client.post("/api/v1/conversations", json={"agent_id": agent["id"]}, headers=headers(client)).json()
    url = f"/api/v1/conversations/{task['id']}/messages"

    async def reply(snapshot, history, files, token, on_session):
        on_session("test-discovery")
        directory = await app.state.office.call(token, "search_tools", {"query": ""})
        assert any(item["tool"] == "calculate" for item in directory["tools"])
        assert "calculate" not in snapshot["content"]["tools"]
        result = await app.state.office.call(token, "run_tool", {"tool": "calculate", "arguments": {"expression": "6*7"}})
        assert result["value"] == 42
        assert await app.state.office.call(token, "calculate", {"expression": "6*7"}) == result
        try:
            await app.state.office.call(token, "run_tool", {"tool": "unknown", "arguments": {}})
        except DomainError as exc:
            assert exc.code == "TOOL_FORBIDDEN"
        else:
            raise AssertionError("unknown tool accepted")
        return "42"

    app.state.client.office_chat = reply
    post = client.post(url, json={"content": "请核算", "tool_ids": ["calculate"]}, headers=headers(client))
    assert post.status_code == 202, post.text
    execution = wait_execution(client, post.json()["id"])
    assert execution["status"] == "succeeded"
    assert [event["label"] for event in execution["events"] if event.get("tool") == "calculate"] == [
        "调用工具 · 数值与统计计算", "等待执行结果 · 数值与统计计算", "已完成数值与统计计算",
        "调用工具 · 数值与统计计算", "已复用工具结果 · 数值与统计计算",
    ]
    app.state.office.event(execution["id"], "过期的状态通知")
    assert client.get("/api/v1/executions/" + execution["id"]).json()["events"] == execution["events"]
    user_message = client.get(url).json()["items"][0]
    assert user_message["tools"] == [{"id": "calculate", "title": "数值与统计计算"}]
    assert client.patch("/api/v1/tools/calculate", json={"enabled": False}, headers=headers(client)).status_code == 200
    assert client.post(url, json={"content": "请核算", "tool_ids": ["calculate"]}, headers=headers(client)).status_code == 409
