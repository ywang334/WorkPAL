import asyncio
import copy
from unittest.mock import AsyncMock

from apps.orchestrator.requirements import RequirementsEngine, pending_audit
from packages.adapters.opencode import (
    OpenCodeClient,
    decode_requirements_transport,
    verify_requirements_permissions,
)
from packages.adapters.requirements_validate import (
    CATEGORIES,
    ROLES,
    coverage_checks,
    validate_card,
)
from packages.contracts.requirements import (
    CardAnalysisStage,
    CardModule,
    CardVersionInfo,
    ControlRequirements,
)
from tests.requirements_fixtures import generated


def sample():
    result = ControlRequirements(
        schema_version="1.0",
        generation_mode="fresh",
        baseline=None,
        module=CardModule(
            module_id="test",
            module_name="测试给水",
            plant_or_project="",
            design_baseline="",
            analysis_date="2026-11-05",
        ),
        version=CardVersionInfo(
            version_id="version",
            parent_version_id=None,
            source_version="source",
            run_id="run",
            delivery_state="draft",
        ),
        system_boundary="测试",
        control_functions=[],
        operating_modes=[],
        performance_metrics=[],
        protection_requirements=[],
        measurement_requirements=[],
        measurement_points=[],
        actuators=[],
        equipment=[],
        scenarios=[],
        interfaces=[],
        evidence_records=[
            dict(
                evidence_id="EV-1",
                record_id="SRC-1",
                source_file="reference.md",
                document_title="参考",
                revision="",
                locator_type="text_line",
                locator="第1行",
                excerpt="给水调节",
                source_type="other",
                evidence_status="reference_only",
            )
        ],
        issues=[],
        round_records=[],
        change_log=[],
        audit=pending_audit(),
    )
    for category, role in ROLES.items():
        stage = generated(
            role, {"category": category, "evidence_records": [{"evidence_id": "EV-1"}]}
        )
        setattr(result, CATEGORIES[category], stage.requirements)
        result.scenarios = stage.scenarios
        RequirementsEngine.merge_equipment(result, stage.equipment)
        RequirementsEngine.merge_issues(result, stage.issues)
    assert validate_card(result) == []
    return result


def test_duplicate_references_gaps_unknown_values_and_protection_provenance():
    original = sample()
    changed = copy.deepcopy(original)
    changed.control_functions[0].id = changed.operating_modes[0].id
    assert any("重复 ID" in e for e in validate_card(changed))
    changed = copy.deepcopy(original)
    changed.control_functions[0].measurement_ids = ["NONEXISTENT"]
    assert any("不存在的测点" in e for e in validate_card(changed))
    changed = copy.deepcopy(original)
    changed.protection_requirements[0].issue_ids = []
    assert any("缺口/冲突" in e for e in validate_card(changed))
    for value in [0.0, 5.0]:
        changed = copy.deepcopy(original)
        number = changed.protection_requirements[0].values[0]
        number.value = value
        number.evidence_status = "direct"
        number.evidence_ids = ["EV-1"]
        assert any("保护定值" in e for e in validate_card(changed))
    changed = copy.deepcopy(original)
    issue = changed.issues[-1]
    issue.status = "not_applicable"
    issue.closure_reason = "不需要"
    issue.closure_evidence_ids = ["EV-1"]
    assert any("关键问题" in e for e in validate_card(changed))


def test_auditor_cannot_hide_critical_open_issue_and_structural_coverage_repairs():
    result = sample()
    audit = result.audit.model_copy(update={"verdict": "pass"}, deep=True)
    RequirementsEngine.enforce_verdict(result, audit)
    assert audit.verdict == "fail"
    result.control_functions[0].measurement_ids = []
    assert any("闭环缺少" in message for _, message in coverage_checks(result))
    engine = object.__new__(RequirementsEngine)
    engine.add_coverage_issues(result)
    finding = next(i for i in result.issues if i.id.startswith("ISS-COVERAGE-"))
    result.control_functions[0].measurement_ids = ["MP-001"]
    engine.add_coverage_issues(result)
    assert finding.status == "resolved"
    assert result.issues[1].status == "unresolved"
    assert validate_card(result) == []


def test_declared_transport_decodes_containers_without_coercing_scalars():
    stage = generated(
        "requirements-function", {"category": "R1", "evidence_records": [{"evidence_id": "EV-1"}]}
    ).model_dump()
    import json

    for key in ["requirements", "scenarios", "equipment", "issues"]:
        stage[key] = json.dumps(stage[key], ensure_ascii=False)
    decoded = decode_requirements_transport(CardAnalysisStage, stage)
    assert CardAnalysisStage.model_validate(decoded).requirements[0].id == "R1-001"
    stage["summary"] = '["自然语言不做转换"]'
    assert decode_requirements_transport(CardAnalysisStage, stage)["summary"] == stage["summary"]


def test_all_eight_roles_deny_tools_and_unknown_recovery_never_aborts():
    from typing import get_args

    import pytest

    from packages.contracts.requirements import Role
    from packages.domain.core import DomainError

    agents = [
        {"name": name, "permission": [{"permission": "*", "pattern": "*", "action": "deny"}]}
        for name in get_args(Role)
    ]
    verify_requirements_permissions(agents)
    agents[0]["permission"].append({"permission": "read", "pattern": "/tmp/*", "action": "allow"})
    with pytest.raises(DomainError):
        verify_requirements_permissions(agents)
    client = object.__new__(OpenCodeClient)
    client.latest = AsyncMock(return_value={})
    client.idle = AsyncMock(return_value=False)
    client.abort = AsyncMock()
    with pytest.raises(DomainError):
        asyncio.run(
            client.recover(
                "session",
                CardAnalysisStage,
                "requirements-function",
                budget=0,
                abort_on_timeout=False,
            )
        )
    client.abort.assert_not_called()


def test_unknown_protection_cannot_pass_by_labeling_it_major():
    result = sample()
    for issue in result.issues:
        issue.severity = "major"
    audit = result.audit.model_copy(
        update={"verdict": "pass", "summary": "模型认为通过。"}, deep=True
    )
    RequirementsEngine.enforce_verdict(result, audit)
    assert audit.verdict == "fail" and "保护定值或关键依据尚未确认" in audit.summary


def test_flat_audit_transport_preserves_strict_finding_and_does_not_hide_new_issues():
    import pytest

    from packages.contracts.requirements import CardAuditStage

    payload = dict(
        schema_version="1.0",
        summary="已检查",
        verdict="fail",
        check_control_functions="功能需确认",
        check_operating_modes="模式需确认",
        check_performance_metrics="指标未知",
        check_protection="定值未知",
        check_measurement="配置待批",
        finding_severity="critical",
        finding_description="缺少批准定值表",
        finding_owner_role="requirements-protection",
        finding_category="source_gap",
        finding_required_material="批准定值表",
        finding_impact="无法定值",
        finding_next_action="补充资料",
        finding_requirement_ids="R4-001; R4-002",
        finding_evidence_ids="EV-1",
    )
    result = CardAuditStage.model_validate(decode_requirements_transport(CardAuditStage, payload))
    assert len(result.checks) == 5 and result.issues[0].requirement_ids == ["R4-001", "R4-002"]
    assert result.issues[0].status == "unresolved"
    with pytest.raises(ValueError):
        decode_requirements_transport(CardAuditStage, {**payload, "finding_severity": "none"})
    with pytest.raises(ValueError):
        decode_requirements_transport(CardAuditStage, {**payload, "finding_hidden": "no"})


def test_declared_unknown_associations_become_explicit_gaps_without_inventing_entities():
    result = sample()
    original_values = copy.deepcopy(result.protection_requirements[0].values)
    result.protection_requirements[0].actuator_ids = ["ACT-UNVERIFIED"]
    result.issues[-1].evidence_ids = ["EV-UNVERIFIED"]
    assert validate_card(result)
    engine = object.__new__(RequirementsEngine)
    assert engine.register_declared_reference_gaps(result)
    assert validate_card(result) == []
    assert result.protection_requirements[0].actuator_ids == []
    assert result.protection_requirements[0].values == original_values
    assert [a.id for a in result.actuators] == ["AC-001"]
    assert any("ACT-UNVERIFIED" in d.text for d in result.protection_requirements[0].details)
    assert any(
        i.id.startswith("ISS-REFERENCE-") and i.severity == "critical" for i in result.issues
    )
    direct = sample()
    direct.control_functions[0].evidence_status = "direct"
    direct.control_functions[0].actuator_ids = ["ACT-NOT-DEFINED"]
    engine.register_declared_reference_gaps(direct)
    assert validate_card(direct)


def test_editable_word_roundtrip_preserves_scenarios_tags_and_estimate_notes(tmp_path):
    from docx import Document

    from packages.adapters.requirements_baseline import import_card
    from packages.adapters.requirements_card import render_card
    from packages.adapters.requirements_extract import extract_source
    from packages.contracts.requirements import EngineeringValue

    result = sample()
    result.measurement_points[0].values = [
        EngineeringValue(
            name="监视采样周期",
            value=1,
            unit="s",
            evidence_status="estimate",
            evidence_ids=["EV-1"],
            method="暂估方法",
            assumptions="暂估假设",
            uncertainty="暂估不确定性",
            verification="项目试验确认",
        )
    ]
    path = tmp_path / "半成品.docx"
    render_card(result, path)
    doc = Document(path)
    all_text = "\n".join(c.text for t in doc.tables for r in t.rows for c in r.cells)
    assert all(
        note in all_text for note in ["暂估方法", "暂估假设", "暂估不确定性", "项目试验确认"]
    )
    for table in doc.tables:
        rows = {r.cells[0].text: r.cells[1] for r in table.rows}
        if rows.get("内部ID") is not None and rows["内部ID"].text == "SC-001":
            rows["恢复路径"].text = "人工修订：确认阀位后恢复"
        if rows.get("内部ID") is not None and rows["内部ID"].text == "MP-001":
            rows["项目位号"].text = "人工修订-PT-001"
    doc.save(path)
    records, _, status = extract_source(path, "baseline", path.name, role="baseline_card")
    assert status == "readable" and len(records) < 35
    reqs, issues, scenarios, equipment = import_card(path, [r.model_dump() for r in records])
    assert scenarios[0]["recovery"] == "人工修订：确认阀位后恢复"
    point = next(e for e in equipment if e["id"] == "MP-001")
    assert point["tag"] == "人工修订-PT-001" and point["values"] == []
    assert "暂估不确定性" in point["purpose"]
    assert reqs["operating_modes"][0]["scenario_ids"] == ["SC-001"]
    assert reqs["control_functions"][0]["measurement_ids"] == ["MP-001"]
    assert reqs["protection_requirements"][0]["values"][0]["value"] is None
    assert all(i["status"] == "unresolved" for i in issues)


def test_grouped_model_evidence_keeps_every_excerpt_and_deduplicates_imported_rows():
    from packages.contracts.requirements import RequirementDetail

    result = sample()
    result.evidence_records[0].excerpt = "人工修改的完整原文\n旧卡实际行：参数待批准"
    result.control_functions[0].details.append(
        RequirementDetail(name="旧卡实际内容：参数", text="参数待批准")
    )
    original = result.model_dump(mode="json")
    context = {"baseline_text": result.evidence_records[0].excerpt, "records": []}
    view = RequirementsEngine.audit_payload(result, context)
    assert view["evidence_records"][0]["rows"][0][-1] == result.evidence_records[0].excerpt
    assert view["imported_details_in_evidence"] is True
    assert not any(
        d["name"].startswith("旧卡实际内容：") for d in view["control_functions"][0]["details"]
    )
    assert result.model_dump(mode="json") == original


def test_compact_model_context_is_lossless_including_null_zero_and_absent_fields():
    import json

    from packages.adapters.opencode import compact_requirements_context

    original = {
        "existing_requirements": [
            {"id": "R1-A", "statement": "完整原文", "values": [None, 0, False]},
            {"id": "R1-B", "statement": "完整原文二", "values": []},
            {"id": "R1-C", "statement": "没有values字段"},
            {"id": "R1-D", "values": [
                {"value": 0, "unit": None, "approved": False, "evidence_ids": ["EV-1"]},
                {"value": 6, "unit": "%FS/s", "approved": True, "evidence_ids": ["EV-1"]},
            ], "details": [{"name": "动作", "text": "完整动作原文"},
                           {"name": "恢复", "text": "完整恢复原文"}]},
        ],
        "evidence_records": [
            {"columns": ["evidence_id", "excerpt"], "rows": [["EV-1", "资料原文"]]}
        ],
    }
    frozen = copy.deepcopy(original)
    packed = compact_requirements_context(original)

    def unpack(value):
        if isinstance(value, list):
            return [unpack(v) for v in value]
        if isinstance(value, dict):
            if set(value) == {"tables"}:
                return [row for table in value["tables"] for row in unpack(table)]
            if set(value) == {"columns", "rows"}:
                return [
                    dict(zip(value["columns"], (unpack(v) for v in row))) for row in value["rows"]
                ]
            return {k: unpack(v) for k, v in value.items()}
        return value

    assert unpack(packed["existing_requirements"]) == original["existing_requirements"]
    assert packed["evidence_records"] == original["evidence_records"]
    assert original == frozen
    repeated = {
        "issues": [
            dict(
                id=str(i),
                description="资料不足",
                required_material="正式资料",
                next_action="补充后复核",
            )
            for i in range(20)
        ]
    }
    assert len(json.dumps(compact_requirements_context(repeated))) < len(json.dumps(repeated))


def test_unnumbered_five_section_word_has_deterministic_ids_and_real_locators(tmp_path):
    from docx import Document

    from packages.adapters.requirements_baseline import import_card
    from packages.adapters.requirements_extract import extract_source
    from packages.adapters.requirements_validate import LABELS

    path = tmp_path / "无编号半成品.docx"
    doc = Document()
    doc.add_heading("人工测控需求卡", 0)
    for label in LABELS.values():
        doc.add_heading(label, 1)
        doc.add_paragraph(label + "的人工编制正文，保留实际内容。")
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "旧卡参数"
        table.cell(0, 1).text = "5.3 MPa（旧卡批准标识未经本次核验）"
    doc.save(path)
    first, _, _ = extract_source(path, "first-upload", path.name, role="baseline_card")
    second, _, _ = extract_source(path, "second-upload", path.name, role="baseline_card")
    a, issues, _, _ = import_card(path, [r.model_dump() for r in first])
    b, _, _, _ = import_card(path, [r.model_dump() for r in second])
    assert [r["id"] for items in a.values() for r in items] == [
        r["id"] for items in b.values() for r in items
    ]
    assert len(issues) == 5
    by_evidence = {"EV-" + r.record_id[4:]: r for r in first}
    for category, field in CATEGORIES.items():
        assert len(a[field]) == 1
        req = a[field][0]
        assert req["evidence_status"] == "source_gap"
        assert all(LABELS[category] in by_evidence[e].locator for e in req["evidence_ids"])
        if category in {"R3", "R4"}:
            assert req["values"][0]["value"] is None and not req["values"][0]["approved"]


def test_changed_scope_does_not_inherit_old_approved_values_or_critical_closures():
    result = sample()
    evidence = result.evidence_records[0]
    evidence.source_type, evidence.evidence_status = "approved_design", "direct"
    evidence.excerpt = "旧设计基线批准的保护阈值：0 MPa。"
    value = result.protection_requirements[0].values[0]
    value.value, value.unit, value.approved, value.evidence_status, value.evidence_ids = (
        0.0,
        "MPa",
        True,
        "direct",
        ["EV-1"],
    )
    issue = next(i for i in result.issues if i.severity == "critical")
    issue.status, issue.closure_reason, issue.closure_evidence_ids = (
        "resolved",
        "旧范围批准依据",
        ["EV-1"],
    )
    assert validate_card(result) == []
    engine = object.__new__(RequirementsEngine)
    engine.rebase_scope_values(result, ["design_baseline"])
    assert value.value is None and not value.approved and value.unit == "MPa"
    assert evidence.evidence_status == "reference_only"
    assert issue.status == "unresolved" and not issue.closure_evidence_ids
    finding = next(i for i in result.issues if i.id.startswith("ISS-SCOPE-"))
    assert finding.severity == "critical"
    assert "0 MPa" in result.protection_requirements[0].details[-1].text
    assert validate_card(result) == []


def test_formal_label_alone_cannot_support_an_invented_number_or_wrong_unit():
    result = sample()
    proof = result.evidence_records[0]
    proof.source_type, proof.evidence_status = "approved_design", "direct"
    proof.excerpt = "项目批准阈值为 5.0 MPa。"
    number = result.protection_requirements[0].values[0]
    number.value, number.unit, number.evidence_status, number.evidence_ids, number.approved = (
        9.0,
        "MPa",
        "direct",
        ["EV-1"],
        True,
    )
    assert any("批准原文" in text for text in validate_card(result))
    number.value = 5.0
    assert validate_card(result) == []
    number.unit = "kPa"
    assert any("批准原文" in text for text in validate_card(result))


def test_model_number_is_not_a_design_value():
    from packages.adapters.requirements_validate import formal_value_present

    result = sample()
    proof = result.evidence_records[0]
    proof.source_type, proof.evidence_status = "approved_design", "direct"
    proof.excerpt = "AP1000 项目批准阈值为 5.0 MPa。"
    number = result.protection_requirements[0].values[0]
    number.value, number.unit, number.evidence_ids = 1000.0, "MPa", ["EV-1"]
    assert not formal_value_present(number, {"EV-1": proof})
