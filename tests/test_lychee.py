"""WorkPAL login, owner boundaries and native LycheeRAG storage."""

import json
import time
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from apps.tailnet_gateway import create_app as gateway
from lychee_rag.config import Settings as LycheeSettings
from lychee_rag.connectors import flash
from lychee_rag.connectors.base import RunContext
from packages.adapters.model_config import ModelService, ProjectModel
from packages.workpal import configuration
from tests.fakes import FakeClient
from tests.test_office_platform import PASSWORD, headers, login, register

BASE = "/api/v1/lychee"


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setitem(configuration(), "modules", {**configuration()["modules"], "lychee": True})
    monkeypatch.setitem(configuration(), "lychee", {"model_service": "glm", "embedding_url": ""})
    model = ProjectModel(
        model="glm-5.3-flash", name="GLM", base_url="https://glm.invalid/v1", context_tokens=262144,
        api_key="private-glm-test-key", extra_body={"reasoningEffort": "high"},
    )
    other = replace(model, model="other", api_key="different-key")
    settings = Settings(
        state_dir=tmp_path, default_model_service="other", model="other", provider="other",
        model_services=(ModelService("glm", "GLM", "api", model),
                        ModelService("other", "Other", "api", other)),
    )
    return create_app(settings, client_factory=FakeClient, worker_enabled=False)


def post(client, endpoint, **body):
    return client.post(BASE + endpoint, json={"request_id": str(uuid4()), **body}, headers=headers(client))


def tool(client, sid, name, **arguments):
    return post(client, f"/sessions/{sid}/tool-calls", tool=name, arguments=arguments)


def test_offline_docx_and_pdf_corpus(site, tmp_path):
    from docx import Document
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    corpus = tmp_path / "lychee-corpus"
    corpus.mkdir()
    word = Document()
    word.add_paragraph("泵组检查")
    table = word.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "入口压力"
    table.cell(0, 1).text = "1.2 MPa"
    word.save(corpus / "检查.docx")
    pdf = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for value in ("Pump 203", "Valve 401"):
        page = pdf.add_blank_page(width=200, height=200)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F"): font})
        })
        content = DecodedStreamObject()
        content.set_data(f"BT /F 12 Tf 10 100 Td ({value}) Tj ET".encode())
        page.replace_contents(content)
    pdf.write(corpus / "equipment.pdf")
    with TestClient(site):
        service = site.state.lychee_service
        project, = service.list_projects()
        source, = service.list_sources(project["id"])
        service.indexing.worker.submit(lambda: None).result(timeout=60)
        assert service.indexing.status(source["id"])["sparse"]["indexed"] == 2
        imported = [f.read_text() for f in service.settings.document_cache_dir.glob(
            "documents/*/content/document.md"
        )]
        assert any("泵组检查" in text and "入口压力 | 1.2 MPa" in text for text in imported)
        assert any("Pump 203" in text and "Valve 401" in text for text in imported)


def test_corpus_root_and_subdirectories_are_indexed_and_reused(site, tmp_path):
    for folder in ("", "llm", "other/subdir"):
        root = tmp_path / "lychee-corpus" / folder
        root.mkdir(parents=True, exist_ok=True)
        (root / "notes.md").write_text(f"# Transformer {folder}\n", encoding="utf-8")
    (tmp_path / "outside.md").write_text("private", encoding="utf-8")
    with TestClient(site):
        service = site.state.lychee_service
        project, = service.list_projects()
        source, = service.list_sources(project["id"])
        assert source["display_name"] == source["root_name"] == "lychee-corpus"
        service.indexing.worker.submit(lambda: None).result(timeout=30)
        status = service.indexing.status(source["id"])
        assert status["scan"]["files"] == 3
        assert status["sparse"]["indexed"] == 3
        assert status["dense"]["status"] == "not_configured"
    with TestClient(site):
        service = site.state.lychee_service
        same, = service.list_sources(project["id"])
        assert same["id"] == source["id"]
        assert service.indexing.status(same["id"])["sparse"]["generation"] == status["sparse"]["generation"]
        corpus = tmp_path / "lychee-corpus"
        (corpus / "new.md").write_text("root", encoding="utf-8")
        (corpus / "新增资料").mkdir()
        (corpus / "新增资料/intro.md").write_text("nested", encoding="utf-8")
        # The watcher waits for two stable observations before submitting an update.
        service.indexing._poll_sources()
        service.indexing._poll_sources()
        service.indexing.worker.submit(lambda: None).result(timeout=30)
        assert service.indexing.status(same["id"])["sparse"]["indexed"] == 5


def test_upgrade_from_llm_keeps_file_ids_and_selected_scope(site, tmp_path):
    corpus = tmp_path / "lychee-corpus"
    with TestClient(site) as c:
        site.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(c)
        service = site.state.lychee_service
        legacy = corpus / "llm"
        (legacy / "llm").mkdir(parents=True)
        (legacy / "notes.md").write_text("topic", encoding="utf-8")
        (legacy / "llm/notes.md").write_text("nested topic", encoding="utf-8")
        project = service.create_project(name="LLM", request_id=str(uuid4()))
        source, _ = service.register_source(
            project_id=project["id"], display_name="llm", root_path=str(legacy),
            request_id=str(uuid4()),
        )
        source_id = source["id"]
        before = {r["relative_path"]: r["file_id"] for r in service.source_tree(source_id)}
        sid = post(c, f"/projects/{project['id']}/sessions").json()["data"]["id"]
        selected = post(c, f"/sessions/{sid}/workspace/scopes", source_id=source_id,
                        expected_revision=0, path="llm", replace=True)
        assert selected.is_success, selected.text
    (corpus / "hi.md").write_text("here", encoding="utf-8")
    with TestClient(site) as c:
        login(c)
        service = site.state.lychee_service
        service.indexing.worker.submit(lambda: None).result(timeout=30)
        new, = service.list_sources(project["id"])
        assert new["id"] == source_id and new["root_name"] == "lychee-corpus"
        after = {r["relative_path"]: r["file_id"] for r in service.source_tree(source_id)}
        assert after["llm/notes.md"] == before["notes.md"]
        assert after["llm/llm/notes.md"] == before["llm/notes.md"]
        assert after["hi.md"] and "llm/hi.md" not in after
        assert service.indexing.status(source_id)["sparse"]["indexed"] == 3
        result = c.get(BASE + f"/sessions/{sid}/workspace/scopes")
        scope, = result.json()["data"]["scopes"]
        assert scope["directory_ref"]["relative_path"] == "llm/llm"


def test_missing_selected_model_does_not_use_another_service(site, monkeypatch):
    monkeypatch.setitem(configuration()["lychee"], "model_service", "removed")
    with TestClient(site) as c:
        site.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(c)
        assert c.get(BASE + "/models").status_code == 503
        assert c.get("/api/v1/conversations").is_success


def test_auth_csrf_native_model_and_site_boundaries(site):
    with TestClient(site) as c:
        site.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        for path in ("/ui", "/projects", "/models", "/health", "/sessions/x/events/stream"):
            assert c.get(BASE + path).status_code == 401
        login(c)
        assert c.get("/api/v1/auth/me").json()["modules"]["lychee"] is True
        assert c.get(BASE + "/health").json()["data"]["status"] == "ok"
        service = site.state.lychee_service
        model = service.models.runtime_settings(None)
        assert model.harness_model == "glm-5.3-flash"
        assert model.flash_timeout_seconds == 180
        assert model.model_headers == {"Authorization": "Bearer private-glm-test-key"}
        assert model.model_payload({}) == {"reasoning_effort": "high"}
        assert "private-glm-test-key" not in str(service.models.configuration)
        assert not c.cookies.get("lychee_human")
        project = service.create_project(name="LLM", request_id=str(uuid4()))
        path = f"/projects/{project['id']}"
        body = {"request_id": str(uuid4())}
        assert c.post(BASE + path + "/sessions", json=body).status_code == 403
        assert c.post(BASE + path + "/sessions", json=body,
                      headers={**headers(c), "Origin": "https://wrong.invalid"}).status_code == 403
        assert post(c, path + "/sessions", backend="mock").status_code == 422
        assert post(c, path + "/sources", root_path="/").status_code == 405
        assert c.get(BASE + "/auth/session").status_code == 404
        assert c.get(BASE + "/mcp").status_code == 404
        assert c.get(BASE + "/projects", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert c.post("/api/v1/auth/logout", headers=headers(c)).is_success
        assert c.get(BASE + "/projects").status_code == 401


def test_owned_sessions_and_tools_survive_restart_without_office_chats(site):
    with TestClient(site) as c:
        site.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(c)
        service = site.state.lychee_service
        project = service.create_project(name="LLM", request_id=str(uuid4()))
        path = f"/projects/{project['id']}/sessions"
        request_id = str(uuid4())
        created = post(c, path, request_id=request_id, title="A 私人研究")
        assert created.status_code == 201, created.text
        a = created.json()["data"]["id"]
        assert post(c, path, request_id=request_id, title="A 私人研究").json()["data"]["id"] == a
        assert c.get("/api/v1/conversations").json()["items"] == []
        checkpoint = tool(c, a, "session.checkpoint", expected_revision=0)
        assert checkpoint.is_success, checkpoint.text
        cp = checkpoint.json()["data"]["checkpoint_id"]
        revision = c.get(BASE + f"/sessions/{a}").json()["data"]["session"]["revision"]
        branch = post(c, f"/sessions/{a}/fork", expected_revision=revision, checkpoint_id=cp)
        assert branch.is_success, branch.text
        child = branch.json()["data"]["session_id"]
        op = branch.json()["data"]["operation_id"]
        assert c.get(BASE + f"/sessions/{child}").is_success
        assert c.get(BASE + f"/operations/{op}").is_success
        c.cookies.clear()
        register(c, "second")
        assert c.get(BASE + path).json()["data"]["sessions"] == []
        b = post(c, path, request_id=request_id, title="B 研究").json()["data"]["id"]
        assert b != a
        for suffix in (f"/sessions/{a}", f"/sessions/{child}", f"/sessions/{a}/events/stream",
                       f"/human/sessions/{a}/topics", f"/operations/{op}"):
            assert c.get(BASE + suffix).status_code == 404
        assert post(c, f"/sessions/{a}/messages", expected_revision=0, content="x").status_code == 404
        assert c.request("DELETE", BASE + f"/sessions/{a}", headers=headers(c),
                         json={"expected_revision": 0, "request_id": str(uuid4())}).status_code == 404
        listed = tool(c, b, "session.list")
        assert listed.is_success, listed.text
        assert [s["id"] for s in listed.json()["data"]["sessions"]] == [b]
        assert tool(c, b, "session.get", session_id=a).status_code == 404
        assert tool(c, b, "session.attach", session_id=a, checkpoint_id=cp,
                    reason="check", expected_revision=0).status_code == 404
        assert "私人研究" not in tool(c, b, "session.search", query="私人研究").text
        assert c.get("/api/v1/conversations").json()["items"] == []
    with TestClient(site) as c:
        login(c)
        assert {s["id"] for s in c.get(BASE + path).json()["data"]["sessions"]} == {a, child}
        assert c.get("/api/v1/conversations").json()["items"] == []


def test_gateway_forwards_sse_and_lychee_body():
    def respond(request):
        if request.method == "GET":
            assert request.url.query == b"after_seq=2"
            assert request.headers["last-event-id"] == "2"
            return httpx.Response(200, content=b": connected\n\n", headers={
                "content-type": "text/event-stream", "x-accel-buffering": "no",
            })
        assert len(request.content) > 32768
        return httpx.Response(202)

    with TestClient(gateway(transport=httpx.MockTransport(respond))) as c:
        path = BASE + "/sessions/abc"
        stream = c.get(path + "/events/stream?after_seq=2", headers={"Last-Event-ID": "2"})
        assert stream.text == ": connected\n\n"
        assert stream.headers["x-accel-buffering"] == "no"
        assert c.post(path + "/messages", json={"content": "问" * 30000}).status_code == 202


async def test_glm_flash_can_commit_a_search_hit_without_repeating_search():
    settings = LycheeSettings(harness_model="glm-5.3-flash", model_extra_body={"reasoning_effort": "high"})
    context = RunContext(
        "session", "run", "turn", 1, "native", settings.harness_model, "handoff",
        {"current_request": "Q 是什么的缩写？"}, [], "test", time.monotonic() + 90,
    )
    receipt, card = str(uuid4()), str(uuid4())
    hit = {
        "receipt_id": receipt, "text": "Q 是 Query 的缩写。", "relative_path": "qkv.md",
        "resource_ref": {"type": "file", "file_id": str(uuid4()), "source_id": str(uuid4()),
                         "version": "sha256:" + "0" * 64},
        "locator": {"kind": "lines", "start": 1, "end": 1},
    }

    def respond(request):
        payload = json.loads(request.content)
        assert payload["thinking"] == {"type": "disabled"}
        assert not {"chat_template_kwargs", "reasoning_effort"} & payload.keys()
        tools = [tool["function"]["name"] for tool in payload.get("tools", [])]
        if tools == [flash.SEARCH]:
            assert payload["tool_choice"]["function"]["name"] == flash.SEARCH
            name, args = flash.SEARCH, {"query": "Query"}
        elif tools:
            assert tools == [flash.SEARCH, flash.COMMIT]
            assert payload["tool_choice"] == "auto"
            label = json.loads(payload["messages"][-1]["content"])["paid_originals"][0]["receipt_id"]
            assert label != receipt
            name, args = flash.COMMIT, {"items": [{"read_receipt_id": label, "claim": hit["text"]}]}
        else:
            original, = json.loads(payload["messages"][-1]["content"])
            message = {"content": hit["text"] + " " + original["citation"]}
            return httpx.Response(200, json={"choices": [{"message": message}]})
        message = {"tool_calls": [{"function": {"name": name, "arguments": json.dumps(args)}}]}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    connector = flash.FlashConnector(settings, httpx.MockTransport(respond))
    handle = await connector.start(context)
    calls = []
    answer = None
    try:
        async for event in connector.stream(handle):
            if event.type == "tool_requested":
                call = event.payload
                calls.append(call["name"])
                if call["name"] == flash.SEARCH:
                    data = {"hits": [hit], "method": "sparse", "fallback_reason": None, "read_budget_exhausted": False}
                else:
                    assert call["arguments"]["items"][0]["read_receipt_id"] == receipt
                    data = {"evidence": [{"id": card, "claim": hit["text"], "submitted_receipt_id": receipt}]}
                await connector.submit_tool_result(handle, call["call_id"], {"ok": True, "data": data})
            if event.type == "message_completed":
                answer = event.payload["text"]
    finally:
        await connector.close(handle)
    assert calls == [flash.SEARCH, flash.COMMIT]
    assert answer == f"{hit['text']} [evidence:{card}]"
