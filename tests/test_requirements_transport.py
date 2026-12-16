import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from apps.orchestrator.requirements import RequirementsEngine
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.requirements_transport import (
    SLOTS,
    alias_context,
    decode_flat,
    expand_aliases,
    flat_schema,
    validate_delta,
)
from packages.contracts.requirements import CardAnalysisStage, RequirementDetail
from packages.domain.core import DomainError
from tests.test_requirements_validation import sample


def payload():
    card = sample()
    return {
        "category": "R4",
        "round": 1,
        "evidence_records": [e.model_dump() for e in card.evidence_records],
        "known_equipment": [e.model_dump() for e in [*card.measurement_points, *card.actuators]],
        "known_scenarios": [s.model_dump() for s in card.scenarios],
        "existing_requirements": [r.model_dump() for r in card.protection_requirements],
        "existing_requirement_ids": [r.id for r in card.protection_requirements],
        "existing_issue_ids": [i.id for i in card.issues],
        "issues": [i.model_dump() for i in card.issues],
    }


def empty_wire(context):
    wire = {}
    for name, prop in flat_schema(context)["properties"].items():
        wire[name] = prop.get(
            "const",
            False
            if prop.get("type") == "boolean"
            else None
            if "anyOf" in prop or prop.get("type") == "null"
            else "",
        )
    return wire


def stage_wire(context):
    result = sample()
    wire = empty_wire(context)
    # Serialize real public types into the primitive boundary for a round trip.
    for prefix, entity in (
        ("requirement", result.protection_requirements[0]),
        ("requirement_value", result.protection_requirements[0].values[0]),
    ):
        for key, value in entity.model_dump().items():
            if key == "values":
                continue
            if key == "details":
                value = "保护依据未提供"
            elif isinstance(value, list):
                value = ",".join("E1" if v == "EV-1" else v for v in value)
            elif value is None and key in {"unit", "not_applicable_reason"}:
                value = ""
            wire[prefix + "_" + key] = value
    return wire


def test_flat_round_trip_and_evidence_aliases_preserve_original_excerpts():
    context = payload()
    context["evidence_records"][0]["excerpt"] = "文档原文含 EV-1，不是关联字段"
    wire = stage_wire(context)
    Draft202012Validator(flat_schema(context)).validate(wire)
    result = CardAnalysisStage.model_validate(decode_flat(wire))
    assert result.merge_mode == "delta"
    assert result.requirements[0].values[0].value is None
    assert result.requirements[0].evidence_ids == ["E1"]
    aliased = alias_context(context)
    assert aliased["evidence_records"][0]["evidence_id"] == "E1"
    assert aliased["evidence_records"][0]["excerpt"] == context["evidence_records"][0]["excerpt"]
    result = expand_aliases(result, context)
    assert result.requirements[0].evidence_ids == ["EV-1"]
    validate_delta(result, context)


@pytest.mark.parametrize("value", ["0", "null", 0])
def test_inactive_numeric_facts_and_string_numbers_are_rejected(value):
    wire = empty_wire(payload())
    wire["requirement_value_value"] = value
    with pytest.raises(ValueError):
        decode_flat(wire)


def test_reference_choices_reject_joined_ids_and_protection_without_approval():
    context = payload()
    schema = flat_schema(context)
    allowed = schema["properties"]["requirement_issue_ids"]["enum"]
    assert "ISS-R4-01-1,ISS-R4-01-2" in allowed
    assert "ISS-R4-01-1-ISS-R4-01-2" not in allowed
    wire = stage_wire(context)
    wire["requirement_value_value"] = 9
    assert list(Draft202012Validator(schema).iter_errors(wire))
    assert all(prop.get("type") != "array" for prop in schema["properties"].values())
    assert set(SLOTS) >= {"requirement", "scenario", "equipment1", "issue1"}


def test_v3_omits_unused_slots_but_rejects_partial_entities_and_orphan_facts():
    context = {**payload(), "analysis_transport": "flat-analysis-v3"}
    schema = flat_schema(context)
    empty = {
        "schema_version": "1.0",
        "transport_version": "flat-analysis-v3",
        "summary": "无新增修改",
    }
    Draft202012Validator(schema).validate(empty)
    assert decode_flat(empty)["requirements"] == []
    with pytest.raises(ValueError):
        decode_flat({**empty, "requirement_id": "R4-REQ-01"})
    orphan = decode_flat({**empty, "equipment2_value_verification": "等待项目批准资料确认"})
    assert orphan["requirements"] == [] and orphan["equipment"] == []
    assert "等待项目批准资料确认" in orphan["issues"][0]["description"]
    assert orphan["issues"][0]["status"] == "unresolved"
    for value in (0, 5):
        with pytest.raises(ValueError, match="Inactive slot"):
            decode_flat({**empty, "equipment2_value_value": value})
    with pytest.raises(ValueError, match="Inactive slot"):
        decode_flat({**empty, "equipment2_value_approved": True})
    wire = stage_wire(context)
    # Unused entities and numerical slots need not be returned at all.
    wire = {
        key: value
        for key, value in wire.items()
        if not key.startswith(("equipment", "scenario_", "issue"))
    }
    Draft202012Validator(schema).validate(wire)
    decoded = expand_aliases(CardAnalysisStage.model_validate(decode_flat(wire)), context)
    validate_delta(decoded, context)


def test_v4_foreign_key_choices_never_offer_uncreated_or_wrong_kind_objects():
    context = {**payload(), "analysis_transport": "flat-analysis-v4"}
    context["existing_requirements"][0]["scenario_ids"] = ["not-defined"]
    props = flat_schema(context)["properties"]
    for field in (
        "requirement_scenario_ids",
        "requirement_measurement_ids",
        "requirement_actuator_ids",
        "requirement_issue_ids",
        "scenario_actuator_ids",
        "scenario_issue_ids",
        "issue1_requirement_ids",
        "issue2_requirement_ids",
    ):
        choices = props[field]["enum"]
        assert not any("-01-1" in s or "-01-2" in s or "not-defined" in s for s in choices)
    assert props["requirement_measurement_ids"]["enum"] == ["", "MP-001"]
    assert props["requirement_actuator_ids"]["enum"] == ["", "AC-001"]
    assert "SC-R4-01" not in props["requirement_scenario_ids"]["enum"]
    assert "SC-R4-01" in props["scenario_id"]["enum"]


def test_v4_absent_number_is_unknown_and_declared_gap_gets_a_real_issue():
    context = {**payload(), "analysis_transport": "flat-analysis-v4"}
    wire = stage_wire(context)
    wire["requirement_id"] = "R4-REQ-01"
    wire["requirement_issue_ids"] = ""
    wire.pop("requirement_value_value")
    wire.pop("requirement_value_unit")
    stage = expand_aliases(CardAnalysisStage.model_validate(decode_flat(wire)), context)
    validate_delta(stage, context)
    assert stage.requirements[0].values[0].value is None
    issue = next(i for i in stage.issues if i.id.startswith("ISS-DECLARED-GAP-"))
    assert issue.severity == "critical" and issue.status == "unresolved"
    assert issue.id in stage.requirements[0].issue_ids
    assert issue.requirement_ids == ["R4-REQ-01"]
    # A model re-emitting the existing diagnostic must not duplicate its ID.
    for key, value in issue.model_dump().items():
        if isinstance(value, list):
            value = ",".join(value)
        wire["issue1_" + key] = value
    assert len([i for i in decode_flat(wire)["issues"] if i["id"] == issue.id]) == 1


@pytest.mark.parametrize("version", ["flat-analysis-v4", "flat-analysis-v5"])
def test_missing_scenario_exit_reports_the_actual_wire_field(version):
    context = {**payload(), "analysis_transport": version}
    wire = empty_wire(context)
    for name, value in sample().scenarios[0].model_dump().items():
        wire["scenario_" + name] = ",".join(value) if isinstance(value, list) else value
    wire.pop("scenario_exit_conditions")
    message = {"info": {
        "role": "assistant", "sessionID": "ses_missing_exit",
        "parentID": OpenCodeClient.message_id("ses_missing_exit"),
        "agent": "requirements-function", "time": {"completed": 1},
        "finish": "stop", "structured": wire,
    }}
    client = OpenCodeClient.__new__(OpenCodeClient)
    with pytest.raises(DomainError) as raised:
        asyncio.run(client.extract_result(message, "ses_missing_exit", CardAnalysisStage, "requirements-function"))
    assert raised.value.code == "AGENT_OUTPUT_INVALID"
    assert "scenario_exit_conditions: missing" in raised.value.message
    assert raised.value.invalid_output == wire


def test_undeclared_slot_reports_its_marker_instead_of_generic_json_error():
    wire = {
        "schema_version": "1.0", "transport_version": "flat-analysis-v5",
        "summary": "登记资料缺口", "issue1_description": "退出条件未提供",
    }
    message = {"info": {
        "role": "assistant", "sessionID": "ses_orphan_issue",
        "parentID": OpenCodeClient.message_id("ses_orphan_issue"),
        "agent": "requirements-function", "time": {"completed": 1},
        "finish": "stop", "structured": wire,
    }}
    with pytest.raises(DomainError) as raised:
        OpenCodeClient.extract_latest(message, "ses_orphan_issue", CardAnalysisStage, "requirements-function")
    assert raised.value.code == "AGENT_OUTPUT_INVALID"
    assert "issue1_id" in raised.value.message
    assert "嵌套数组" not in raised.value.message


@pytest.mark.parametrize("prefix,model", list(SLOTS.items()))
def test_v5_active_slots_require_complete_fields_without_composed_runtime_tool_schema(prefix, model):
    from packages.adapters.opencode import requirements_prompt_content
    from packages.adapters.requirements_transport import required_slot_fields

    context = {**payload(), "analysis_transport": "flat-analysis-v5"}
    empty = {"schema_version": "1.0", "transport_version": "flat-analysis-v5", "summary": "无修改"}
    body = requirements_prompt_content(context, CardAnalysisStage, "测试")
    schemas = [json.loads(body["parts"][0]["text"])["output_schema"]]
    transport = body["format"]["schema"]
    assert "allOf" not in transport
    assert transport["type"] == "object"
    assert transport["properties"] == {
        name: {k: v for k, v in prop.items() if k != "maxLength"}
        for name, prop in schemas[0]["properties"].items()
    }
    assert transport["required"] == ["schema_version", "transport_version", "summary"]
    marker = prefix + ("_name" if prefix.endswith("_value") else "_id")
    required = required_slot_fields(prefix, model)
    full = {name: value for name, value in empty_wire(context).items() if name.startswith(prefix + "_") and name in required}
    props = schemas[0]["properties"][marker]
    full[marker] = next((item for item in props.get("enum", []) if item), "测试参数")
    for schema in schemas:
        validator = Draft202012Validator(schema)
        validator.validate(empty)
        validator.validate({**empty, **full})
        for name in required:
            if name == marker:
                continue
            partial = {**empty, **full}
            partial.pop(name)
            errors = list(validator.iter_errors(partial))
            assert any(e.validator == "required" and name in e.validator_value for e in errors), name
    assert "scenario_exit_conditions" in body["system"]


def test_v5_keeps_unknown_numbers_and_reference_restrictions():
    context = {**payload(), "analysis_transport": "flat-analysis-v5"}
    wire = stage_wire(context)
    wire.pop("requirement_value_value")
    wire.pop("requirement_value_unit")
    Draft202012Validator(flat_schema(context)).validate(wire)
    stage = expand_aliases(CardAnalysisStage.model_validate(decode_flat(wire)), context)
    validate_delta(stage, context)
    assert stage.requirements[0].values[0].value is None
    assert stage.requirements[0].values[0].unit is None
    props = flat_schema(context)["properties"]
    assert props["requirement_measurement_ids"]["enum"] == ["", "MP-001"]


def test_v5_complete_scenario_can_omit_empty_associations():
    wire = {
        "schema_version": "1.0", "transport_version": "flat-analysis-v5", "summary": "工况退出条件待确认",
        **{
            "scenario_" + name: value
            for name, value in sample().scenarios[0].model_dump().items()
            if not name.endswith("_ids")
        },
    }
    Draft202012Validator(flat_schema({"analysis_transport": "flat-analysis-v5"})).validate({
        **wire, "scenario_id": "SC-R1-01",
    })
    stage = CardAnalysisStage.model_validate(decode_flat(wire))
    assert stage.scenarios[0].evidence_ids == []
    assert stage.scenarios[0].actuator_ids == []
    assert stage.scenarios[0].issue_ids == []


def test_early_gate_rejects_wrong_category_missing_entities_and_invented_tags():
    context = payload()
    stage = expand_aliases(
        CardAnalysisStage.model_validate(decode_flat(stage_wire(context))), context
    )
    wrong = stage.model_copy(deep=True)
    wrong.requirements[0].id = "R1-foreign"
    with pytest.raises(ValueError, match="本类别"):
        validate_delta(wrong, context)
    wrong = stage.model_copy(deep=True)
    wrong.requirements[0].actuator_ids = ["invented"]
    with pytest.raises(ValueError, match="引用无效"):
        validate_delta(wrong, context)
    wrong = stage.model_copy(deep=True)
    equipment = sample().measurement_points[0].model_copy(deep=True)
    equipment.id, equipment.tag = "HW-R4-01-1", "PROJECT-FAKE-001"
    wrong.equipment = [equipment]
    with pytest.raises(ValueError, match="项目位号"):
        validate_delta(wrong, context)


def test_delta_update_preserves_unmodified_parameters_details_and_citations():
    card = sample()
    old = card.protection_requirements[0]
    extra = old.values[0].model_copy(update={"name": "人工新增恢复条件"}, deep=True)
    old.values.append(extra)
    old.details.append(RequirementDetail(name="人工说明", text="保留人工边界"))
    old = card.protection_requirements[0]
    stage = expand_aliases(
        CardAnalysisStage.model_validate(decode_flat(stage_wire(payload()))), payload()
    )
    before = copy.deepcopy(card.model_dump())
    RequirementsEngine.preserve_delta_fields(card, [old], stage)
    assert extra.name in {v.name for v in stage.requirements[0].values}
    assert "人工说明" in {d.name for d in stage.requirements[0].details}
    assert stage.requirements[0].evidence_ids == old.evidence_ids
    assert card.model_dump() == before


def test_admitted_stage_does_not_depend_on_cached_readiness_probe_flag():
    client = object.__new__(OpenCodeClient)
    client.settings = SimpleNamespace(provider="test", model="test")
    client._model_readiness = {}
    client.ready = False
    client.api = AsyncMock(
        side_effect=[
            [
                {
                    "name": "requirements-protection",
                    "permission": [{"permission": "*", "pattern": "*", "action": "deny"}],
                }
            ],
            {"info": {"time": {"completed": 1}}},
        ]
    )
    expected = CardAnalysisStage.model_validate(decode_flat(empty_wire(payload())))
    client.extract_result = AsyncMock(return_value=expected)
    result = asyncio.run(
        client.requirements_prompt(
            "ses_test",
            "requirements-protection",
            {**payload(), "analysis_transport": "flat-analysis-v2"},
            CardAnalysisStage,
            "测试",
        )
    )
    assert result == expected
    assert [call.args[0] for call in client.api.call_args_list] == ["GET", "POST"]
