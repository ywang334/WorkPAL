"""Real private storage, tools and HTTP boundaries; model reasoning is explicitly injected."""

import io
import time
from dataclasses import replace
from pathlib import Path

import openpyxl
import pytest
from docx import Document
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.control_assistants import CONTROL_ASSISTANTS
from packages.adapters.example import ExampleObservationSource
from packages.adapters.platform_store import users
from tests.fakes import FakeClient
from tests.workspace import sample_turn

ORIGIN = "http://127.0.0.1:18000"
PASSWORD = "test-password-2026"


def headers(client, key=None):
    import uuid

    auth = client.get("/api/v1/auth/me").json()
    return {
        "Origin": ORIGIN,
        "X-CSRF-Token": auth["csrf_token"],
        "Idempotency-Key": key or str(uuid.uuid4()),
    }


def login(client, username="admin", password=PASSWORD):
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers=headers(client),
    )
    assert response.status_code == 200, response.text
    return response.json()["user"]


def register(client, username):
    from packages.adapters.administration import issue
    platform=client.app.state.platform
    with platform.engine.begin() as c:
        code, = issue(c,platform.admin_id())
    response = client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": PASSWORD, "display_name": username, "registration_code":code},
        headers=headers(client),
    )
    assert response.status_code == 201, response.text
    return login(client, username)


class OfficeTestClient(FakeClient):
    """Deterministic tool-choice driver; not a model capability claim."""

    engine = None

    async def chat_turn(self, snapshot, message, files, token, on_session):
        on_session("ses_office_test")
        assert "编写周报" in snapshot["content"]["instructions"]
        assert not snapshot["skills"]
        source = next(f["id"] for f in files if f["name"] == "工作记录.xlsx")
        report = await sample_turn(self.engine, token, "python", {
            "file_ids":[source],
            "code": """
from docx import Document
import openpyxl
sheet=openpyxl.load_workbook(inputs[0]).active
hours={}
for name, number in list(sheet.values)[1:]:
    hours[name]=hours.get(name,0)+number
doc=Document()
doc.add_heading("部门周报")
t=doc.add_table(rows=1,cols=2)
for name, number in hours.items():
    a,b=t.add_row().cells
    a.text,b.text=name,str(number)
doc.save("部门周报.docx")
"""})
        return "已根据工作记录完成汇总并生成周报。" + report["files"][0]["name"]


@pytest.fixture
def office(tmp_path):
    model = OfficeTestClient()
    app = create_app(
        Settings(state_dir=tmp_path, catalog_root=Path(__file__).resolve().parents[1] / "catalog"),
        client_factory=lambda _: model,
        source_factory=ExampleObservationSource,
    )
    with TestClient(app) as client:
        app.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        model.engine = app.state.chat
        login(client)
        yield app, client


def wait_execution(client, execution_id):
    for _ in range(600):
        response = client.get("/api/v1/executions/" + execution_id)
        assert response.status_code == 200, response.text
        value = response.json()
        if value["status"] not in ("queued", "running"):
            return value
        time.sleep(0.05)
    pytest.fail("office execution did not finish")


def upload(client, name="记录.csv", raw=b"name,hours\nA,2\nA,3\nB,4\n"):
    response = client.post("/api/v1/files", files={"file": (name, raw)}, headers=headers(client))
    assert response.status_code == 201, response.text
    return response.json()


def test_auth_registration_csrf_reset_and_isolation(office):
    app, alice = office
    bob = TestClient(app)
    assert bob.get("/api/v1/agents").status_code == 401
    bob_user = register(bob, "bob")
    assert bob.get("/api/v1/agents").status_code == 200
    assert bob.post("/api/v1/auth/logout").status_code == 403
    changed = alice.patch(
        "/api/v1/admin/users/" + bob_user["id"],
        json={"password": "new-password-12345"},
        headers=headers(alice),
    )
    assert changed.status_code == 200
    assert bob.get("/api/v1/agents").status_code == 401
    login(bob, "bob", "new-password-12345")
    assert bob.get("/api/v1/agents").status_code == 403
    assert (
        bob.post(
            "/api/v1/auth/password",
            json={"current_password": "new-password-12345", "new_password": PASSWORD},
            headers=headers(bob),
        ).status_code
        == 200
    )
    login(bob, "bob")
    assert bob.get("/api/v1/agents").status_code == 200
    assert (
        alice.patch(
            "/api/v1/admin/users/" + bob_user["id"], json={"disabled": True}, headers=headers(alice)
        ).status_code
        == 200
    )
    assert bob.get("/api/v1/agents").status_code == 401
    with app.state.db.engine.connect() as c:
        assert c.execute(select(users.c.password_hash)).scalars().first().startswith("scrypt$")


def submit_agent(client, *, json, headers):
    """Submit a real chat turn. Only model choice is scripted in this fixture."""
    from packages.contracts.common import uid
    from tests.test_office_conversion_review import conversation

    key = headers["Idempotency-Key"]
    if not hasattr(client, "_turns"):
        client._turns = {}
    if key not in client._turns:
        client._turns[key] = conversation(client)
    args = json["arguments"]
    ids = list(args.get("file_ids", []))
    ids.extend(v for k, v in args.items() if k.endswith("file_id") and v)
    observed = {}

    async def agent(snapshot, message, files, token, on_session):
        on_session(snapshot["_native"].get("session_id") or "ses_" + uid())
        observed.update(await sample_turn(client.app.state.chat, token, json["tool"], args))
        return "已查看工具返回结果。"

    client.app.state.client.chat_turn = agent
    reply = client.post(f"/api/v1/conversations/{client._turns[key]}/messages", headers=headers,
        json={"content": "执行本轮操作", "attachment_ids": list(dict.fromkeys(ids))})
    reply.observed = observed
    return reply


def test_private_files_and_agent_tools(office):
    app, alice = office
    bob = TestClient(app)
    register(bob, "bob")
    file = upload(alice)
    assert bob.get(file["download_url"]).status_code == 404
    response = submit_agent(bob,
        json={"tool": "python", "arguments": {"code":"print(1)", "file_ids":[file["id"]]}},
        headers=headers(bob),
    )
    assert response.status_code == 404
    body = {"tool":"python", "arguments":{"file_ids":[file["id"]], "code":"open('copy.csv','wb').write(open(inputs[0],'rb').read())"}}
    r=submit_agent(alice,json=body, headers=headers(alice,"once"))
    done=wait_execution(alice,r.json()["id"])
    assert done["status"]=="succeeded"
    assert alice.get(done["files"][0]["download_url"]).content==alice.get(file["download_url"]).content
    assert submit_agent(alice,json=body,headers=headers(alice,"once")).json()["id"]==r.json()["id"]


def test_skill_releases_and_public_use(office):
    app, alice = office
    bob = TestClient(app)
    register(bob, "bob")
    body = {
        "title": "本部门流程",
        "description": "流程说明",
        "instructions": "读取文件并整理",
    }
    skill = alice.post("/api/v1/skills", json=body, headers=headers(alice)).json()
    sid = skill["id"]
    assert bob.get("/api/v1/skills/" + sid).status_code == 404
    assert alice.post(f"/api/v1/skills/{sid}/publish", headers=headers(alice)).status_code == 200
    assert (
        alice.patch(
            f"/api/v1/skills/{sid}", json={"visibility": "public"}, headers=headers(alice)
        ).status_code
        == 200
    )
    assert bob.get(f"/api/v1/skills/{sid}").json()["editable"] is False
    assert bob.put(f"/api/v1/skills/{sid}", json=body, headers=headers(bob)).status_code == 403
    assert (
        alice.put(
            f"/api/v1/skills/{sid}",
            json={**body, "title": "未发布的新标题"},
            headers=headers(alice),
        ).status_code
        == 200
    )
    assert bob.get(f"/api/v1/skills/{sid}").json()["content"]["title"] == "本部门流程"
    agent = bob.post(
        "/api/v1/agents",
        json={
            "title": "我的助手",
            "description": "用于办公",
            "skills": [{"id": sid, "version": 1}],
        },
        headers=headers(bob),
    ).json()
    assert "tools" not in agent["content"]
    aid = agent["id"]
    assert bob.post(f"/api/v1/agents/{aid}/publish", headers=headers(bob)).status_code == 200
    assert (
        alice.patch(
            f"/api/v1/skills/{sid}", json={"visibility": "private"}, headers=headers(alice)
        ).status_code
        == 200
    )
    assert (
        bob.post("/api/v1/conversations", json={"agent_id": aid}, headers=headers(bob)).status_code
        == 409
    )


def test_public_agent_cannot_publish_private_dependencies(office):
    _, client = office
    skill = client.post(
        "/api/v1/skills",
        json={"title": "私有技能", "description": "说明", "instructions": "处理"},
        headers=headers(client),
    ).json()
    client.post("/api/v1/skills/" + skill["id"] + "/publish", headers=headers(client))
    agent = client.post(
        "/api/v1/agents",
        json={
            "title": "助手",
            "description": "说明",
            "skills": [{"id": skill["id"], "version": 1}],
        },
        headers=headers(client),
    ).json()
    client.post("/api/v1/agents/" + agent["id"] + "/publish", headers=headers(client))
    assert (
        client.patch(
            "/api/v1/agents/" + agent["id"], json={"visibility": "public"}, headers=headers(client)
        ).status_code
        == 409
    )


def test_real_xlsx_to_docx_and_followup(office):
    app, client = office
    workbook = openpyxl.Workbook()
    workbook.active.append(["人员", "工时"])
    for row in [("张三", 2), ("张三", 3), ("李四", 4)]:
        workbook.active.append(row)
    stream = io.BytesIO()
    workbook.save(stream)
    workbook.close()
    file = upload(client, "工作记录.xlsx", stream.getvalue())
    conversation = client.post(
        "/api/v1/conversations",
        json={"agent_id": "builtin-agent-weekly-report"},
        headers=headers(client),
    ).json()
    cid = conversation["id"]
    response = client.post(
        f"/api/v1/conversations/{cid}/messages",
        json={"content": "请生成周报", "attachment_ids": [file["id"]]},
        headers=headers(client),
    )
    assert response.status_code == 202, response.text
    execution = wait_execution(client, response.json()["id"])
    assert execution["status"] == "succeeded", execution
    assert all("已加载 Skill" not in e["label"] for e in execution["events"])
    docx = next(f for f in execution["files"] if f["name"].endswith(".docx"))
    document = Document(io.BytesIO(client.get(docx["download_url"]).content))
    assert "部门周报" in [p.text for p in document.paragraphs]
    row = [cell.text for cell in document.tables[0].rows[1].cells]
    assert row[0] == "张三" and float(row[1]) == 5.0
    response = client.post(
        f"/api/v1/conversations/{cid}/messages",
        json={"content": "请再生成一版"},
        headers=headers(client),
    )
    second = wait_execution(client, response.json()["id"])
    assert second["status"] == "succeeded", second
    assert client.get(docx["download_url"]).status_code == 200
    assert len(client.get(f"/api/v1/conversations/{cid}/messages").json()["items"]) == 4
    bob = TestClient(app)
    register(bob, "bob")
    assert bob.get(f"/api/v1/conversations/{cid}/messages").status_code == 404


def test_invalid_files_parameters_and_numeric_sandbox(office):
    _, client = office
    assert (
        client.post(
            "/api/v1/files", files={"file": ("payload.py", b"print('x')")}, headers=headers(client)
        ).status_code
        == 422
    )


@pytest.mark.parametrize("text", [
    "上次已生成文件，这次只讨论原理。",
    "参考 https://example.org/guide.pdf",
    "示例句子是“已成功导出 Excel”。",
])
def test_public_answer_is_preserved_without_creating_a_file_card(office, text):
    from tests.test_office_conversion_review import conversation, turn

    app, client = office

    async def reply(*args):
        return text

    app.state.client.chat_turn = reply
    cid = conversation(client)
    result = turn(client, cid, "发送示例")
    assert result["result"] == {"message":text} and not result["files"]
    response = client.get(f"/api/v1/conversations/{cid}/messages").json()["items"][-1]
    assert response["content"] == text and not response["files"]


def test_host_has_no_tool_endpoints(office):
    _, client=office
    assert client.get("/api/v1/tools").status_code==404
    assert client.post("/internal/v1/assistant/tools/bash",json={}).status_code==404


def test_upload_replay_and_conflict(office):
    _, client = office
    request_headers = headers(client, "same-upload-request")
    first = client.post(
        "/api/v1/files", files={"file": ("记录.csv", b"name,value\nA,1")}, headers=request_headers
    )
    again = client.post(
        "/api/v1/files", files={"file": ("记录.csv", b"name,value\nA,1")}, headers=request_headers
    )
    assert first.status_code == again.status_code == 201
    assert first.json()["id"] == again.json()["id"]
    conflict = client.post(
        "/api/v1/files", files={"file": ("记录.csv", b"name,value\nA,2")}, headers=request_headers
    )
    assert conflict.status_code == 409


def test_office_cancel_and_queue_survives(tmp_path, monkeypatch):
    import asyncio

    app = create_app(
        Settings(state_dir=tmp_path),
        client_factory=FakeClient,
        source_factory=ExampleObservationSource,
    )
    with TestClient(app) as client:
        app.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(client)
        from tests import workspace
        original = workspace.execute_sample
        stopped = []
        started = []

        async def delayed(*args, **kwargs):
            started.append(True)
            try:
                await asyncio.sleep(30)
            finally:
                stopped.append(True)

        monkeypatch.setattr(workspace, "execute_sample", delayed)
        response = submit_agent(client,
            json={"tool": "python", "arguments": {"code": "print(1+1)"}},
            headers=headers(client),
        )
        execution_id = response.json()["id"]
        for _ in range(50):
            if started:
                break
            time.sleep(0.02)
        response = client.post(f"/api/v1/executions/{execution_id}/cancel", headers=headers(client))
        assert response.status_code == 200 and response.json()["status"] == "cancelled"
        for _ in range(50):
            if stopped:
                break
            time.sleep(0.02)
        assert stopped
        monkeypatch.setattr(workspace, "execute_sample", original)
        response = submit_agent(client,
            json={"tool": "python", "arguments": {"code": "print(6*7)"}},
            headers=headers(client),
        )
        result = wait_execution(client, response.json()["id"])
        assert result["status"] == "succeeded" and response.observed["stdout"].strip() == "42"


def test_office_restart_and_valid_scope_file_boundary(tmp_path):
    from apps.orchestrator.chat_service import ChatService
    from packages.domain.core import DomainError

    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    with TestClient(app) as client:
        account = app.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(client)
        first, second = upload(client), upload(client, "另一份.csv")
        with app.state.db.engine.begin() as c:
            execution_id = app.state.chat.create(
                account["id"],
                "tool",
                {"tool": "calculate", "arguments": {"expression": "1"}},
                None,
                c,
            )
        app.state.chat.update(execution_id, "running")
        with pytest.raises(DomainError) as denied:
            client.portal.call(
                app.state.chat.files.require, second["id"], account["id"], {first["id"]}
            )
        assert denied.value.code == "FILE_FORBIDDEN"
        restarted = ChatService(app.state.platform, app.state.client)
        assert restarted.info(execution_id, account["id"]).status == "interrupted"
        assert not restarted.scopes


def test_general_assistant_upgrades_existing_resources_and_keeps_private_history(office):
    from packages.adapters.platform_store import resources, versions
    from packages.adapters.resource_library import ResourceService

    app, client = office
    admin = client.get("/api/v1/auth/me").json()["user"]["id"]
    general_id = "builtin-agent-general-assistant"
    old_agents = {
        item["id"]: item
        for item in client.get("/api/v1/agents").json()["items"]
        if item["id"] != general_id
    }
    ids = [general_id]
    with app.state.db.engine.begin() as c:
        c.execute(versions.delete().where(versions.c.resource_id.in_(ids)))
        c.execute(resources.delete().where(resources.c.id.in_(ids)))
    service = ResourceService(app.state.platform)
    service.seed(admin)
    first = service.get(general_id, admin)
    service.seed(admin)
    assert service.get(general_id, admin) == first
    assert first.builtin and first.visibility == "public" and not first.editable
    assert first.content.title == "通用助手" and first.published_version == 1
    for item in client.get("/api/v1/agents").json()["items"]:
        if item["id"] in old_agents:
            assert item == old_agents[item["id"]]

    requests = []

    async def plain_reply(snapshot, message, files, token, on_session):
        assert snapshot["id"] == general_id and not snapshot["skills"]
        assert not files
        requests.append(message["content"])
        on_session("ses_general_test")
        return "可以先明确目的、参与人员和时间安排。"

    app.state.client.chat_turn = plain_reply
    conversation = client.post(
        "/api/v1/conversations", json={"agent_id": general_id}, headers=headers(client)
    ).json()
    for content in ["帮我整理会议议程", "请检查 PID 状态"]:
        response = client.post(
            f"/api/v1/conversations/{conversation['id']}/messages",
            json={"content": content}, headers=headers(client),
        )
        assert response.status_code == 202
        result = wait_execution(client, response.json()["id"])
        assert result["status"] == "succeeded" and not result["files"]
    assert requests == ["帮我整理会议议程", "请检查 PID 状态"]
    assert not app.state.client.calls
    assert not client.get("/api/v1/runs").json()["items"]
    assert not client.get("/api/v1/tuning-runs").json()["items"]
    assert len(client.get(f"/api/v1/conversations/{conversation['id']}/messages").json()["items"]) == 4
    member = TestClient(app)
    register(member, "general-member")
    assert general_id in {r["id"] for r in member.get("/api/v1/agents").json()["items"]}
    assert member.get(f"/api/v1/conversations/{conversation['id']}/messages").status_code == 404


def test_control_assistants_run_without_pipeline_projects(office):
    app, admin = office
    member = TestClient(app)
    register(member, "control-member")

    agents = member.get("/api/v1/agents").json()["items"]
    control = {agent["content"]["title"]: agent for agent in agents
               if agent["category"] == "automatic-control"}
    assert set(control) == {spec.title for spec in CONTROL_ASSISTANTS.values()}
    conversations = {}
    for title, agent in control.items():
        assert agent["builtin"] and not agent["editable"] and agent["visibility"] == "public"
        conversation_response = member.post(
            "/api/v1/conversations", json={"agent_id": agent["id"]}, headers=headers(member),
        )
        assert conversation_response.status_code == 201, conversation_response.text
        conversation = conversation_response.json()
        assert conversation["examples"] and conversation["agent_version"] == agent["published_version"]
        conversations[title] = conversation["id"]

    conversation_id = conversations["接口与设备能力评估"]
    source_text = "试验台只有启动命令，未提供运行反馈。"
    attachment = upload(member, "接口说明.txt", source_text.encode())

    async def reply(snapshot, message, files, token, on_session):
        on_session("ses_control_test")
        assert snapshot["content"]["title"] == "接口与设备能力评估"
        assert "全链路时延" in snapshot["content"]["instructions"]
        assert not snapshot["skills"]
        assert message["content"] == "检查反馈缺项并导出 Markdown"
        assert [file["id"] for file in files] == [attachment["id"]]
        await sample_turn(app.state.chat, token, "python", {"file_ids":[files[0]["id"]], "code":"open('接口核查.md','wb').write(open(inputs[0],'rb').read())"})
        return "已生成接口核查草稿。"

    app.state.client.chat_turn = reply
    result = member.post(
        f"/api/v1/conversations/{conversation_id}/messages",
        json={"content": "检查反馈缺项并导出 Markdown", "attachment_ids": [attachment["id"]]},
        headers=headers(member),
    )
    assert result.status_code == 202, result.text
    execution = wait_execution(member, result.json()["id"])
    assert execution["status"] == "succeeded", execution
    artifact = execution["files"][0]
    assert member.get(artifact["download_url"]).text.strip() == source_text
    assert admin.get(artifact["download_url"]).status_code == 404
    assert admin.get(f"/api/v1/conversations/{conversation_id}/messages").status_code == 404
    assert member.get("/api/v1/pipeline/tasks").json()["items"] == []


def test_control_assistant_releases_keep_previous_instructions(office, monkeypatch):
    app, client = office
    user = client.get("/api/v1/auth/me").json()["user"]["id"]
    service = app.state.chat.resources
    agent_id = "builtin-agent-auto-control-logic-design"
    original = service.snapshot(agent_id, None, user)
    service.seed(user)
    assert service.snapshot(agent_id, None, user) == original

    spec = CONTROL_ASSISTANTS["logic-design"]
    monkeypatch.setitem(CONTROL_ASSISTANTS, "logic-design", replace(spec, output="状态转换与恢复表。"))
    service.seed(user)
    current = service.snapshot(agent_id, None, user)
    assert current["version"] == original["version"] + 1
    assert current["skills"] == original["skills"] == []
    assert "状态转换与恢复表。" in current["content"]["instructions"]
    assert service.snapshot(agent_id, original["version"], user) == original
    service.seed(user)
    assert service.snapshot(agent_id, None, user) == current


def test_chat_turn_can_use_a_private_published_skill_once(office):
    app, alice = office
    bob = TestClient(app)
    register(bob, "othermember")
    skill = alice.post("/api/v1/skills", headers=headers(alice), json={
        "title": "核对标题", "description": "检查本轮标题", "instructions": "核对标题并给出一项建议。",
        "publish": True,
    }).json()
    ref = {"id": skill["id"], "version": skill["published_version"]}
    assert ref["version"] == 1
    seen = []

    async def reply(snapshot, message, files, token, on_session):
        seen.append([(s["id"], s["version"], s["markdown"]) for s in snapshot["skills"]])
        on_session("session")
        if snapshot["skills"]:
            page = await app.state.chat.call(token,"read_resource", {"resource":ref["id"]})
            assert "核对标题" in page["text"]
        return "标题已核对。"

    app.state.client.chat_turn = reply

    def conversation(client):
        return client.post("/api/v1/conversations", headers=headers(client), json={
            "agent_id": "builtin-agent-general-assistant",
        }).json()["id"]

    own, other = conversation(alice), conversation(bob)
    def send(client, task, **options):
        return client.post(f"/api/v1/conversations/{task}/messages", headers=headers(client),
                           json={"content": "核对标题", **options})

    assert send(bob, other, skill=ref).status_code == 404
    assert send(alice, own, skill={**ref, "version": 999}).status_code == 404
    first = send(alice, own, skill=ref)
    assert first.status_code == 202, first.text
    result = wait_execution(alice, first.json()["id"])
    assert result["status"] == "succeeded" and any("核对标题" in e["label"] for e in result["events"])
    second = send(alice, own)
    assert wait_execution(alice, second.json()["id"])["status"] == "succeeded"
    assert any(i == ref["id"] and version == 1 and "一项建议" in text for i, version, text in seen[0])
    assert all(i != ref["id"] for i, _, _ in seen[1])
    history = alice.get(f"/api/v1/conversations/{own}/messages").json()["items"]
    assert [m["skill"] for m in history if m["role"] == "user"] == [{**ref, "title": "核对标题"}, None]
    assert len(alice.get("/api/v1/executions", params={"conversation_id": own}).json()) == 2
    assert bob.get("/api/v1/executions", params={"conversation_id": own}).status_code == 404
