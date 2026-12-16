
import pytest

from packages.adapters.chat_context import TurnResources
from packages.domain.core import DomainError
from tests.test_office_platform import office as office_fixture

office = office_fixture


def test_private_resources_are_authorized_and_never_replay_the_user_message():
    request = "请查明项目金额。" + "正文" * 50000 + "项目金额为三元。" + "尾" * 2000
    skill = "资料" * 15000 + "审批规则"
    snapshot = {"content": {}, "skills": [{"id": "private", "title": "方法", "markdown": skill}]}
    resources = TurnResources(snapshot, [])
    parts = resources.parts(snapshot, {"content": request, "skill": {"id": "private"}})
    assert parts[0] == {"type": "text", "text": request}
    assert "private" in parts[1]["text"] and "审批规则" not in str(parts)
    with pytest.raises(DomainError):
        resources.read("another")
    assert set(resources.items) == {"private"}
    page = resources.read("private")
    assert page["text"] + resources.read("private", page["next_offset"])["text"] == skill


def test_no_catalog_or_manual_selection(office):
    from tests.test_office_platform import headers
    from tests.test_office_conversion_review import conversation
    _, c=office
    assert c.get("/api/v1/tools").status_code == 404
    assert all("tools" not in r["content"] for r in c.get("/api/v1/agents").json()["items"])
    url=f"/api/v1/conversations/{conversation(c)}/messages"
    assert c.post(url,headers=headers(c),json={"content":"hello","tool_ids":["run_python"]}).status_code==422
