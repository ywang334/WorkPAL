import io
import os
import zipfile
from collections import Counter
from pathlib import Path

from docx import Document
from openpyxl import load_workbook

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.software_project import apply_revision, validate_repair
from packages.adapters.software_project_input import parse_project_word
from packages.contracts.common import uid
from packages.contracts.software_project import (
    ProjectUnit,
    SoftwareProjectRevision,
    SoftwareProjectUnit,
)
from tests.auth_helpers import AuthenticatedClient
from tests.software_fixtures import SoftwareFakeClient
from tests.test_api import headers
from tests.test_software import PREFIX, start, wait

SAMPLE = Path(os.environ.get("WORKPAL_TEST_FIXTURES", Path(__file__).resolve().parents[1])) / "stages/stages-5/input.docx"


def test_targeted_revision_keeps_frozen_port_contract():
    unit = ProjectUnit(
        name="FB_FanProof",
        title="运行确认",
        domain="Vent",
        layer="monitoring",
        responsibility="根据反馈质量确认运行。",
        work_ids=["VENT-01"],
        evidence_ids=["E0001"],
    )
    original = SoftwareProjectUnit(
        schema_version="1.0",
        receipt="initial",
        summary="运行确认。",
        locals=[],
        body=["RunProved := FeedbackOK;"],
        handoff="使用反馈快照。",
        ports=[
            dict(
                name=name,
                direction=direction,
                type="BOOL",
                meaning="反馈",
                unit="",
                evidence_id="E0001",
            )
            for name, direction in [
                ("RunProved", "output"),
                ("FeedbackOK", "input"),
                ("QualityOK", "input"),
            ]
        ],
        responses=[
            dict(
                work_id="VENT-01",
                status="partial",
                anchor="RunProved := FeedbackOK;",
                explanation="缺质量门控。",
                stimulus="反馈有效。",
                expected="运行已确认。",
            )
        ],
    )
    patch = original.model_dump(exclude={"ports"})
    new_statement = "RunProved := FeedbackOK AND QualityOK;"
    patch.update(receipt="repair", body=[new_statement])
    patch["responses"][0]["anchor"] = new_statement
    revision = SoftwareProjectRevision.model_validate(patch)
    validate_repair(unit, revision, {"receipt": "repair", "evidence": [{"id": "E0001"}]}, original)
    updated = apply_revision(original, revision)
    assert updated.ports == original.ports
    assert updated.body != original.body


def test_d419_detailed_cases_precede_index_and_verification_ids():
    parsed = parse_project_word(SAMPLE.read_bytes(), SAMPLE.name)
    assert Counter(w["kind"] for w in parsed["work"]) == {"case": 73, "function": 24}
    assert len(parsed["index_only"]) == 96
    evidence = {e["id"]: e for e in parsed["evidence"]}
    item = next(w for w in parsed["work"] if w["id"] == "OP-06")
    assert any("附录B" in evidence[ref]["section"] for ref in item["evidence_ids"])
    assert not any(w["id"].startswith("TC-") for w in parsed["work"])


def test_project_api_accepts_different_document_layout_and_exports_bound_handoff(tmp_path):
    doc = Document()
    doc.add_heading("风机启停控制详细设计", 0)
    doc.add_heading("控制用例", 1)
    doc.add_heading("VENT-01 风机运行证明", 2)
    doc.add_paragraph("风机运行反馈及质量有效时发布运行证明，否则清除。")
    source = io.BytesIO()
    doc.save(source)
    app = create_app(Settings(state_dir=tmp_path), client_factory=SoftwareFakeClient)
    with AuthenticatedClient(app) as client:
        response = client.post(
            PREFIX + "/tasks",
            json={"schema_version": "1.0", "project": "风机"},
            headers=headers(client, uid()),
        )
        task_id = response.json()["task_id"]
        response = client.post(
            PREFIX + f"/tasks/{task_id}/sources",
            files={"files": ("ventilation.docx", source.getvalue())},
            headers=headers(client, uid()),
        )
        assert response.status_code == 200, response.text
        run = start(client, task_id, response.json(), generation_mode="project")
        assert run.status_code == 202, run.text
        finished = wait(client, run.json()["run_id"])
        assert finished["status"] == "completed", finished
        version = client.get(PREFIX + f"/tasks/{task_id}/versions").json()["items"][0]
        result = version["result"]
        assert result["trace"][0]["design_id"] == "VENT-01"
        assert result["trace"][0]["line"] > 0
        assert result["contract"]["generation_method"] == "document_project"
        download = client.get(
            next(a["download_url"] for a in version["artifacts"] if a["key"] == "source")
        )
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            assert archive.testzip() is None
            assert "src/70_Tasks/PRG_MONITORING_Offline.st" in archive.namelist()
            assert "tests/场景验证计划.csv" in archive.namelist()
            assert Document(io.BytesIO(archive.read("控制软件交付说明.docx"))).tables
            book = load_workbook(
                io.BytesIO(archive.read("软件接口与闭环状态.xlsx")), read_only=True
            )
            assert book["设计追溯与验证"]["A2"].value == "VENT-01"
            book.close()
        project = PREFIX + f"/tasks/{task_id}/versions/{version['version_id']}"
        word = client.get(f"{project}/file-preview", params={"path": "控制软件交付说明.docx"}).json()
        assert word["kind"] == "markdown" and "控制软件交付说明" in word["content"]
        excel = client.get(f"{project}/file-preview", params={"path": "软件接口与闭环状态.xlsx"}).json()
        assert excel["kind"] == "workbook"
        sheet = next(sheet for sheet in excel["sheets"] if sheet["name"] == "设计追溯与验证")
        assert sheet["rows"][1][0] == "VENT-01"
