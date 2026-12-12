"""Completed invalid responses repair locally; uncertain requests keep their session."""

import copy
import json

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from apps.orchestrator.specialist_execution import SpecialistExecution
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.requirements_json import extract_json
from packages.contracts.common import uid
from packages.contracts.strategy_document import StrategyDocumentDraft, StrategyDocumentPlan
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.strategy_document_fixtures import StrategyDocumentFakeClient
from tests.test_api import headers
from tests.test_strategy import PREFIX, wait
from tests.test_strategy_document import start, upload


def parse_model(session, role, schema, text, *, finish="stop"):
    return extract_json(
        {"info": {"role": "assistant", "sessionID": session,
                  "parentID": OpenCodeClient.message_id(session), "agent": role,
                  "time": {"completed": 1}, "finish": finish},
         "parts": [{"type": "text", "text": text}]}, session, schema, role,
    )


def test_group_syntax_and_numeric_errors_all_receive_specific_feedback(tmp_path):
    class SeveralErrors(StrategyDocumentFakeClient):
        plans = 0

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is not StrategyDocumentPlan:
                return value
            self.plans += 1
            raw = value.model_dump(mode="json")
            if self.plans == 1:
                raw["chapters"][0]["group_ids"].append(raw["chapters"][0]["group_ids"][0])
            elif self.plans == 2:
                assert "重复=" in payload["validation_error"]
                assert payload["previous_invalid_output"]["chapters"]
                return parse_model(session, role, schema, json.dumps(raw)[:-1])
            elif self.plans == 3:
                assert "JSON语法错误" in payload["validation_error"]
                assert "字符位置" in payload["validation_error"]
                assert isinstance(payload["previous_invalid_output"], str)
                raw["chapters"][1]["target_characters"] = 5200
            else:
                assert "chapters.1.target_characters" in payload["validation_error"]
                assert "5000" in payload["validation_error"] and "收到=5200" in payload["validation_error"]
                assert payload["previous_invalid_output"]["chapters"][1]["target_characters"] == 5200
            return parse_model(session, role, schema, json.dumps(raw))

    fake = SeveralErrors()
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        assert fake.plans == 4
        cp = client.app.state.strategy.store.get(run["run_id"], kind="run")["data"]["checkpoints"]["document/plan"]
        assert cp["attempt"] == 3 and len(cp["prior_attempts"]) == 3
        assert all("previous_invalid_output" not in p["returned_output"] for p in cp["prior_attempts"] if isinstance(p["returned_output"], dict))
        assert cp["base_payload"] != cp["payload"]


def test_exhausted_repairs_pause_and_resume_without_repeating_completed_siblings(tmp_path):
    class BrokenChapter(StrategyDocumentFakeClient):
        broken = True
        rejected = 0

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is StrategyDocumentDraft and payload["chapter"]["key"] == "C02":
                if self.broken:
                    self.rejected += 1
                    raw = value.model_dump(mode="json")
                    if self.rejected == 2:
                        return parse_model(session, role, schema, "{", finish="length")
                    raw["blocks"][0]["columns"] = ["多余表头"]
                    return parse_model(session, role, schema, json.dumps(raw))
            return value

    fake = BrokenChapter()
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "interrupted" and run["recoverable"], run
        assert run["error_code"] == "AGENT_REPAIR_EXHAUSTED"
        assert fake.rejected == 4
        engine = client.app.state.strategy
        row = engine.store.get(run["run_id"], kind="run")["data"]
        saved = copy.deepcopy({k: cp for k, cp in row["checkpoints"].items() if cp["state"] == "completed"})
        bad = next(cp for cp in row["checkpoints"].values() if cp["state"] == "repair_pending")
        assert bad["latest_invalid_output"]["blocks"][0]["columns"] == ["多余表头"]
        assert len(bad["prior_attempts"]) == 3
        assert bad.pop("last_response_truncated") is False
        # Simulate a pre-upgrade record that kept the old truncation flag.
        bad["output_truncated"] = True
        stored_run = engine.store.get(run["run_id"], kind="run")
        engine.store.put(run["run_id"], stored_run["owner_id"], run["task_id"], "run", row, "interrupted")
        fake.broken = False
        response = client.post(PREFIX + f"/runs/{run['run_id']}/recover", json={"schema_version": "1.0"}, headers=headers(client, uid()))
        assert response.status_code == 202, response.text
        final = wait(client, run["run_id"])
        assert final["status"] == "completed", final
        checkpoints = engine.store.get(run["run_id"], kind="run")["data"]["checkpoints"]
        assert all(checkpoints[key] == cp for key, cp in saved.items())


def test_unknown_repair_queries_original_session_instead_of_posting_again(tmp_path):
    class UnknownRepair(StrategyDocumentFakeClient):
        plans = 0

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is StrategyDocumentPlan:
                self.plans += 1
                if self.plans == 1:
                    raw = value.model_dump(mode="json")
                    raw["chapters"][1]["target_characters"] = 5200
                    return parse_model(session, role, schema, json.dumps(raw))
                assert "收到=5200" in payload["validation_error"]
                raise DomainError("RESULT_UNKNOWN", "模拟返回已生成，但本地接收中断", 503)
            return value

    fake = UnknownRepair()
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "interrupted" and run["error_code"] == "RESULT_UNKNOWN"
        engine = client.app.state.strategy
        sid = engine.store.get(run["run_id"], kind="run")["data"]["checkpoints"]["document/plan"]["session"]
        response = client.post(PREFIX + f"/runs/{run['run_id']}/recover", json={"schema_version": "1.0"}, headers=headers(client, uid()))
        assert response.status_code == 202
        assert wait(client, run["run_id"])["status"] == "completed"
        assert fake.plans == 2
        assert engine.store.get(run["run_id"], kind="run")["data"]["checkpoints"]["document/plan"]["session"] == sid


def test_large_rejected_output_cannot_displace_frozen_sources():
    class SmallBudget(SpecialistExecution):
        request_builder = staticmethod(lambda payload, schema, instruction: {"payload": payload, "system": instruction})

        def context_limit_bytes(self, schema):
            return 1600

    base = {"sources": [{"id": 1, "text": "完整原文" * 30}]}
    rejected = "模型无效返回" * 2000
    cp = {"session": "old", "attempt": 0, "instruction": "原始指令", "base_instruction": "原始指令",
          "payload": base, "base_payload": copy.deepcopy(base), "latest_invalid_output": rejected}
    SmallBudget().prepare_validation_repair(cp, StrategyDocumentPlan, "JSON缺少右括号")
    assert cp["payload"]["sources"] == base["sources"]
    assert "previous_invalid_output" not in cp["payload"]
    assert cp["payload"]["previous_output_saved"]
    assert cp["latest_invalid_output"] == rejected
    assert cp["prior_attempts"][0]["returned_output"] == rejected
    assert len(json.dumps(cp["model_request"], ensure_ascii=False).encode()) < 1600


def test_review_related_chapters_use_global_outline_but_findings_stay_in_shard():
    import pytest

    from packages.adapters.strategy_harness import validate_stage
    from packages.contracts.strategy_document import StrategyDocumentFinding, StrategyDocumentReview

    payload = {"sources": [{"id": 1, "text": "故障未复归不得自动重启。"}],
               "sections": [{"key": "C01", "blocks": [{"text": "直接自动重启。", "rows": []}]}],
               "outline": [{"key": "C01"}, {"key": "C08"}]}
    finding = StrategyDocumentFinding(chapter_key="C01", block_index=0, category="accuracy",
                                      severity="major", reason="恢复条件不符", suggestion="保留复归条件",
                                      source_ids=[1], source_quote="故障未复归不得自动重启", related_chapter_keys=["C08"])
    value = StrategyDocumentReview(summary="核对", findings=[finding])
    validate_stage(value, payload)
    finding.related_chapter_keys = ["C09"]
    with pytest.raises(DomainError, match="无效编号"):
        validate_stage(value, payload)
    finding.related_chapter_keys = ["C08"]
    finding.chapter_key = "C08"
    with pytest.raises(DomainError, match="本片可定位章节"):
        validate_stage(value, payload)


def test_review_reports_all_wrong_source_ids_without_accepting_other_sources():
    import pytest

    from packages.adapters.strategy_harness import validate_stage
    from packages.contracts.strategy_document import StrategyDocumentFinding, StrategyDocumentReview

    payload = {"sources": [{"id": 1, "text": "故障未复归不得自动重启。"},
                            {"id": 2, "text": "保护动作优先于过程控制。"}],
               "sections": [{"key": "C01", "blocks": [{"text": "正文", "rows": []}]}]}
    value = StrategyDocumentReview(summary="核对", findings=[
        StrategyDocumentFinding(chapter_key="C01", block_index=0, category="accuracy",
                                severity="major", reason="核对保护优先级", suggestion="保留原文约束",
                                source_ids=[1], source_quote="保护动作优先于过程控制")
        for _ in range(2)
    ])
    with pytest.raises(DomainError) as caught:
        validate_stage(value, payload)
    text = caught.value.repair_feedback
    assert '"finding_index":0' in text and '"finding_index":1' in text
    assert '"exact_match_source_ids":[2]' in text
    assert all(f.source_ids == [1] for f in value.findings)


def test_draft_feedback_combines_reference_coverage_and_diagram_errors():
    import pytest

    from packages.adapters.strategy_harness import validate_stage
    from packages.contracts.requirements_document import RequirementDocumentBlock

    value = StrategyDocumentDraft(summary="草稿", blocks=[RequirementDocumentBlock(
        kind="prose", text="已有正文", source_ids=[99],
    )])
    payload = {"chapter": {"diagram": "architecture"}, "primary_source_ids": [1],
               "sources": [{"id": 1, "locator": "验证范围；正文块1",
                            "text": "项目仿真参数不得提升为实际机组定值或现场整定值。"}]}
    with pytest.raises(DomainError) as caught:
        validate_stage(value, payload)
    feedback = caught.value.repair_feedback
    assert '"field":"blocks[0].source_ids"' in feedback
    assert '"invalid_ids":[99]' in feedback
    assert '"missing_sources"' in feedback
    assert "项目仿真参数不得提升为实际机组定值或现场整定值" in feedback
    assert "实际逻辑/状态图" in feedback
    assert value.blocks[0].source_ids == [99]


def test_large_diagnostics_also_fit_without_dropping_frozen_sources():
    class SmallBudget(SpecialistExecution):
        request_builder = staticmethod(lambda payload, schema, instruction: {"payload": payload, "system": instruction})

        def context_limit_bytes(self, schema):
            return 1800

    base = {"sources": [{"id": 1, "text": "完整工程原文" * 25}]}
    feedback = "字段约束错误；收到=5200，允许最大5000。" * 1000
    cp = {"session": "old", "attempt": 0, "instruction": "原始指令", "base_instruction": "原始指令",
          "payload": base, "base_payload": copy.deepcopy(base), "latest_invalid_output": {"invalid": "输出" * 5000}}
    SmallBudget().prepare_validation_repair(cp, StrategyDocumentPlan, feedback)
    assert cp["payload"]["sources"] == base["sources"]
    assert cp["repair_feedback"] == feedback and cp["repair_feedback_shortened"]
    assert cp["payload"]["validation_error"] and len(cp["payload"]["validation_error"]) < len(feedback)
    assert len(json.dumps(cp["model_request"], ensure_ascii=False, separators=(",", ":")).encode()) <= 1800


def test_register_feedback_identifies_every_mixed_group_and_member_status():
    import pytest

    from packages.adapters.strategy_harness import validate_stage
    from packages.contracts.strategy_document import StrategyDocumentRegister

    payload = {"items": [
        {"key": "A", "status": "derived_design"}, {"key": "B", "status": "candidate"},
        {"key": "C", "status": "candidate"}, {"key": "D", "status": "input_required"},
    ]}
    value = StrategyDocumentRegister(summary="归并", groups=[
        dict(title="组一", members=["A", "B"], resolution="保持内容", next_action="复核"),
        dict(title="组二", members=["C", "D"], resolution="保持内容", next_action="复核"),
    ])
    with pytest.raises(DomainError) as caught:
        validate_stage(value, payload)
    feedback = caught.value.repair_feedback
    assert "groups[0]" in feedback and "groups[1]" in feedback
    for key, status in [(item["key"], item["status"]) for item in payload["items"]]:
        assert json.dumps({"key": key, "status": status}, separators=(",", ":")) in feedback
    assert [group.members for group in value.groups] == [["A", "B"], ["C", "D"]]
    value.groups = [value.groups[0].model_copy(update={"members": [item["key"]]}) for item in payload["items"]]
    validate_stage(value, payload)
