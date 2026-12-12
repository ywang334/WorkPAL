import asyncio
import io
import time
from unittest.mock import AsyncMock

import openpyxl
import pytest

from apps.orchestrator.config import Settings
from packages.adapters.office_pdf import direct_pdf_request
from packages.adapters.opencode import OpenCodeClient
from packages.domain.core import DomainError
from tests.pdf_fixtures import table_pdf
from tests.test_office_extra_tools import content, run
from tests.test_office_platform import headers, upload, wait_execution
from tests.test_office_platform import office as office_fixture

office = office_fixture


def test_pdf_conversion_without_model_preserves_cells_and_reports_images(office):
    app, client = office
    app.state.client.ready = False
    source = upload(client, "mixed.pdf", table_pdf(pages=15))
    converted = run(client, "pdf_to_excel", {"file_id": source["id"]})
    assert converted["result"]["pages_converted"] == 15
    assert converted["result"]["table_count"] == 15
    assert converted["result"]["image_pages"] == list(range(1, 16))
    book = openpyxl.load_workbook(io.BytesIO(content(client, converted)))
    assert book["第15页_表1"]["A2"].value == "Pump-15"
    assert book["第1页_表1"]["C2"].value == "0012"
    assert book["第1页_表1"]["C3"].value == "=1+1"
    assert book["第1页_表1"]["C3"].data_type == "s"
    assert book["转换说明"].max_row == 16
    assert "未识别" in book["转换说明"]["E2"].value


def test_pdf_modes_page_range_no_text_and_invalid_input(office):
    _, client = office
    source = upload(client, "borderless.pdf", table_pdf(pages=3, border=False))
    converted = run(client, "pdf_to_excel", {"file_id": source["id"], "pages": "3,1", "mode": "text"})
    assert converted["result"]["pages_converted"] == 2
    assert converted["result"]["table_count"] == 0
    assert "未识别到可靠表格" in converted["result"]["text"]
    aligned = run(client, "pdf_to_excel", {"file_id": source["id"], "mode": "text-aligned"})
    assert aligned["result"]["candidate_table_pages"] == [1, 2, 3]
    run(client, "pdf_to_excel", {"file_id": source["id"], "pages": "9"}, False)
    scanned = upload(client, "scan.pdf", table_pdf(text=False))
    failed = run(client, "pdf_to_excel", {"file_id": scanned["id"]}, False)
    assert "OCR" in failed["error"] and not failed["files"]
    csv = upload(client)
    run(client, "pdf_to_excel", {"file_id": csv["id"]}, False)


def test_general_plain_pdf_conversion_bypasses_model_and_scope_covers_task_timeout(office):
    app, client = office
    app.state.client.office_chat = AsyncMock(side_effect=AssertionError("model must not generate cells"))
    app.state.client.ready = False
    source = upload(client, "table.pdf", table_pdf())
    agent = next(a for a in client.get("/api/v1/agents").json()["items"] if a["id"] == "builtin-agent-general-assistant")
    response = client.post("/api/v1/conversations", headers=headers(client), json={"agent_id": agent["id"], "version": agent["published_version"]})
    assert response.status_code == 201, response.text
    conversation = response.json()["id"]
    original = app.state.office.call
    async def call(token, tool, arguments):
        scope = next(iter(app.state.office.scopes.values()))
        assert app.state.office.timeout_seconds - 10 < scope["expires"] - time.monotonic() <= app.state.office.timeout_seconds
        return await original(token, tool, arguments)
    app.state.office.call = call
    response = client.post(f"/api/v1/conversations/{conversation}/messages", headers=headers(client),
                           json={"content": "请把 PDF 转为 Excel", "attachment_ids": [source["id"]]})
    assert response.status_code == 202, response.text
    result = wait_execution(client, response.json()["id"])
    assert result["status"] == "succeeded", result
    assert len(result["files"]) == 1
    app.state.client.office_chat.assert_not_awaited()


def test_upload_configured_limit_and_metadata(office, monkeypatch):
    from packages.workpal import configuration
    app, client = office
    assert client.get("/api/v1/auth/me").json()["limits"]["file_bytes"] == configuration()["chat"]["file_bytes"]
    large = upload(client, "25MiB.txt", b"a" * (25 * 1024 * 1024))
    assert large["size"] == 25 * 1024 * 1024
    monkeypatch.setenv("OFFICE_MAX_FILE_BYTES","1024")
    app.state.office.files.max_size = 1024
    response = client.post("/api/v1/files", headers=headers(client),
                           files={"file": ("over.txt", b"a" * 1025)})
    assert response.status_code == 413
    assert app.state.office.timeout_seconds == configuration()["chat"]["task_seconds"]


@pytest.mark.parametrize("text,match", [("PDF转Excel", True), ("请将附件中的PDF转换成Excel表格", True),
                                       ("PDF转Excel后翻译并删除第三列", False), ("不要把PDF转Excel", False)])
def test_direct_conversion_only_handles_plain_request(text, match):
    assert direct_pdf_request({"content": text, "files": [{"name": "test.pdf"}]}) == match


@pytest.mark.asyncio
@pytest.mark.parametrize("finish,code", [("length", "OFFICE_OUTPUT_TRUNCATED"), ("content-filter", "OFFICE_MODEL_STOPPED"), ("stop", None)])
async def test_office_terminal_result_does_not_wait_for_task_deadline(finish, code):
    client = OpenCodeClient(Settings(provider="test", model="test"))
    client.ready = True
    session = "ses_test"
    result = {"info": {"time": {"completed": 1}, "finish": finish, "sessionID": session,
                       "parentID": client.message_id(session), "agent": "office"},
              "parts": [{"type": "text", "text": "已完成"}]}
    async def api(method, path, **kwargs):
        if path == "/agent":
            return [{"name": "office", "permission": [{"permission": "*", "pattern": "*", "action": "deny"}]}]
        if path == "/mcp":
            return {"office": {"status": "connected"}}
        return result
    client.api = api
    client.create_session = AsyncMock(return_value=session)
    client.latest = AsyncMock(side_effect=AssertionError("terminal response must not be polled"))
    try:
        task = client.office_chat({"id": "test", "content": {"tools": []}, "skills": []}, [], [], "token", lambda _: None)
        if code:
            with pytest.raises(DomainError) as exc:
                await asyncio.wait_for(task, 0.2)
            assert exc.value.code == code
        else:
            assert await asyncio.wait_for(task, 0.2) == "已完成"
    finally:
        await client.close()


def test_builtin_catalog_can_upgrade_after_data_preserving_rollback(office):
    import copy

    from sqlalchemy import select

    from packages.adapters.office_resources import PDF_INSTRUCTIONS
    from packages.adapters.platform_store import resources, versions
    from packages.contracts.common import now

    app, _ = office
    resource = 'builtin-skill-general-assistant'
    with app.state.platform.engine.begin() as c:
        row = c.execute(select(resources).where(resources.c.id == resource)).mappings().one()
        current = c.execute(select(versions.c.content).where(
            versions.c.resource_id == resource, versions.c.version == row['published_version']
        )).scalar_one()
        legacy = copy.deepcopy(current)
        legacy['tools'] = [t for t in legacy['tools'] if t != 'pdf_to_excel']
        legacy['instructions'] = legacy['instructions'].replace(PDF_INSTRUCTIONS, '')
        c.execute(versions.insert().values(resource_id=resource, version=90, content=legacy, created_at=now()))
        c.execute(versions.insert().values(resource_id=resource, version=91, content=current, created_at=now()))
        c.execute(resources.update().where(resources.c.id == resource).values(published_version=90, draft=legacy))
    app.state.office.resources.upgrade_general_tools()
    with app.state.platform.engine.connect() as c:
        assert c.execute(select(resources.c.published_version).where(resources.c.id == resource)).scalar_one() == 92
        assert c.execute(select(versions.c.content).where(versions.c.resource_id == resource, versions.c.version == 91)).scalar_one() == current


def test_direct_conversion_respects_a_turns_tool_and_skill_selection():
    message = {"content": "PDF转Excel", "files": [{"name": "表.pdf"}]}
    assert direct_pdf_request(message, ["pdf_to_excel"])
    assert not direct_pdf_request(message, ["read_document"])
    assert not direct_pdf_request({**message, "skill": {"id": "custom", "version": 1}})
