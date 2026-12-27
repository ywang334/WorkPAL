"""The catalog and the sandbox must resolve the same read-only document skills."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from packages.adapters.chat_context import TurnResources
from packages.adapters.resource_library import GENERAL_AGENT
from packages.domain.core import DomainError
from tests.test_office_platform import headers, register
from tests.test_office_platform import office as office_fixture

office = office_fixture


def test_document_catalog_is_read_only_for_owner_and_member(office):
    app, admin = office
    member = TestClient(app)
    register(member, "document-reader")
    catalog = Path(__file__).resolve().parents[1] / "catalog"
    for client in (admin, member):
        items = client.get("/api/v1/skills").json()["items"]
        assert client.get("/api/v1/skills/" + GENERAL_AGENT).status_code == 404
        assert len(items) == 6
        assert {r["document_skill"]["name"] for r in items} == {"docx", "xlsx", "pptx", "pdf", "batch-files", "skill-creator"}
        for item in items:
            native = item["document_skill"]
            assert not native.get("source")
            assert item["builtin"] and not item["editable"] and not item["archived"]
            path = "/api/v1/skills/" + item["id"]
            assert client.get("/api/v1/agents/" + item["id"]).status_code == 404
            upstream = {"batch-files": "Qwen Code", "skill-creator": "Anthropic"}.get(native["name"])
            assert native["publisher"] == ("WorkPAL" if upstream else "Anthropic")
            assert native["category"] == ("general" if upstream else "document")
            assert native.get("upstream") == upstream
            folder = "workpal-skills" if upstream else "document-skills"
            source = (catalog / folder / native["name"] / "SKILL.md").read_text(encoding="utf-8")
            detail = client.get(path).json()
            assert detail["document_skill"] == {**native, "source": source}
            for method, suffix, body in [
                ("PUT", "", {**item["content"], "instructions": "替换内容", "publish": True}),
                ("PATCH", "", {"visibility": "private", "archived": True}),
                ("POST", "/publish", None),
                ("DELETE", "", None),
            ]:
                response = client.request(method, path + suffix, headers=headers(client), json=body)
                assert response.status_code == 403, response.text
                assert response.json()["error"]["code"] == "RESOURCE_READ_ONLY"
            assert client.get(path).json() == detail


def test_explicit_and_bound_documents_use_native_skills_and_keep_private_skills_separate(office):
    app, admin = office
    user = admin.get("/api/v1/auth/me").json()["user"]["id"]
    library = app.state.chat.resources
    private = library.create(
        "skill",
        user,
        dict(title="检查", description="检查标题", instructions="私有要求"),
        publish=True,
    )
    for document in library.list("skill", user):
        if not document.document_skill:
            continue
        ref = {"id": document.id, "version": document.published_version}
        snapshot = library.snapshot(GENERAL_AGENT, None, user, ref)
        turn = TurnResources(snapshot, [])
        prompt = str(turn.parts(snapshot, {"content": "处理文档", "skill": ref}))
        assert f'skill name="{document.document_skill.name}"' in prompt
        assert "workpal_read_resource" not in prompt
        assert document.content.instructions not in prompt
        assert turn.tools.selected == {"skill"}
        with pytest.raises(DomainError, match="未找到"):
            turn.read(document.id)

        agent = library.create(
            "agent",
            user,
            dict(
                title="整理", description="整理资料", skills=[ref, {"id": private.id, "version": 1}]
            ),
            publish=True,
        )
        bound = library.snapshot(agent.id, None, user)
        deduped = library.snapshot(agent.id, None, user, ref)
        for snap in (bound, deduped):
            turn = TurnResources(snap, [])
            turn.parts(snap, {"content": "整理资料"})
            assert len(snap["skills"]) == 2
            assert turn.tools.selected == {"skill", "workpal_read_resource"}
            assert list(turn.items) == [private.id]
            assert "私有要求" in turn.read(private.id)["text"]


def test_previous_agent_dependency_cannot_be_selected_or_rebound(office):
    from packages.adapters.platform_store import resources, versions

    app, admin = office
    library = app.state.chat.resources
    user = admin.get("/api/v1/auth/me").json()["user"]["id"]
    agent_id = "builtin-agent-weekly-report"
    skill_id = "builtin-skill-weekly-report"
    ref = {"id": skill_id, "version": 1}
    with app.state.db.engine.begin() as conn:
        library.release_builtin(
            conn,
            user,
            "skill",
            skill_id,
            dict(
                title="工作记录转周报",
                description="整理记录",
                instructions="保留原任务要求",
            ),
        )
        draft = dict(title="周报助手", description="整理工作记录", skills=[ref])
        conn.execute(resources.update().where(resources.c.id == agent_id).values(draft=draft))
        conn.execute(
            versions.update().where(versions.c.resource_id == agent_id).values(content=draft)
        )
    library.seed(user)
    assert len(library.list("skill", user)) == 6
    assert admin.get("/api/v1/skills/" + skill_id).status_code == 404
    with pytest.raises(DomainError):
        library.snapshot(GENERAL_AGENT, None, user, ref)
    with pytest.raises(DomainError):
        library.create("agent", user, draft)
    assert library.snapshot(agent_id, None, user)["skills"] == []
    assert "保留原任务要求" in library.snapshot(agent_id, 1, user)["skills"][0]["markdown"]
