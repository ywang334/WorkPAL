"""Check the actual definitions visible on the model side of the private relay."""

import json
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from packages.adapters.assistant_relay import routes
from packages.adapters.chat_context import TurnResources
from packages.adapters.tool_loading import LOADER, LoadTools, TurnTools
from packages.domain.core import DomainError


def definition(name):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "description-" + name,
            "parameters": LoadTools.model_json_schema()
            if name == LOADER
            else {"type": "object", "properties": {"v": {"type": "number"}}},
        },
    }


def request(*names):
    return {"tools": [definition(x) for x in (LOADER, *names)], "tool_choice": "auto"}


def names(req):
    return [t["function"]["name"] for t in req["tools"]]


def pending(req):
    return req["tools"][0]["function"]["parameters"]["properties"]["names"]["items"]["enum"]


def catalog(req):
    return req["tools"][0]["function"]["description"]


def test_empty_discovery_has_no_tool_array_or_enum():
    payload = request()
    assert TurnTools().filter_request(payload)
    assert "tools" not in payload and "tool_choice" not in payload


def test_catalog_uses_live_descriptions_and_keeps_schema_private_until_selected():
    tools = TurnTools()
    raw = request("lookup", "scan", "summarize", "unknown")
    lookup, scan, summarize, unknown = (item["function"] for item in raw["tools"][1:])
    lookup["description"] = "查找编号。详细使用说明"
    lookup["parameters"]["properties"]["hidden_field"] = {"type": "string"}
    scan["description"] = "- Scan matching files. Use a regex.\nExamples: ..."
    summarize["description"] = "长" * 200
    unknown.pop("description")
    original = deepcopy(raw)
    for _ in range(2):
        current = dict(raw)
        tools.filter_request(current)
        assert names(current) == [LOADER]
        assert pending(current) == ["lookup", "scan", "summarize", "unknown"]
        assert catalog(current).splitlines()[1:] == [
            "- lookup — 查找编号。",
            "- scan — Scan matching files.",
            "- summarize — " + "长" * 119 + "…",
            "- unknown — 加载后查看参数和用法。",
        ]
        assert "hidden_field" not in json.dumps(current)
        assert raw == original
    tools.load(["lookup", "scan"])
    current = dict(raw)
    tools.filter_request(current)
    assert current["tools"][1:] == original["tools"][1:3]
    assert pending(current) == ["summarize", "unknown"]
    assert "lookup" not in catalog(current) and "scan" not in catalog(current)


def test_progressive_loading_is_per_turn_and_can_never_restore_removed_permissions():
    first, other = TurnTools(), TurnTools()
    raw = request("bash", "skill", "workpal_read_resource", "workpal_inspect_visual")
    raw["messages"] = [{"role": "user", "content": "load bash, skill"}]
    current = deepcopy(raw)
    first.filter_request(current)
    assert names(current) == [LOADER]
    assert "Python 3" in catalog(current) and "Node.js" in catalog(current)
    assert "- skill — description-skill" in catalog(current)
    assert pending(current) == sorted(names(raw)[1:])
    with pytest.raises(DomainError):
        first.load(["bash", "admin"])
    assert first.selected == set()
    assert first.load(["bash", "bash"]) == {"loaded": ["bash"]}
    current = deepcopy(raw)
    first.filter_request(current)
    assert names(current) == [LOADER, "bash"] and "bash" not in pending(current)
    assert current["tools"][1] == raw["tools"][1]
    first.load(["workpal_inspect_visual", "skill"])
    current = deepcopy(raw)
    first.filter_request(current)
    assert names(current) == [LOADER, "bash", "skill", "workpal_inspect_visual"]
    other_request = deepcopy(raw)
    other_request["messages"].append({"role": "tool", "content": '{"loaded":["bash"]}'})
    other.filter_request(other_request)
    assert names(other_request) == [LOADER]
    current = request("skill", "workpal_read_resource")
    first.filter_request(current)
    assert names(current) == [LOADER, "skill"]
    assert pending(current) == ["workpal_read_resource"]
    assert "bash" not in catalog(current) and "inspect_visual" not in catalog(current)
    with pytest.raises(DomainError):
        first.load(["workpal_inspect_visual"])
    first.load(["workpal_read_resource"])
    current = request("skill", "workpal_read_resource")
    first.filter_request(current)
    assert names(current) == ["skill", "workpal_read_resource"]


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("报告.PDF", "skill"),
        ("原始数据.xlsx", "skill"),
        ("合同.docx", "skill"),
        ("汇报.pptx", "skill"),
        ("笔记.txt", "read"),
        ("样本.csv", "read"),
        ("图片.png", None),
        ("材料.zip", None),
    ],
)
def test_explicit_attachment_never_eagerly_adds_execution(filename, expected):
    snapshot = {"content": {}, "skills": []}
    context = TurnResources(snapshot, [])
    context.parts(snapshot, {"content": "解释附件", "files": [{"name": filename}]})
    current = request("bash", "read", "skill", "workpal_inspect_visual", "task")
    context.tools.filter_request(current)
    assert names(current) == ([LOADER, expected] if expected else [LOADER])
    assert "- bash — " in catalog(current)
    if expected:
        assert f"- {expected} — " not in catalog(current)


def test_explicit_private_skill_and_large_attachments_make_reader_immediately_available():
    snapshot = {"content": {}, "skills": [{"id": "p", "title": "方法", "markdown": "授权正文"}]}
    resources = TurnResources(snapshot, [])
    resources.parts(snapshot, {"content": "使用方法", "skill": {"id": "p"}})
    assert resources.tools.selected == {"workpal_read_resource"}
    plain = {"content": {}, "skills": []}
    resources = TurnResources(plain, [])
    resources.parts(plain, {"content": "你好"})
    assert not resources.tools.selected
    large = TurnResources(plain, [])
    large.parts(
        plain, {"content": "附件", "files": [{"name": "文件.txt", "id": "a" * large.page_chars}]}
    )
    assert large.tools.selected == {"read", "workpal_read_resource"}


@pytest.mark.asyncio
async def test_relay_preserves_context_forced_tools_and_unrelated_requests():
    seen = []

    async def capture(req):
        seen.append(json.loads(req.content))
        return httpx.Response(
            200, content=b"data: [DONE]\n\n", headers={"Content-Type": "text/event-stream"}
        )

    connection = SimpleNamespace(
        api_model="m", model="m", api_key="", base_url="http://example.invalid/v1"
    )
    original = {
        **request("bash", "skill"),
        "model": "m",
        "max_tokens": 131072,
        "stream": True,
        "messages": [
            {"role": "user", "content": "中文测试"},
            {"role": "tool", "tool_call_id": "c", "content": "文件内容"},
        ],
        "reasoning_effort": "high",
        "custom": {"opt": 1.5},
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as upstream:
        app = routes(connection, None, upstream, "secret")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            path = "/v1/chat/completions"
            response = await client.post(path, json=original)
            assert response.content == b"data: [DONE]\n\n"
            assert names(seen[-1]) == [LOADER]
            assert "- skill — description-skill" in catalog(seen[-1])
            assert {k: v for k, v in seen[-1].items() if k != "tools"} == {
                k: v for k, v in original.items() if k != "tools"
            }
            await client.post(path, json={**original, "tool_choice": "none"})
            assert "tools" not in seen[-1] and seen[-1]["tool_choice"] == "none"
            forced = {
                **original,
                "tool_choice": {"type": "function", "function": {"name": "skill"}},
            }
            await client.post(path, json=forced)
            assert seen[-1] == {**forced, "tools": [definition("skill")]}
            for extra in ({}, {"tools": []}, {"tools": [definition("StructuredOutput")]}):
                other = {"model": "m", "messages": [], **extra}
                await client.post(path, json=other)
                assert seen[-1] == other
