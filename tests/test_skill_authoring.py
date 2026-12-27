"""Exercise draft delivery, explicit review and versioned native skill mounts."""

import io
import stat
import zipfile

import pytest
from fastapi.testclient import TestClient

from apps.orchestrator.main import create_app
from packages.adapters.example import ExampleObservationSource
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.resource_library import GENERAL_AGENT
from packages.adapters.skill_bundle import read_draft
from packages.domain.core import DomainError
from tests.fakes import FakeClient
from tests.skill_samples import DOC, FILES, bundle
from tests.test_office_conversion_review import conversation, downloaded, turn
from tests.test_office_platform import PASSWORD, headers, login, register, upload, wait_execution
from tests.test_office_platform import office as office_fixture
from tests.test_user_sandbox import config
from tests.test_user_sandbox import model as model_fixture

office = office_fixture
model = model_fixture


def test_review_and_publish_are_separate_and_versions_private(office):
    app, client = office
    member = TestClient(app)
    register(member, "draft-reader")
    api = "/api/v1/skills"
    draft = upload(client, "month-report.skill", bundle())
    path = "/api/v1/files/" + draft["id"] + "/skill"
    assert member.get(path).status_code == 404
    body = client.get(path).json()
    assert body["files"] == FILES and body["title"] == "月报核对"
    assert not any(r["content"].get("name") for r in client.get(api).json()["items"])
    res = client.post(api, json=body, headers=headers(client))
    assert res.status_code == 201, res.text
    ref = res.json()["id"]
    url = f"{api}/{ref}"
    assert res.json()["visibility"] == "private" and not res.json()["published_version"]
    assert member.get(url + "/download").status_code == 404
    public = dict(body, visibility="public", publish=True)
    assert client.put(url, json=public, headers=headers(client)).status_code == 200
    assert client.put(url, json={**body, "files": {"scripts/private.py": "draft"}},
                      headers=headers(client)).status_code == 200
    assert member.get(url).json()["content"]["files"] == FILES
    assert "print(21*2)" not in member.get(api).text
    with zipfile.ZipFile(io.BytesIO(member.get(url + "/download").content)) as archive:
        assert archive.read("month-report/scripts/total.py") == b"print(21*2)\n"
        assert archive.read("month-report/SKILL.md").decode().count("# 月报核对") == 1
    user = member.get("/api/v1/auth/me").json()["user"]["id"]
    snap = app.state.chat.resources.snapshot(GENERAL_AGENT, None, user, {"id": ref, "version": 1})
    assert snap["skills"][0]["bundle"]["scripts/total.py"] == FILES["scripts/total.py"]
    assert client.patch(url, json={"visibility": "private"}, headers=headers(client)).is_success
    assert member.get(url).status_code == member.get(url + "/download").status_code == 404
    with pytest.raises(DomainError):
        app.state.chat.resources.snapshot(GENERAL_AGENT, None, user, {"id": ref, "version": 1})
    for files in ({"../escape": "bad"}, {"SKILL.md": "fake"}, {"a": "", "a/b": ""}):
        assert client.post(api, json={**body, "files": files}, headers=headers(client)).status_code == 422


@pytest.mark.parametrize("bad", ["../bad", "month-report/../bad", "month-report/.env",
                                  "month-report/a/SKILL.md", "month-report/scripts/Total.py",
                                  "month-report/a\\x.py", "/tmp/test", "symlink"])
def test_reject_unsafe_archives(tmp_path, bad):
    if bad == "symlink":
        bad = zipfile.ZipInfo("month-report/link")
        bad.external_attr = (stat.S_IFLNK | 0o777) << 16
    p = tmp_path / "s.skill"
    p.write_bytes(bundle(bad))
    with pytest.raises(DomainError, match=".+"):
        read_draft(p)


def test_reserved_names_and_duplicate_mounts_are_rejected(office):
    _, client = office
    body = {"name": "month-report", "title": "汇总", "description": "按月汇总",
            "instructions": "按编号核对", "files": FILES, "publish": True}
    for name in ["../bad", "", "skill-creator", "pdf", "bad--name", "UPPERCASE"]:
        r = client.post("/api/v1/skills", json={**body, "name": name}, headers=headers(client))
        assert r.status_code == 422, r.text
    refs = []
    for _ in range(2):
        r = client.post("/api/v1/skills", json=body, headers=headers(client))
        assert r.status_code == 201, r.text
        refs.append({"id": r.json()["id"], "version": 1})
    r = client.post("/api/v1/agents", headers=headers(client),
                    json={"title": "核对", "description": "整理", "skills": refs, "publish": True})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_SKILL"


def test_conversation_resource_never_crosses_chats(office):
    app, client = office
    chat = app.state.chat

    async def review(snapshot, message, files, token, on_session):
        on_session("ses_" + snapshot["_native"]["conversation_id"])
        page = await chat.call(token, "read_resource", {"resource": "conversation"})
        if message["content"] == "整理为 Skill":
            assert "只统计去重记录" in page["text"]
            assert "别的会话" not in page["text"]
            assert token not in page["text"]
        return "已确认"

    app.state.client.chat_turn = review
    cid = conversation(client)
    turn(client, conversation(client), "别的会话")
    turn(client, cid, "只统计去重记录")
    turn(client, cid, "整理为 Skill")


def creator_model(messages, names):
    if not names:
        return
    last = max(i for i, m in enumerate(messages) if m["role"] == "user")
    content = str(messages[last])
    calls = sum(m["role"] == "tool" for m in messages[last:])
    if "整理为技能" in content:
        steps = [
            ("workpal_load_tools", {"names": ["skill", "bash", "workpal_read_resource"]}),
            ("skill", {"name": "skill-creator"}),
            ("workpal_read_resource", {"resource": "conversation"}),
            ("bash", {"description": "打包草稿", "command": f"""set -e
mkdir -p /tmp/month-report/scripts /tmp/month-report/references /tmp/month-report/evals
cat > /tmp/month-report/SKILL.md <<'END'
{DOC}
END
echo 'token' > /tmp/month-report/.env
echo 'test inputs' > /tmp/month-report/evals/input.txt
echo 'print(' > /tmp/month-report/scripts/total.py
if python3 /skills/skill-creator/scripts/package_skill.py /tmp/month-report; then exit 1; fi
test ! -e /output/month-report.skill
echo 'print(21*2)' > /tmp/month-report/scripts/total.py
echo '分组去重' > /tmp/month-report/references/口径.md
python3 /skills/skill-creator/scripts/package_skill.py /tmp/month-report"""}),
        ]
    elif "调用月报" in content:
        steps = [
            ("skill", {"name": "month-report"}),
            ("workpal_load_tools", {"names": ["bash"]}),
            ("bash", {"description": "执行已发布脚本", "command": """set -e
cd /skills/month-report
if echo change >> scripts/total.py; then exit 1; fi
python3 scripts/total.py > /output/result.txt
cat references/口径.md >> /output/result.txt"""}),
        ]
    else:
        return
    if calls < len(steps) and steps[calls][0] in names:
        return steps[calls]


@pytest.mark.parametrize("model", [creator_model], indirect=True)
def test_create_deliver_and_run_in_native_opencode(tmp_path, model):
    port, observed = model
    cfg = config(tmp_path, port)
    app = create_app(cfg, client_factory=lambda _: FakeClient(), source_factory=ExampleObservationSource)
    with TestClient(app) as client:
        app.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(client)
        base = OpenCodeClient(cfg)
        base.ready = True
        chat = app.state.chat
        chat.client = base
        chat.isolate = chat.sessions.isolate = True
        try:
            cid = conversation(client)
            turn(client, cid, "月报核算应按订单去重")
            result = turn(client, cid, "将刚才的流程整理为技能")
            reqs = [r for _, _, r in observed if r.get("tools") and "整理为技能" in str(r["messages"])]
            assert "skill-creator" in str(reqs[0]["messages"])
            assert "月报核算应按订单去重" in str(reqs[0]["messages"])
            assert "package_skill.py" in str(reqs[2]["messages"][-1])
            assert "月报核算应按订单去重" in str(reqs[3]["messages"][-1])
            assert result["files"], str(reqs[-1]["messages"][-1])[:800]
            file = result["files"][0]
            draft = client.get(f"/api/v1/files/{file['id']}/skill").json()
            assert draft["name"] == "month-report", draft
            assert set(draft["files"]) == set(FILES)
            published = client.post("/api/v1/skills", headers=headers(client),
                                    json={**draft, "publish": True}).json()
            reply = client.post(f"/api/v1/conversations/{cid}/messages", headers=headers(client),
                                json={"content": "调用月报", "skill": {"id": published["id"], "version": 1}})
            run = wait_execution(client, reply.json()["id"])
            assert downloaded(client, run) == ["42\n分组去重\n".encode()], run
            assert any("scripts/total.py" in str(r["messages"][-1]) for _, _, r in observed
                       if r["messages"][-1]["role"] == "tool" and "调用月报" in str(r["messages"]))
        finally:
            client.portal.call(base.close)
