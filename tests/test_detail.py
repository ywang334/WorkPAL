import hashlib
import io
import json
import re
import time
from pathlib import Path

import pytest
from docx import Document
from jsonschema import Draft202012Validator
from openpyxl import load_workbook

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.detail_compile import (
    assessments,
    integration_payload,
    merge_cases,
    validate_cases,
    validate_integration,
)
from packages.adapters.detail_input import build_input, parse_source
from packages.adapters.detail_model import (
    INSTRUCTIONS,
    base_payloads,
    detail_request,
    exact_id_pattern,
    pack,
    rows_table,
    scope,
    unpack,
)
from packages.contracts.common import uid
from packages.contracts.detail import DetailCases, DetailIntegration, DetailSafety, DetailSource
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.detail_fixtures import DetailFakeClient, detail_output
from tests.test_api import headers

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "card": "AP1000主给水系统测控需求卡_基础审核通过版.docx",
    "strategy": "控制策略方案_完整版.docx",
    "io": "I-O信号分配表_完整版.xlsx",
    "diagram": "硬件配置图_完整版.pdf",
}
PREFIX = "/api/v1/detail"


def prepare(client):
    response = client.post(
        PREFIX + "/tasks",
        json={"schema_version": "1.0", "project": "AP1000主给水系统"},
        headers=headers(client, uid()),
    )
    assert response.status_code == 201, response.text
    task, sources = response.json()["task_id"], []
    for kind, name in FILES.items():
        response = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": (name, (ROOT / name).read_bytes())},
            data={"kind": kind},
            headers=headers(client, uid()),
        )
        assert response.status_code == 200, response.text
        sources.append(response.json())
    return task, sources


def start(client, task, sources, **extra):
    return client.post(
        PREFIX + f"/tasks/{task}/runs",
        json={"schema_version": "1.0", "source_ids": [s["source_id"] for s in sources], **extra},
        headers=headers(client, uid()),
    )


def wait(client, run_id):
    for _ in range(1500):
        run = client.get(PREFIX + "/runs/" + run_id).json()
        if run["status"] not in {"queued", "running"}:
            return run
        time.sleep(0.02)
    raise AssertionError(run)


def actual_input():
    sources, parsed = [], {}
    for kind, name in FILES.items():
        content = (ROOT / name).read_bytes()
        parsed[kind] = parse_source(content, name, kind)
        sources.append(
            DetailSource(
                source_id=uid(),
                kind=kind,
                name=name,
                sha256=hashlib.sha256(content).hexdigest(),
                size=len(content),
                count=1,
                download_url="",
            )
        )
    return build_input(sources, parsed)


def invalid_reference_candidate(scope_id):
    raw = json.loads((ROOT / "tests/fixtures/detail/invalid-cases-refs.json").read_text())
    raw["scope_id"] = scope_id
    return DetailCases.model_validate(raw)


def unshared_integration_payload(*args, **kwargs):
    original = unpack(integration_payload(*args, **kwargs))
    table = original["cases"]
    rows = [
        {**table.get("defaults", {}), **dict(zip(table["columns"], row))} for row in table["rows"]
    ]
    original["cases"] = rows_table(rows)
    original.pop("scope_id")
    original["scope_id"] = scope(original)
    return pack(original)


def test_observed_63220_byte_integration_fits_without_losing_case_fields():
    card = actual_input()
    fixture = json.loads(
        (ROOT / "tests/fixtures/detail/integration-large-professionals.json").read_text()
    )
    safety, design = (
        DetailSafety.model_validate(fixture["safety"]),
        DetailCases.model_validate(fixture["cases"]),
    )
    cases = merge_cases(card, safety, design)
    args = ("AP1000主给水系统", card, safety, cases, assessments(card), "")
    compact = integration_payload(*args, case_design=design)
    legacy = unshared_integration_payload(*args, case_design=design)

    def size(payload):
        body = detail_request(payload, DetailIntegration, INSTRUCTIONS["detail-integration"])
        return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())

    assert size(legacy) > 63000
    assert size(compact) < 63000
    table = unpack(compact)["cases"]
    assert {"timeout", "guards", "supplements"} <= set(table["defaults"])
    reconstructed = [
        {**table["defaults"], **dict(zip(table["columns"], row))} for row in table["rows"]
    ]
    assert reconstructed == [
        case.model_dump(exclude={"requirement_ids", "scenario_ids", "refs"}) for case in cases
    ]


def test_preflight_context_failure_resumes_only_integration(tmp_path, monkeypatch):
    fixture = json.loads(
        (ROOT / "tests/fixtures/detail/integration-large-professionals.json").read_text()
    )

    class LargeProfessionals(DetailFakeClient):
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            result = await super().strategy_prompt(session, role, payload, schema, instruction)
            key = {"detail-safety": "safety", "detail-cases": "cases"}.get(role)
            if key:
                result = schema.model_validate({**fixture[key], "scope_id": payload["scope_id"]})
                self.sessions[session] = result
            return result

    fake = LargeProfessionals()
    monkeypatch.setattr(
        "apps.orchestrator.detail.integration_payload", unshared_integration_payload
    )
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, sources = prepare(client)
        response = start(client, task, sources)
        run = wait(client, response.json()["run_id"])
        assert run["status"] == "failed" and run["stage"] == "integration"
        assert run["error_code"] == "STRATEGY_CONTEXT_BUDGET" and run["recoverable"]
        assert fake.detail_roles == ["detail-safety", "detail-cases"]
        saved = client.app.state.detail.store.get(run["run_id"], kind="run")
        assert "integration" not in saved["data"]["checkpoints"]
        original_sessions = {key: cp["session"] for key, cp in saved["data"]["checkpoints"].items()}
        monkeypatch.undo()
        response = client.post(
            PREFIX + f"/runs/{run['run_id']}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202, response.text
        completed = wait(client, run["run_id"])
        assert completed["status"] == "completed", completed
        assert fake.detail_roles == ["detail-safety", "detail-cases", "detail-integration"]
        current = client.app.state.detail.store.get(run["run_id"], kind="run")
        assert all(
            current["data"]["checkpoints"][key]["session"] == value
            for key, value in original_sessions.items()
        )


def test_legacy_uncertain_integration_keeps_original_payload_and_session(tmp_path, monkeypatch):
    class UnknownIntegrationOnce(DetailFakeClient):
        raised = False

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            result = await super().strategy_prompt(session, role, payload, schema, instruction)
            if role == "detail-integration" and not self.raised:
                self.raised = True
                raise DomainError("RESULT_UNKNOWN", "测试：集成结果已返回但调用方尚未确认", 503)
            return result

    fake = UnknownIntegrationOnce()
    monkeypatch.setattr(
        "apps.orchestrator.detail.integration_payload", unshared_integration_payload
    )
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, sources = prepare(client)
        response = start(client, task, sources)
        run = wait(client, response.json()["run_id"])
        assert run["status"] == "interrupted" and run["stage"] == "integration", run
        cp = client.app.state.detail.store.get(run["run_id"], kind="run")["data"]["checkpoints"][
            "integration"
        ]
        assert "defaults" not in unpack(cp["payload"])["cases"]
        monkeypatch.undo()
        response = client.post(
            PREFIX + f"/runs/{run['run_id']}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202, response.text
        completed = wait(client, run["run_id"])
        assert completed["status"] == "completed", completed
        saved = client.app.state.detail.store.get(run["run_id"], kind="run")["data"]["checkpoints"][
            "integration"
        ]
        assert saved["session"] == cp["session"] and saved["payload"] == cp["payload"]
        assert fake.detail_roles == ["detail-safety", "detail-cases", "detail-integration"]


def test_actual_failed_output_reports_all_wrong_ids_without_accepting_any_patch():
    card = actual_input()
    payload = base_payloads("AP1000", card, "")[1]
    candidate = invalid_reference_candidate(payload["scope_id"])
    with pytest.raises(DomainError) as failure:
        validate_cases(card, payload, candidate)
    for key in ["R1-CF-18", "R1-CF-19", "R1-CF-24", "R7-PT-06", "R7-PT-11", "R7-PT-14", "R7-PT-17"]:
        assert key in failure.value.message
    assert "patches[2].refs" in failure.value.message
    assert "applicability[6].protection_id" in failure.value.message
    assert "空引用" in failure.value.message
    assert candidate.patches[2].refs[0] == "R1-CF-24"


def test_case_output_schema_has_closed_references_and_keeps_actual_context_budget():
    card = actual_input()
    payload = base_payloads("AP1000", card, "")[1]
    body = detail_request(payload, DetailCases, INSTRUCTIONS["detail-cases"])
    schema = json.loads(body["parts"][0]["text"])["output_schema"]
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    validator.validate(detail_output(DetailCases, payload).model_dump())
    errors = list(
        validator.iter_errors(invalid_reference_candidate(payload["scope_id"]).model_dump())
    )
    assert len(errors) == 9
    assert {e.instance for e in errors if isinstance(e.instance, str)} >= {
        "R1-CF-18",
        "R1-CF-19",
        "R1-CF-24",
        "R7-PT-06",
        "R7-PT-11",
        "R7-PT-14",
        "R7-PT-17",
    }
    assert len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) < 63000
    candidate = detail_output(DetailCases, payload).model_dump()
    candidate["applicability"][0]["refs"] = ["UCTR:PT-04"]
    assert not validator.is_valid(candidate)


def test_compact_reference_whitelist_preserves_holes_and_rejects_suffixes():
    known = [
        "R1-CF-01",
        "R1-CF-03",
        "R1-CF-17",
        "UC:R4-PT-04",
        "HW:下一阶段约定!行2",
        "SOURCE:card",
    ]
    pattern = exact_id_pattern(known)
    assert all(re.search(pattern, value) for value in known)
    assert all(
        not re.search(pattern, value)
        for value in [
            "R1-CF-02",
            "R1-CF-18",
            "R1-CF-24",
            "R7-PT-04",
            "UCTR:PT-04",
            "SOURCE:card\n",
            "SOURCE:card-extra",
            "prefixR1-CF-01",
        ]
    )


def test_one_repair_gets_every_wrong_id_and_does_not_repeat_successful_safety(tmp_path):
    class BadReferencesOnce(DetailFakeClient):
        instructions = []
        repair_payloads = []

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            result = await super().strategy_prompt(session, role, payload, schema, instruction)
            if role == "detail-cases":
                self.instructions.append(instruction)
                self.repair_payloads.append(payload)
                if len(self.instructions) == 1:
                    result = invalid_reference_candidate(payload["scope_id"])
                    self.sessions[session] = result
            return result

    fake = BadReferencesOnce()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, sources = prepare(client)
        response = start(client, task, sources)
        assert response.status_code == 202, response.text
        run = wait(client, response.json()["run_id"])
        assert run["status"] == "completed", run
        assert fake.detail_roles.count("detail-safety") == 1
        assert fake.detail_roles.count("detail-cases") == 2
        assert fake.detail_roles.count("detail-integration") == 1
        for key in [
            "R1-CF-18",
            "R1-CF-19",
            "R1-CF-24",
            "R7-PT-06",
            "R7-PT-11",
            "R7-PT-14",
            "R7-PT-17",
        ]:
            assert key in fake.repair_payloads[1]["validation_error"]
        record = client.app.state.detail.store.get(run["run_id"], kind="run")
        cp = record["data"]["checkpoints"]["cases"]
        assert (
            cp["attempt"] == 1
            and cp["prior_attempts"][0]["returned_output"]["patches"][2]["refs"][0] == "R1-CF-24"
        )
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        assert not any(c["supplements"] for c in version["result"]["cases"])


def test_actual_four_files_parallel_export_and_reuse(tmp_path):
    fake = DetailFakeClient()
    hashes = {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in FILES.values()
    }
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, sources = prepare(client)
        response = start(client, task, sources)
        assert response.status_code == 202, response.text
        record = client.app.state.detail.store.get(response.json()["run_id"], kind="run")
        assert "input_id" in record["data"] and "input" not in record["data"]
        run = wait(client, response.json()["run_id"])
        assert run["status"] == "completed", run
        assert fake.detail_peak == 2
        assert fake.detail_roles == ["detail-safety", "detail-cases", "detail-integration"]
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        result = version["result"]
        assert result["metrics"]["原始需求"] == 116
        assert result["metrics"]["工况"] == 31
        assert result["metrics"]["逻辑接口"] == 201
        assert len(result["cases"]) == 50
        assert len(result["applicability"]) == 31 * 12
        assert len(result["trace"]) == 116 + len(result["input"]["hardware_requirements"])
        assert len({r["requirement_id"] for r in result["trace"]}) == len(result["trace"])
        assert result["delivery_state"] == "draft"
        assert not [
            t for t in result["trace"] if t["kind"] == "R1" and t["status"] == "unresponded"
        ]
        assert result["metrics"]["未决共享输出关系"] > 0
        assert all(r["verification_state"] == "planned" for r in result["trace"])
        assert any(a["expected"] == 0.09 for a in result["assessments"])
        for artifact in version["artifacts"]:
            response = client.get(artifact["download_url"])
            assert response.status_code == 200
            assert hashlib.sha256(response.content).hexdigest() == artifact["sha256"]
            if artifact["key"] == "word":
                document = Document(io.BytesIO(response.content))
                assert any(p.text == "5 需求追溯矩阵与验证计划" for p in document.paragraphs)
                assert any(p.text == "6 预期效果量化评估" for p in document.paragraphs)
            if artifact["key"] == "trace":
                book = load_workbook(io.BytesIO(response.content), read_only=True)
                assert book.active.max_row == len(result["trace"]) + 1
                book.close()
        response = start(
            client, task, sources, expected_version_id=version["version_id"], review_mode="strict"
        )
        assert response.status_code == 202, response.text
        second = wait(client, response.json()["run_id"])
        assert second["status"] == "completed", second
        assert fake.detail_roles == [
            "detail-safety",
            "detail-cases",
            "detail-integration",
            "detail-audit",
        ]
        assert sum("复用" in s["activity"] for s in second["steps"]) == 3
    assert hashes == {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in FILES.values()
    }


def test_actual_contexts_lossless_and_bounded():
    card = actual_input()
    a, b = base_payloads("AP1000主给水系统", card, "")
    safety = detail_output(DetailSafety, a)
    design = detail_output(DetailCases, b)
    cases = merge_cases(card, safety, design)
    c = integration_payload(
        "AP1000主给水系统", card, safety, cases, assessments(card), "", case_design=design
    )
    for role, payload, schema in [
        ("detail-safety", a, DetailSafety),
        ("detail-cases", b, DetailCases),
        ("detail-integration", c, DetailIntegration),
    ]:
        body = detail_request(payload, schema, INSTRUCTIONS[role])
        assert len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) < 63000, (
            role,
            len(json.dumps(body, ensure_ascii=False).encode()),
        )
        assert all(v is False for v in body["tools"].values())

    def unpack(v):
        if isinstance(v, dict) and set(v) == {"$"}:
            return b["text_bank"][v["$"]]
        if isinstance(v, list):
            return [unpack(x) for x in v]
        if isinstance(v, dict):
            return {k: unpack(x) for k, x in v.items()}
        return v

    decoded = unpack(b)
    table = decoded["case_skeletons"]
    by_id = {r[0]: dict(zip(table["columns"], r)) for r in table["rows"]}

    def resolve(v):
        if isinstance(v, str):
            return v
        if "case" in v:
            return by_id[v["case"]][v["field"]]
        return "".join(resolve(x) for x in v["join"])

    for r in decoded["requirements"]:
        original = next(x for x in card.requirements if x.id == r["id"])
        if original.text:
            assert resolve(r["text"]) == original.text


def test_missing_applicability_is_explicit_unknown_and_priority_cycle_rejected():
    card = actual_input()
    a, b = base_payloads("AP1000", card, "")
    safety, design = detail_output(DetailSafety, a), detail_output(DetailCases, b)
    removed = design.applicability.pop()
    validate_cases(card, b, design)
    from packages.adapters.detail_compile import expand_applicability

    expanded = expand_applicability(card, design.applicability)
    missing = [a for a in expanded if a.protection_id == removed.protection_id]
    assert len(missing) == len(card.scenarios)
    assert all(a.status == "unknown" and "未明确此组合" in a.reason for a in missing)
    cases = merge_cases(card, safety, detail_output(DetailCases, b))
    c = integration_payload("AP1000", card, safety, cases, [], "")
    integration = detail_output(DetailIntegration, c)
    from packages.contracts.detail import DetailArbitration

    for winner, loser in [(cases[0].id, cases[1].id), (cases[1].id, cases[0].id)]:
        integration.arbitrations.append(
            DetailArbitration(
                id=winner,
                case_ids=[winner, loser],
                relation="priority",
                winner_ids=[winner],
                rule="测试循环",
                refs=["SOURCE:strategy"],
            )
        )
    with pytest.raises(DomainError, match="循环"):
        validate_integration(card, cases, safety, c, integration)


def test_modified_strategy_causes_visible_version_conflict_and_read_content():
    card = actual_input()
    assert card.assumptions
    assert any(f.id == "SOURCE-DIFFERENCES" for f in card.findings)
    document = Document(ROOT / FILES["strategy"])
    table = next(t for t in document.tables if t.cell(0, 0).text == "Tag / 类别")
    table.cell(1, 0).text = "MFW-USER-EDIT / MS-01"
    output = io.BytesIO()
    document.save(output)
    changed = parse_source(output.getvalue(), "changed.docx", "strategy")
    assert changed["signals"][0]["tag"] == "MFW-USER-EDIT"


def test_cancel_stops_both_inflight_specialists(tmp_path):
    fake = DetailFakeClient()
    fake.delay = 3
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, sources = prepare(client)
        response = start(client, task, sources)
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        for _ in range(200):
            if len(fake.detail_roles) == 2:
                break
            time.sleep(0.02)
        response = client.post(
            PREFIX + f"/runs/{run_id}/cancel",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 200, response.text
        run = wait(client, run_id)
        assert run["status"] == "cancelled"
        assert "detail-integration" not in fake.detail_roles


@pytest.mark.parametrize("legacy_reference_protocol", [False, True])
def test_unknown_request_recovers_original_session_without_reposting(
    tmp_path, monkeypatch, legacy_reference_protocol
):
    class UnknownOnce(DetailFakeClient):
        raised = False

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if role == "detail-cases" and not self.raised:
                self.raised = True
                raise DomainError("RESULT_UNKNOWN", "测试：响应已完成但调用方尚未确认", 503)
            return value

    fake = UnknownOnce()
    if legacy_reference_protocol:
        from packages.adapters.detail_model import pack, scope, unpack

        def legacy_payloads(*args):
            a, b = base_payloads(*args)
            original = unpack(b)
            original.pop("reference_protocol")
            original.pop("scope_id")
            original["scope_id"] = scope(original)
            return a, pack(original)

        monkeypatch.setattr("apps.orchestrator.detail.base_payloads", legacy_payloads)
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, sources = prepare(client)
        response = start(client, task, sources)
        run_id = response.json()["run_id"]
        run = wait(client, run_id)
        assert run["status"] == "interrupted" and run["recoverable"]
        monkeypatch.undo()
        original = client.app.state.detail.store.get(run_id, kind="run")["data"]["checkpoints"][
            "cases"
        ]["session"]
        response = client.post(
            PREFIX + f"/runs/{run_id}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202, response.text
        run = wait(client, run_id)
        assert run["status"] == "completed", run
        assert fake.detail_roles.count("detail-cases") == 1
        assert (
            client.app.state.detail.store.get(run_id, kind="run")["data"]["checkpoints"]["cases"][
                "session"
            ]
            == original
        )


def test_empty_legacy_field_normalization_preserves_original_and_engineering_values():
    from packages.adapters.strategy_model import normalize_result

    card = actual_input()
    payload = base_payloads("AP1000", card, "")[1]
    raw = {**detail_output(DetailCases, payload).model_dump(), "applications": None}
    error = DomainError("AGENT_OUTPUT_INVALID", "extra field", 503)
    error.invalid_output = raw
    result = normalize_result(error, DetailCases)
    assert result.model_dump() == {k: v for k, v in raw.items() if k != "applications"}
    assert result._normalization_evidence["original_output"] == raw
    error.invalid_output = {**raw, "applications": [{"unexpected": "meaningful content"}]}
    with pytest.raises(DomainError):
        normalize_result(error, DetailCases)


def test_observed_integration_conditional_status_stays_open_with_original_evidence():
    from packages.adapters.strategy_model import normalize_result

    raw = json.loads(
        (ROOT / "tests/fixtures/detail/invalid-integration-status.json").read_text()
    )
    error = DomainError("AGENT_OUTPUT_INVALID", "logic_checks.5.status: literal_error", 503)
    error.invalid_output = raw
    result = normalize_result(error, DetailIntegration)
    expected = json.loads(json.dumps(raw))
    expected["logic_checks"][5]["status"] = "open"
    assert result.model_dump(mode="json", exclude_unset=True) == expected
    assert raw["logic_checks"][5]["status"] == "conditional"
    assert result._normalization_evidence == {
        "status_alias": "conditional -> open",
        "fields": ["logic_checks.5.status"],
        "original_output": raw,
    }
    for invalid in ("passed", "unknown", "arbitrary"):
        changed = json.loads(json.dumps(raw))
        changed["logic_checks"][5]["status"] = invalid
        error.invalid_output = changed
        with pytest.raises(DomainError):
            normalize_result(error, DetailIntegration)
    error.invalid_output = {**raw, "scope_id": None}
    with pytest.raises(DomainError):
        normalize_result(error, DetailIntegration)
    for invalid_checks in (None, 2, "bad", {}):
        error.invalid_output = {**raw, "logic_checks": invalid_checks}
        with pytest.raises(DomainError):
            normalize_result(error, DetailIntegration)


def test_unknown_arbitration_basis_cannot_close_conflicts_or_apply_patch():
    from packages.adapters.detail_compile import compile_integration
    from packages.contracts.detail import DetailArbitration, DetailCasePatch

    card = actual_input()
    a, b = base_payloads("AP1000", card, "")
    safety, design = detail_output(DetailSafety, a), detail_output(DetailCases, b)
    cases = merge_cases(card, safety, design)
    payload = integration_payload("AP1000", card, safety, cases, [], "")
    raw = detail_output(DetailIntegration, payload)
    raw.arbitrations.append(
        DetailArbitration(
            id="ARB:unknown",
            case_ids=[cases[0].id, cases[1].id],
            relation="priority",
            winner_ids=[cases[0].id],
            rule="尚无可追溯依据的优先建议",
            refs=["SOURCE:strategy", "DG:unknown"],
        )
    )
    raw.patches.append(
        DetailCasePatch(
            case_ids=[cases[0].id], supplement="不得采用的无依据增补", refs=["DG:unknown"]
        )
    )
    compiled = compile_integration(card, cases, safety, design, payload, raw)
    assert compiled.arbitrations[0].relation == "unresolved"
    assert compiled.arbitrations[0].winner_ids == []
    assert compiled.patches == []
    assert all(f.severity == "major" for f in compiled.findings)
    assert raw.arbitrations[0].relation == "priority" and len(raw.patches) == 1
