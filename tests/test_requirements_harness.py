import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.opencode import (
    OpenCodeClient,
    apply_requirements_repair,
    decode_requirements_transport,
)
from packages.adapters.requirements_harness import focused_payload
from packages.adapters.requirements_transport import decode_flat, flat_schema
from packages.contracts.requirements import CardAnalysisStage, CardSourceStage, CardTextRepair
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.test_requirements_transport import payload, stage_wire
from tests.test_requirements_workflow import PREFIX, create, generate, wait


def wire_v6():
    context = {**payload(), "analysis_transport": "flat-analysis-v7"}
    wire = stage_wire(context)
    wire["category"] = context["category"]
    wire["decision"] = "source_gap"
    allowed = flat_schema(context)["properties"]
    return {key: value for key, value in wire.items() if key in allowed}


def test_specialist_contracts_avoid_unowned_slots_and_keep_business_text():
    counts = []
    for category in ("R1", "R2", "R3", "R4", "R5"):
        schema = flat_schema({"analysis_transport": "flat-analysis-v7", "category": category})
        counts.append(len(schema["properties"]))
        assert not any(key.startswith("issue1_") or key.startswith("equipment1_value_") for key in schema["properties"])
        assert ("scenario_id" in schema["properties"]) == (category == "R2")
        assert ("equipment1_id" in schema["properties"]) == (category == "R5")
    assert max(counts) <= 40
    wire = wire_v6()
    wire["requirement_details"] = "保留原文" * 41
    stage = CardAnalysisStage.model_validate(decode_flat(wire))
    assert stage.requirements[0].details[0].text == wire["requirement_details"]


def test_summary_alone_is_not_a_successful_extraction_and_empty_no_change_is_explicit():
    schema = flat_schema({"analysis_transport":"flat-analysis-v7", "category":"R1"})
    assert schema["properties"]["decision"]["enum"] == ["upsert", "source_gap"]
    assert "requirement_statement" in schema["required"]
    with pytest.raises(ValueError):
        decode_flat({"schema_version":"1.0","transport_version":"flat-analysis-v7","category":"R1","decision":"upsert","summary":"已新增控制需求"})
    wire = wire_v6()
    wire["decision"] = "no_change"
    with pytest.raises(ValueError, match="no_change"):
        decode_flat(wire)


def test_explicit_no_change_does_not_invent_an_object_from_runtime_enum_defaults():
    wire = wire_v6()
    for name in list(wire):
        if name.startswith("requirement_"):
            wire[name] = None if name.endswith(("_value", "_unit", "_not_applicable_reason")) else False if name.endswith("_approved") else ""
    wire["decision"] = "no_change"
    wire["requirement_evidence_status"] = "direct"
    wire["requirement_control_kind"] = "unspecified"
    stage = CardAnalysisStage.model_validate(decode_flat(wire))
    assert stage.requirements == [] and stage.issues == []
    with pytest.raises(ValueError,match="no_change"):
        decode_flat({**wire,"requirement_value_value":5})
    with pytest.raises(ValueError,match="no_change"):
        decode_flat({**wire,"requirement_value_approved":True})


def test_no_change_can_omit_empty_objects_but_new_extraction_cannot():
    from packages.adapters.requirements_transport import validate_delta

    metadata = {"schema_version":"1.0","transport_version":"flat-analysis-v7","category":"R1","decision":"no_change","summary":"原始依据未补充，已有需求和遗留维持不变。"}
    context = {"analysis_transport":"flat-analysis-v7","category":"R1","existing_requirements":[{"id":"R1-1"}]}
    schema = flat_schema(context)
    assert "requirement_id" not in schema["required"]
    stage = CardAnalysisStage.model_validate(decode_flat(metadata))
    validate_delta(stage,context)
    with pytest.raises(ValueError):
        decode_flat({**metadata,"decision":"upsert"})
    with pytest.raises(ValueError):
        validate_delta(stage,{**context,"existing_requirements":[]})
    with pytest.raises(ValueError):
        decode_flat({**metadata,"requirement_id":"R1-1"})


def test_focused_boundary_still_rejects_unapproved_protection_values():
    from packages.adapters.requirements_transport import expand_aliases, validate_delta

    wire = wire_v6()
    wire["decision"] = "upsert"
    wire["requirement_value_value"] = 5
    wire["requirement_value_evidence_status"] = "direct"
    wire["requirement_value_evidence_ids"] = "E1"
    stage = expand_aliases(CardAnalysisStage.model_validate(decode_flat(wire)), payload())
    with pytest.raises(ValueError, match="批准资料"):
        validate_delta(stage,{**payload(),"analysis_transport":"flat-analysis-v7"})


def test_source_plain_diagnostics_are_preserved_without_another_model_call():
    source = {"schema_version":"1.0","summary":"资料已登记","system_boundary":"给水系统","conflicts":"来源版本尚未确认"}
    result = CardSourceStage.model_validate(decode_requirements_transport(CardSourceStage,source))
    assert result.conflicts == [source["conflicts"]]
    assert CardSourceStage.model_validate(decode_requirements_transport(CardSourceStage,{**source,"conflicts":"无冲突"})).conflicts == []
    with pytest.raises(ValueError):
        decode_requirements_transport(CardSourceStage,{**source,"conflicts":"[{损坏JSON"})


def test_focused_issue_review_keeps_explicit_closure_and_cannot_close_unknown_parameter_gap():
    from packages.adapters.requirements_transport import expand_aliases
    from tests.test_requirements_validation import sample

    context = {**payload(),"analysis_transport":"flat-analysis-v7","round":2}
    assert "issue1_status" in flat_schema(context)["properties"]
    wire = wire_v6()
    issue = sample().issues[0].model_dump(mode="json")
    issue.update(status="resolved",closure_reason="按本次资料确认对应说明",closure_evidence_ids=["E1"])
    for key,value in issue.items():
        wire["issue1_"+key] = ",".join(value) if isinstance(value,list) else value
    result = expand_aliases(CardAnalysisStage.model_validate(decode_flat(wire)),payload())
    assert any(item.id == issue["id"] and item.status == "resolved" for item in result.issues)
    gap = next(item for item in result.issues if item.id.startswith("ISS-DECLARED-GAP-"))
    wire["issue1_id"] = gap.id
    with pytest.raises(ValueError,match="仍未知"):
        decode_flat(wire)


def test_text_patch_preserves_all_other_facts_and_validates_the_complete_result():
    wire = wire_v6()
    wire.pop("requirement_statement")
    frozen = copy.deepcopy(wire)
    patch = CardTextRepair(schema_version="1.0", field="requirement_statement", text="保护动作依据尚待项目批准资料确认。")
    result = apply_requirements_repair(patch, {"repair_field":patch.field,"previous_invalid_output":wire}, CardAnalysisStage)
    assert wire == frozen
    assert result.requirements[0].statement == patch.text
    assert result.requirements[0].values[0].value is None
    assert result.requirements[0].title == wire["requirement_title"]
    with pytest.raises(DomainError):
        apply_requirements_repair(patch, {"repair_field":"requirement_title","previous_invalid_output":wire}, CardAnalysisStage)


@pytest.mark.asyncio
async def test_unknown_patch_recovery_queries_the_original_patch_schema():
    wire = wire_v6()
    wire.pop("requirement_statement")
    client = OpenCodeClient.__new__(OpenCodeClient)
    client.recover = AsyncMock(return_value=CardTextRepair(schema_version="1.0",field="requirement_statement",text="保护需求待核验"))
    result = await client.recover_requirements_repair("ses_original_patch", {"repair_field":"requirement_statement","previous_invalid_output":wire}, CardAnalysisStage, "requirements-protection")
    assert result.requirements[0].statement == "保护需求待核验"
    assert client.recover.call_args.args[:2] == ("ses_original_patch", CardTextRepair)
    assert client.recover.call_args.kwargs["abort_on_timeout"] is False


@pytest.mark.asyncio
async def test_model_request_repairs_only_the_named_field_using_the_small_contract():
    wire = wire_v6()
    wire.pop("requirement_statement")
    session = "ses_text_repair_boundary"
    role = "requirements-protection"
    client = OpenCodeClient.__new__(OpenCodeClient)
    client.settings = SimpleNamespace(provider="test",model="test")
    client.api = AsyncMock(side_effect=[
        [{"name":role,"mode":"primary","permission":[{"permission":"*","pattern":"*","action":"deny"}]}],
        {"info":{"role":"assistant","sessionID":session,"parentID":client.message_id(session),"agent":role,"time":{"completed":1},"finish":"stop","structured":{"schema_version":"1.0","field":"requirement_statement","text":"保护动作依据待批准资料确认"}},"parts":[{"type":"reasoning","text":"private reasoning is not exposed"}]},
    ])
    result = await client.requirements_prompt(session,role,{**payload(),"analysis_transport":"flat-analysis-v7","repair_field":"requirement_statement","previous_invalid_output":wire},CardAnalysisStage,"仅修复字段")
    assert result.requirements[0].statement == "保护动作依据待批准资料确认"
    assert result.requirements[0].title == wire["requirement_title"]
    request = client.api.call_args.kwargs["json"]
    assert set(request["format"]["schema"]["properties"]) == {"schema_version","field","text"}
    assert request["format"]["schema"]["properties"]["field"]["const"] == "requirement_statement"


def test_local_status_repair_retains_the_original_enum_in_the_tool_and_context():
    from packages.adapters.opencode import requirements_prompt_content

    wire = wire_v6()
    wire["requirement_evidence_status"] = "direct"
    context = {**payload(), "analysis_transport":"flat-analysis-v7", "repair_field":"requirement_evidence_status", "previous_invalid_output":wire}
    request = requirements_prompt_content(context,CardTextRepair,"只修复状态")
    expected = flat_schema(context)["properties"]["requirement_evidence_status"]["enum"]
    assert request["format"]["schema"]["properties"]["text"]["enum"] == expected
    model_context = json.loads(request["parts"][0]["text"])
    assert model_context["output_schema"]["properties"]["text"]["enum"] == expected
    patch = CardTextRepair(schema_version="1.0",field="requirement_evidence_status",text="source_gap")
    stage = apply_requirements_repair(patch,context,CardAnalysisStage)
    assert stage.requirements[0].evidence_status == "source_gap"
    assert stage.requirements[0].statement == wire["requirement_statement"]


def test_later_reviews_select_original_citations_without_changing_assertions():
    source = {
        "category":"R1","round":2,"existing_requirements":[{"id":"R1-1","statement":"完整保留","evidence_ids":["EV-2"]}],
        "evidence_records":[{"columns":["evidence_id","excerpt"],"rows":[["EV-1","原文一"],["EV-2","原文二"]]}],
    }
    reviewed = focused_payload(source, "r2/R1", CardAnalysisStage)
    assert reviewed["evidence_records"][0]["rows"] == [["EV-2","原文二"]]
    assert reviewed["existing_requirements"] == source["existing_requirements"]
    assert len(source["evidence_records"][0]["rows"]) == 2
    assert reviewed["review_scope"]["source_records"] == 2
    assert focused_payload({**source,"round":1},"r1/R1",CardAnalysisStage)["evidence_records"] == source["evidence_records"]


def test_large_audit_partitions_complete_objects_and_evidence_and_reuses_checkpoints(tmp_path,monkeypatch):
    monkeypatch.setattr("apps.orchestrator.requirements.REQUIREMENTS_CONTEXT_BYTES",64000)
    from apps.orchestrator.requirements import checksum
    from packages.adapters.opencode import requirements_context_bytes, requirements_prompt_content
    from packages.adapters.requirements_batches import evidence_rows
    from packages.contracts.requirements import CardAuditStage
    from tests.test_requirements_validation import sample

    class RecordingAuditor(FakeClient):
        async def requirements_prompt(self, session, role, payload, schema, instruction):
            assert requirements_context_bytes(requirements_prompt_content(payload,schema,instruction)) <= 56000
            self.calls.append((role,copy.deepcopy(payload)))
            return CardAuditStage(schema_version="1.0",summary="已审核本片完整条目",verdict="fail" if len(self.calls)==1 else "pass",checks=[{"name":str(i),"text":"已保留分片审核结果"} for i in range(5)],issues=[])

    fake = RecordingAuditor()
    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=lambda _:fake,worker_enabled=False)) as client:
        engine=client.app.state.requirements
        run_id=generate(client,create(client))
        card=sample()
        for i in range(45):
            card.issues.append(card.issues[0].model_copy(update={"id":f"ISS-LARGE-{i}","description":"需完整保留的原始审核问题。"*140}))
        context=engine.store.get(run_id,kind="run")["data"]["context"]
        payload={"round":3,"result":engine.audit_payload(card,context)}
        original=copy.deepcopy(payload)
        instruction="逐片检查全文与完整业务对象"
        row=engine.store.get(run_id,kind="run")
        row["data"]["batch_plans"]={"r3/audit":{"fingerprint":checksum([payload,instruction,CardAuditStage.model_json_schema()]),"ends":[]}}
        engine.save_run(row,engine.run(run_id))
        audit=client.portal.call(engine.stage,run_id,"r3/audit","requirements-auditor",CardAuditStage,payload,instruction)
        assert audit.verdict == "fail" and len(fake.calls)>1
        assert payload == original
        pages=[p for _,p in fake.calls]
        for field,items in original["result"].items():
            if isinstance(items,list) and field!="evidence_records":
                assert [item for p in pages for item in p["result"].get(field,[])] == items
        expected={row[metadata["columns"].index("evidence_id")] for metadata,row in evidence_rows(original)}
        observed={row[metadata["columns"].index("evidence_id")] for p in pages for metadata,row in evidence_rows(p)}
        assert observed == expected
        count=len(fake.calls)
        client.portal.call(engine.stage,run_id,"r3/audit","requirements-auditor",CardAuditStage,payload,instruction)
        assert len(fake.calls)==count


def test_unresolved_audit_reference_is_retained_as_a_gap_without_regenerating_facts(tmp_path):
    from packages.adapters.requirements_validate import all_requirements, validate_card
    from tests.test_requirements_validation import sample

    fake=FakeClient()
    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=lambda _:fake,worker_enabled=False)) as client:
        engine=client.app.state.requirements
        run_id=generate(client,create(client))
        card=sample()
        issue=card.issues[0].model_copy(update={"id":"ISS-AUDIT-unknown-reference","category":"evidence_link","status":"unresolved","requirement_ids":["R4-UNDEFINED"],"evidence_ids":["EV-UNDEFINED"]})
        card.issues.append(issue)
        facts=[item.model_dump() for item in all_requirements(card)]
        engine.enforce_verdict(card,card.audit)
        assert "结构/引用校验未通过" in card.audit.summary
        context=engine.store.get(run_id,kind="run")["data"]["context"]
        fixed=client.portal.call(engine.repair_structure,run_id,card,context)
        assert not validate_card(fixed)
        assert "结构/引用校验未通过" not in fixed.audit.summary
        assert [item.model_dump() for item in all_requirements(fixed)] == facts
        retained=next(item for item in fixed.issues if item.id==issue.id)
        assert retained.status=="unresolved" and retained.description==issue.description
        assert not retained.requirement_ids and not retained.evidence_ids
        assert any("EV-UNDEFINED" in item.description for item in fixed.issues)
        assert any("R4-UNDEFINED" in item.description for item in fixed.issues)
        assert not fake.calls


def test_invalid_known_batch_becomes_visible_critical_gap_without_losing_valid_work(tmp_path):
    class BrokenSpecialist(FakeClient):
        async def requirements_prompt(self, session, role, payload, schema, instruction):
            result = await super().requirements_prompt(session, role, payload, schema, instruction)
            if role == "requirements-performance":
                raise DomainError("AGENT_OUTPUT_INVALID", "已结束的无效提取", 503)
            if role == "requirements-auditor":
                result.verdict = "pass"
            return result

    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=BrokenSpecialist)) as client:
        run = wait(client, generate(client,create(client)))
        assert run["status"] == "completed", run
        assert len(run["incomplete_stages"]) == 3
        assert any(event["kind"] == "warning" for event in run["events"])
        assert run["draft_counts"]["control_functions"] > 0
        assert run["events"][-1]["kind"] == "published"
        version = client.get(PREFIX+f"/tasks/{run['task_id']}/versions/{run['version_id']}").json()
        assert version["result"]["audit"]["verdict"] == "fail"
        assert "关键问题未闭环" in version["result"]["audit"]["summary"]
        assert version["result"]["version"]["delivery_state"] == "draft"
        assert any(item["category"] == "extraction_incomplete" and item["severity"] == "critical" for item in version["result"]["issues"])
        response=client.get(version["artifact"]["download_url"])
        assert response.status_code == 200
        from io import BytesIO

        from docx import Document

        word=Document(BytesIO(response.content))
        paragraphs="\n".join(item.text for item in word.paragraphs)
        assert "本次有 3 个步骤未形成有效增量" in paragraphs
        assert "不能视为已完成全部工程复核" in paragraphs
        assert "r3/R3 未形成通过校验的分析增量" in paragraphs
