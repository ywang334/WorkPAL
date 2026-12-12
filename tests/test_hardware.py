import hashlib
import io
import json
import time
from pathlib import Path

import pytest
from docx import Document
from openpyxl import load_workbook
from pypdf import PdfReader

from apps.orchestrator.config import Settings
from apps.orchestrator.hardware import HardwareEngine
from apps.orchestrator.main import create_app
from packages.adapters.hardware_compile import compile_hardware, groups_for
from packages.adapters.hardware_input import parse_supplement, read_hardware_strategy, template
from packages.adapters.hardware_model import INSTRUCTIONS, hardware_request
from packages.contracts.common import uid
from packages.contracts.hardware import (
    HardwareCapability,
    HardwareCatalogItem,
    HardwareDecision,
    HardwareInterfaceDecision,
    HardwareInterfaceReview,
    HardwareStart,
    PhysicalInterface,
)
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.hardware_fixtures import HardwareFakeClient, hardware_output
from tests.test_api import headers

WORD = Path(__file__).resolve().parents[1] / "控制策略方案_完整版.docx"
PREFIX = "/api/v1/hardware"


def upload(client, task, content=None, name=None, kind="strategy"):
    response = client.post(
        PREFIX + f"/tasks/{task}/sources",
        files={"files": (name or WORD.name, content or WORD.read_bytes())},
        data={"kind": kind},
        headers=headers(client, uid()),
    )
    assert response.status_code == 200, response.text
    return response.json()


def prepare(client):
    response = client.post(
        PREFIX + "/tasks",
        json={"schema_version": "1.0", "project": "AP1000主给水系统"},
        headers=headers(client, uid()),
    )
    assert response.status_code == 201, response.text
    task = response.json()["task_id"]
    return task, upload(client, task)


def start(client, task, source, **extra):
    response = client.post(
        PREFIX + f"/tasks/{task}/runs",
        json={"schema_version": "1.0", "source_id": source["source_id"], "workflow": "hardware-v1", **extra},
        headers=headers(client, uid()),
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def wait(client, run):
    for _ in range(800):
        value = client.get(PREFIX + "/runs/" + run).json()
        if value["status"] not in {"queued", "running"}:
            return value
        time.sleep(0.02)
    raise AssertionError(value)


def test_actual_strategy_word_missing_catalog_uses_one_model_call_and_reuses(tmp_path):
    fake = HardwareFakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = prepare(client)
        assert source["count"] == 178
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        assert fake.hardware_peak == 1
        assert fake.hardware_roles == ["hardware-interface"]
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        result = version["result"]
        assert result["input"]["sha256"] == hashlib.sha256(WORD.read_bytes()).hexdigest()
        assert len(result["input"]["signals"]) == 178
        assert sum(s["direction"] == "input" for s in result["input"]["signals"]) == 150
        assert result["delivery_state"] == "draft"
        assert result["modules"] == []
        assert all(
            not r["physical_address"] and r["status"] == "pending" for r in result["allocations"]
        )
        assert not any(
            "NRV" in s["tag"] and s["direction"] == "output" for s in result["input"]["signals"]
        )
        assert sum(s["tag"] == "MFW-DRIVE-P1-RUN_CMD" for s in result["input"]["signals"]) == 1
        for artifact in version["artifacts"]:
            response = client.get(artifact["download_url"])
            assert response.status_code == 200
            assert hashlib.sha256(response.content).hexdigest() == artifact["sha256"]
            if artifact["key"] == "io":
                book = load_workbook(io.BytesIO(response.content), read_only=True)
                assert book["I-O信号分配"].max_row == 179
                assert book["上游原文追溯"].max_row == len(result["input"]["facts"]) + 1
                book.close()
            elif artifact["key"] == "configuration":
                assert len(PdfReader(io.BytesIO(response.content)).pages) >= 2
            else:
                assert "<svg" in response.text and "<script" not in response.text
        assert (
            client.get(
                PREFIX + f"/tasks/{task}/versions/{run['version_id']}/artifacts/../../runtime.env"
            ).status_code
            == 404
        )
        next_run = wait(
            client,
            start(
                client,
                task,
                source,
                expected_version_id=version["version_id"],
                review_mode="strict",
            ),
        )
        assert next_run["status"] == "completed", next_run
        assert fake.hardware_roles == ["hardware-interface", "hardware-audit"]
        assert sum("复用" in s["activity"] for s in next_run["steps"]) == 1
        assert sum("不新增模型请求" in s["activity"] for s in next_run["steps"]) == 2


def test_actual_word_context_budget_and_user_edits(tmp_path):
    card = read_hardware_strategy(WORD)
    engine = object.__new__(HardwareEngine)
    request = HardwareStart(schema_version="1.0", source_id=uid())
    _, a, b = engine.payloads("AP1000", card, [], request)
    for role, payload, schema in [
        ("hardware-interface", a, HardwareInterfaceDecision),
        ("hardware-capability", b, HardwareCapability),
    ]:
        body = hardware_request(payload, schema, INSTRUCTIONS[role])
        assert len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) < 63000
        assert all(v is False for v in body["tools"].values())
    doc = Document(WORD)
    table = next(t for t in doc.tables if t.cell(0, 0).text == "Tag / 类别")
    table.cell(1, 0).text = "MFW-USER-EDITED / MS-01"
    changed = tmp_path / "changed.docx"
    doc.save(changed)
    edited = read_hardware_strategy(changed)
    assert edited.signals[0].tag == "MFW-USER-EDITED"
    assert edited.sha256 != card.sha256


def test_catalog_present_keeps_two_parallel_checks_and_three_calls(tmp_path):
    fake = HardwareFakeClient()
    card, catalog, _, _, _ = fixture_design()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = prepare(client)
        run = wait(
            client,
            start(
                client,
                task,
                source,
                catalog=[c.model_dump() for c in catalog],
                interfaces=[s.interface.model_dump() for s in card.signals[:2]],
                spare_percent=20.0,
                cabinet_width_mm=300.0,
            ),
        )
        assert run["status"] == "completed", run
        assert fake.hardware_peak == 2
        assert fake.hardware_roles == [
            "hardware-interface",
            "hardware-capability",
            "hardware-design",
        ]
        result = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()["result"]
        assert sum(r["status"] == "allocated" for r in result["allocations"]) == 2


def test_scope_receipt_checks_frozen_input_without_copying_all_ids():
    from packages.adapters.hardware_compile import compile_review

    card = read_hardware_strategy(WORD)
    request = HardwareStart(schema_version="1.0", source_id=uid())
    context, a, _ = object.__new__(HardwareEngine).payloads("AP1000", card, [], request)
    decision = hardware_output(HardwareInterfaceDecision, a)
    review = compile_review(card, context, a["review_scope"]["id"], decision)
    assert len(review.reviewed_ids) == 406
    assert len(decision.model_dump_json()) < len(review.model_dump_json()) / 4
    with pytest.raises(DomainError, match="回执"):
        compile_review(card, context, "another-input-snapshot", decision)


def test_legacy_completed_review_and_failed_empty_catalog_resume_without_new_calls(tmp_path):
    import asyncio

    from apps.orchestrator.requirements import checksum
    from packages.contracts.common import now
    from packages.contracts.hardware import HardwareInput, HardwareStep

    fake = HardwareFakeClient()
    with TestClient(
        create_app(
            Settings(state_dir=tmp_path), client_factory=lambda _: fake, worker_enabled=False
        )
    ) as client:
        task, source = prepare(client)
        run_id = start(client, task, source)
        engine = client.app.state.hardware
        row = engine.store.get(run_id, client.user_id, "run")
        card = HardwareInput.model_validate(row["data"]["input"])
        request = HardwareStart.model_validate(row["data"]["request"])
        context, payload, _ = engine.payloads("AP1000主给水系统", card, [], request)
        payload.pop("review_scope")
        payload.pop("reference_protocol")
        payload["required_ids"] = [s.id for s in card.signals] + [f["id"] for f in context]
        completed = hardware_output(HardwareInterfaceReview, payload)
        row["data"]["checkpoints"] = {
            "interface": {
                "schema": "HardwareInterfaceReview",
                "state": "completed",
                "attempt": 0,
                "payload": payload,
                "instruction": INSTRUCTIONS["hardware-interface"],
                "fingerprint": checksum(
                    [
                        payload,
                        HardwareInterfaceReview.model_json_schema(),
                        INSTRUCTIONS["hardware-interface"],
                        engine.execution_protocol,
                    ]
                ),
                "result": completed.model_dump(mode="json"),
            },
            "capability": {
                "schema": "HardwareCapability",
                "state": "failed",
                "attempt": 1,
                "error_code": "STRATEGY_REFERENCE_INVALID",
                "returned_output": {"findings": [{"refs": ["catalog"]}]},
            },
        }
        original = json.dumps(row["data"]["checkpoints"]["capability"], sort_keys=True)
        engine.store.put(run_id, client.user_id, task, "run", row["data"], row["status"])
        engine.update(
            run_id,
            step=HardwareStep(
                key="interface",
                role="hardware-interface",
                title="工艺接口核查",
                status="completed",
                started_at=now(),
                finished_at=now(),
            ),
        )
        asyncio.run(engine.process(run_id))
        assert engine.run(run_id).status == "completed"
        assert fake.hardware_roles == []
        saved = engine.store.get(run_id)["data"]["checkpoints"]
        assert json.dumps(saved["capability"], sort_keys=True) == original
        assert saved["capability-program-v1"]["mode"] == "program"


def fixture_design():
    card = read_hardware_strategy(WORD)
    # Independent explicit electrical test inputs, not purported project facts.
    card.signals = card.signals[:10]
    for signal in card.signals:
        signal.interface = PhysicalInterface(
            tag=signal.tag,
            io_type="AI",
            signal="4-20mA",
            wiring="2-wire",
            supply="24VDC",
            safety_class="test-process",
            isolation="channel",
            intrinsic_safety="not-required",
            domain="process-A",
            field_terminal="FIELD:" + signal.id,
            accuracy="0.1%FS",
            resolution_bits=16,
            period_ms=50.0,
            basis="独立测试提资",
        )
    catalog = [
        HardwareCatalogItem(
            id="CPU",
            name="TEST-CPU",
            kind="controller",
            family="TEST",
            max_modules=8,
            max_io=64,
            compatible_ids=["AI8"],
            watts=10.0,
            width_mm=40.0,
            basis="独立测试目录",
        ),
        HardwareCatalogItem(
            id="AI8",
            name="TEST-AI8",
            kind="io",
            family="TEST",
            io_type="AI",
            channels=8,
            signal="4-20mA",
            wiring="2-wire",
            supply="24VDC",
            safety_class="test-process",
            isolation="channel",
            intrinsic_safety="not-required",
            accuracy="0.1%FS",
            resolution_bits=16,
            period_ms=20.0,
            watts=2.0,
            width_mm=20.0,
            basis="独立测试目录",
        ),
        HardwareCatalogItem(
            id="PSU",
            name="TEST-PSU",
            kind="power",
            family="TEST",
            capacity_watts=100.0,
            width_mm=30.0,
            basis="独立测试目录",
        ),
    ]
    capability = hardware_output(HardwareCapability, {"catalog": [c.model_dump() for c in catalog]})
    decision = hardware_output(
        HardwareDecision, {"groups": groups_for(card), "catalog": [c.model_dump() for c in catalog]}
    )
    request = HardwareStart(
        schema_version="1.0", source_id=uid(), spare_percent=20.0, cabinet_width_mm=300.0
    )
    return card, catalog, capability, decision, request


def test_allocator_spare_isolation_compatibility_and_determinism():
    card, catalog, capability, decision, request = fixture_design()
    modules, rows, checks = compile_hardware(card, catalog, capability, decision, request)
    assert len(modules) == 2 and sum(m.spare for m in modules) == 6
    assert len({r.physical_address for r in rows}) == 10
    assert all(r.status == "allocated" for r in rows)
    assert not [f for f in checks if f.severity == "major"]
    assert compile_hardware(card, catalog, capability, decision, request)[1] == rows
    decision.cabinets[0].domain = "protection-B"
    _, bad, checks = compile_hardware(card, catalog, capability, decision, request)
    assert all(r.status == "pending" for r in bad)
    assert any("隔离域" in f.description for f in checks)
    decision.cabinets[0].domain = "process-A"
    catalog[0].compatible_ids = []
    assert all(
        r.status == "pending"
        for r in compile_hardware(card, catalog, capability, decision, request)[1]
    )


def test_direction_conflict_and_no_inferred_wiring():
    card, catalog, capability, decision, request = fixture_design()
    card.signals[0].direction = "output"
    with pytest.raises(DomainError, match="方向冲突"):
        compile_hardware(card, catalog, capability, decision, request)
    card.signals[0].direction = "input"
    card.signals[0].interface.io_type = "software"
    decision = hardware_output(
        HardwareDecision, {"groups": groups_for(card), "catalog": [c.model_dump() for c in catalog]}
    )
    rows = compile_hardware(card, catalog, capability, decision, request)[1]
    assert rows[0].status == "nonwired" and not rows[0].physical_address


def test_templates_and_supplement_duplicates_and_formula():
    assert load_workbook(io.BytesIO(template("interfaces"))).active.cell(1, 1).value == "tag"
    row = {"tag": "PT_001", "io_type": "AI", "basis": "提资"}
    assert (
        parse_supplement(json.dumps([row]).encode(), "input.json", "interfaces")[0]["tag"]
        == "PT_001"
    )
    with pytest.raises(DomainError):
        parse_supplement(json.dumps([row, row]).encode(), "input.json", "interfaces")
    book = load_workbook(io.BytesIO(template("interfaces")))
    book.active.append(["=1+2", "AI"])
    out = io.BytesIO()
    book.save(out)
    with pytest.raises(DomainError):
        parse_supplement(out.getvalue(), "input.xlsx", "interfaces")


def test_allocator_keeps_incomplete_and_overcapacity_groups_pending():
    card, catalog, capability, decision, request = fixture_design()
    catalog[0].max_modules = 1
    modules, rows, checks = compile_hardware(card, catalog, capability, decision, request)
    assert not modules and all(r.status == "pending" for r in rows)
    assert any("超过控制器" in f.description for f in checks)
    catalog[0].max_modules = 8
    card.signals[0].interface.field_terminal = ""
    modules, rows, checks = compile_hardware(card, catalog, capability, decision, request)
    assert not modules and all(r.status == "pending" for r in rows)
    assert any("field_terminal" in f.description for f in checks)


def test_empty_hardware_selection_exports_honest_pending_diagram(tmp_path):
    from packages.adapters.hardware_document import render_hardware
    from packages.contracts.hardware import HardwareResult

    card = read_hardware_strategy(WORD)
    engine = object.__new__(HardwareEngine)
    request = HardwareStart(schema_version="1.0", source_id=uid())
    _, a, b = engine.payloads("AP1000", card, [], request)
    review = hardware_output(HardwareInterfaceReview, a)
    capability = hardware_output(HardwareCapability, b)
    decision = HardwareDecision(
        schema_version="1.0", summary="无物理分组及硬件目录，具体配置待定。", cabinets=[], groups=[]
    )
    modules, rows, checks = compile_hardware(card, [], capability, decision, request)
    result = HardwareResult(
        schema_version="1.0",
        project="AP1000",
        input=card,
        catalog=[],
        interface_review=review,
        capability=capability,
        decision=decision,
        modules=modules,
        allocations=rows,
        checks=checks,
        delivery_state="draft",
    )
    files = render_hardware(result, tmp_path)
    assert len(PdfReader(tmp_path / files["configuration"]).pages) == 2
    assert "待工艺确认" in (tmp_path / files["pending"]).read_text()
    book = load_workbook(tmp_path / files["io"], read_only=True)
    assert book["设备明细BOM"].max_row == 1
    assert book["I-O信号分配"].max_row == 179
    book.close()


def test_cancel_parallel_sessions_does_not_publish_late_result(tmp_path):
    fake = HardwareFakeClient(delay=5)
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = prepare(client)
        _, catalog, _, _, _ = fixture_design()
        run = start(client, task, source, catalog=[c.model_dump() for c in catalog])
        for _ in range(100):
            if fake.hardware_peak == 2:
                break
            time.sleep(0.02)
        assert fake.hardware_peak == 2
        response = client.post(
            PREFIX + f"/runs/{run}/cancel",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 200
        assert wait(client, run)["status"] == "cancelled"
        assert client.get(PREFIX + f"/tasks/{task}/versions").json()["items"] == []
        assert "hardware-design" not in fake.hardware_roles


def test_hardware_owner_isolation_and_tag_template(tmp_path):
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=HardwareFakeClient)
    ) as client:
        task, source = prepare(client)
        response = client.get(
            PREFIX + f"/tasks/{task}/sources/{source['source_id']}/interfaces-template"
        )
        assert response.status_code == 200
        book = load_workbook(io.BytesIO(response.content), read_only=True)
        assert book.active.max_row == 179
        assert book.active.cell(2, 1).value == "MFW-LTN-A-C1"
        book.close()
        account = client.app.state.platform.create_user(
            "hardware-other", "其他用户", "hardware-test-password"
        )
        token, _, _ = client.app.state.platform.login(account["username"], "hardware-test-password")
        client.cookies.set("office_session", token)
        assert client.get(PREFIX + f"/tasks/{task}").status_code == 404
        assert client.get(source["download_url"]).status_code == 404
        assert (
            client.get(
                PREFIX + f"/tasks/{task}/sources/{source['source_id']}/interfaces-template"
            ).status_code
            == 404
        )


def test_business_repair_budget_pauses_without_discarding_hardware_run(tmp_path):
    class Invalid(HardwareFakeClient):
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if role == "hardware-interface":
                value.scope_id = "wrong-scope"
            if role == "hardware-capability":
                from packages.contracts.hardware import HardwareCandidate

                value.candidates = [
                    HardwareCandidate(
                        catalog_id="invented", status="eligible", reason="无效测试候选"
                    )
                ]
            return value

    fake = Invalid()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = prepare(client)
        _, catalog, _, _, _ = fixture_design()
        run = wait(client, start(client, task, source, catalog=[c.model_dump() for c in catalog]))
        assert run["status"] == "interrupted" and run["recoverable"]
        assert len(fake.hardware_roles) == 3
        assert client.get(PREFIX + f"/tasks/{task}/versions").json()["items"] == []


def test_unknown_request_queries_original_without_resending(tmp_path):
    class Unknown(HardwareFakeClient):
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            result = await super().strategy_prompt(session, role, payload, schema, instruction)
            if role == "hardware-interface":
                raise DomainError("RESULT_UNKNOWN", "测试未知响应", 503)
            return result

    fake = Unknown()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = prepare(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "interrupted" and run["recoverable"]
        response = client.post(
            PREFIX + f"/runs/{run['run_id']}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202
        assert wait(client, run["run_id"])["status"] == "completed"
        assert fake.hardware_roles.count("hardware-interface") == 1


def test_input_ownership_and_artifact_tampering(tmp_path):
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=HardwareFakeClient)
    ) as client:
        task, source = prepare(client)
        other, _ = prepare(client)
        response = client.post(
            PREFIX + f"/tasks/{other}/runs",
            json={"schema_version": "1.0", "source_id": source["source_id"]},
            headers=headers(client, uid()),
        )
        assert response.status_code == 404
        run = wait(client, start(client, task, source))
        row = client.app.state.hardware.store.get(run["version_id"])
        path = client.app.state.hardware.store.file(
            task, client.user_id, row["data"]["relative"] + "/" + row["data"]["files"]["io"]
        )
        path.write_bytes(b"tampered")
        assert client.get(row["data"]["public"]["artifacts"][0]["download_url"]).status_code == 404
