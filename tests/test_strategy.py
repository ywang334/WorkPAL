import hashlib
import io
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from docx import Document

from apps.orchestrator import strategy
from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.strategy_input import read_strategy_card
from packages.adapters.strategy_validate import (
    change_requests,
    final_checks,
    validate_analysis,
    validate_capability,
    validate_design,
)
from packages.contracts.common import uid
from packages.contracts.strategy import (
    StrategyAnalysis,
    StrategyCapability,
    StrategyDecision,
    StrategyDesign,
)
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.strategy_fixtures import StrategyFakeClient, strategy_output
from tests.test_api import headers

CARD = Path(__file__).resolve().parents[1] / "AP1000主给水系统测控需求卡_基础审核通过版.docx"
PREFIX = "/api/v1/strategy"


def create_and_upload(client):
    response = client.post(
        PREFIX + "/tasks",
        json={"schema_version": "1.0", "project": "AP1000主给水系统"},
        headers=headers(client, uid()),
    )
    assert response.status_code == 201, response.text
    task = response.json()["task_id"]
    content = CARD.read_bytes()
    response = client.post(
        PREFIX + f"/tasks/{task}/sources",
        files={
            "files": (
                CARD.name,
                content,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
        headers=headers(client, uid()),
    )
    assert response.status_code == 200, response.text
    return task, response.json()


def start(client, task, source, **extra):
    response = client.post(
        PREFIX + f"/tasks/{task}/runs",
        json={
            "schema_version": "1.0",
            "source_id": source["source_id"],
            "workflow_version": "legacy-v8",
            **extra,
        },
        headers=headers(client, uid()),
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def wait(client, run):
    for _ in range(500):
        response = client.get(PREFIX + "/runs/" + run).json()
        if response["status"] not in {"queued", "running"}:
            return response
        time.sleep(0.02)
    raise AssertionError(response)


def test_actual_first_stage_word_parallel_workflow_and_graphs(tmp_path):
    fake = StrategyFakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        assert (
            source["requirement_count"],
            source["scenario_count"],
            source["equipment_count"],
        ) == (116, 31, 48)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        assert fake.strategy_peak == 2
        assert fake.strategy_roles == [
            "strategy-analysis",
            "strategy-capability",
            "strategy-design",
        ]
        assert len(run["steps"]) == 3
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        result = version["result"]
        assert result["validation_state"] == "logical_design_only"
        assert result["input"]["sha256"] == hashlib.sha256(CARD.read_bytes()).hexdigest()
        assert len(result["input"]["requirements"]) == 116
        assert any("未闭环 2 项" in note for note in result["input"]["notes"])
        response = client.get(version["artifact"]["download_url"])
        assert response.status_code == 200
        assert hashlib.sha256(response.content).hexdigest() == version["artifact"]["sha256"]
        doc = Document(io.BytesIO(response.content))
        assert len(doc.inline_shapes) == 2
        source_logic = next(
            table for table in doc.tables if table.cell(0, 0).text == "本回路原需求逻辑"
        )
        first_fact = next(
            fact for fact in result["input"]["requirements"] if fact["id"] == "R1-CF-01"
        )
        assert (
            next(
                row.cells[1].text
                for row in source_logic.rows
                if row.cells[0].text.startswith("R1-CF-01")
            )
            == first_fact["text"]
        )
        assert {"一、需求条目化清单", "四、系统状态机", "五、控制回路逻辑框图"} <= {
            p.text for p in doc.paragraphs
        }
        diagrams = client.app.state.strategy.store.get(run["version_id"])["data"]["diagrams"]
        for key in diagrams:
            svg = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}/diagrams/{key}")
            assert svg.status_code == 200
            assert "<svg" in svg.text and "<script" not in svg.text
        assert (
            client.get(
                PREFIX + f"/tasks/{task}/versions/{run['version_id']}/diagrams/not-a-graph"
            ).status_code
            == 404
        )


def outputs(tmp_path):
    from apps.orchestrator.strategy import StrategyEngine

    card = read_strategy_card(CARD)
    engine = object.__new__(StrategyEngine)
    a = strategy_output(StrategyAnalysis, engine.payload("test", card, "strategy-analysis", ""))
    b = strategy_output(StrategyCapability, engine.payload("test", card, "strategy-capability", ""))
    c = strategy_output(StrategyDesign, engine.payload("test", card, "strategy-design", "", a, b))
    return card, a, b, c


def test_guards_reject_omission_bad_refs_and_hardware_mismatch(tmp_path):
    card, a, b, c = outputs(tmp_path)
    validate_analysis(card, a)
    validate_capability(card, b)
    validate_design(card, a, b, c)
    a.reviewed_ids.pop()
    with pytest.raises(DomainError, match="完整条目"):
        validate_analysis(card, a)
    c.loops[0].measurement_ids = ["invented-sensor"]
    with pytest.raises(DomainError, match="未定义引用"):
        validate_design(card, a, b, c)
    c.loops[0].measurement_ids = []
    b.checks[1].status = "mismatch"
    b.checks[1].limitation = "执行速率不足以满足关联瞬态指标，需要工艺组选型。"
    changes = change_requests(card, b)
    assert len(changes) == 1 and changes[0].recipient == "工艺组"
    assert changes[0].status == "draft_pending_submission"
    checks = final_checks(card, a, b, c)
    assert any(i.id == "LIMIT-LOOP-01" for i in checks)
    assert any(i.id == "CHAIN-LOOP-01" for i in checks)


def test_invented_chinese_time_cannot_pass_quantitative_guard(tmp_path):
    from packages.contracts.strategy import StrategyAddition

    card, analysis, capability, design = outputs(tmp_path)
    analysis.additions = [
        StrategyAddition(
            id="ADD-TIME",
            kind="requirement",
            title="时间待核实",
            statement="故障后等待999秒再复归",
            refs=["R1-CF-15"],
            confirmed=True,
        )
    ]
    checks = final_checks(card, analysis, capability, design)
    assert any(item.id == "VALUE-ADD-TIME" and item.severity == "critical" for item in checks)


def test_compiler_preserves_source_representatives_and_authored_transition_order(tmp_path):
    from apps.orchestrator.strategy import StrategyEngine
    from packages.adapters.strategy_compile import compile_strategy

    card, analysis, capability, _ = outputs(tmp_path)
    engine = object.__new__(StrategyEngine)
    choice = strategy_output(
        StrategyDecision, engine.payload("test", card, "strategy-design", "", analysis, capability)
    )
    choice.transitions[1].source = choice.transitions[0].source
    compiled = compile_strategy(card, analysis, capability, choice)
    assert {state.id for state in compiled.states} <= {scenario.id for scenario in card.scenarios}
    assert compiled.transitions[0].priority < compiled.transitions[1].priority
    for transition, original in zip(compiled.transitions, choice.transitions):
        assert {original.source, original.target} <= set(transition.refs)
    choice.transitions.reverse()
    reordered = compile_strategy(card, analysis, capability, choice)
    assert reordered.transitions[0].id == compiled.transitions[1].id
    assert reordered.transitions[0].priority < reordered.transitions[1].priority


def test_one_small_patch_completes_scope_and_recovery_without_rewriting_candidate(tmp_path):
    class MissingBinding(StrategyFakeClient):
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            result = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is StrategyDecision:
                result.loops[0].requirement_ids.pop()
                result.transitions.pop()
                result.states[-1].terminal = True
            return result

    fake = MissingBinding()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        assert fake.strategy_roles.count("strategy-design") == 2
        result = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()["result"]
        assert not [
            issue
            for issue in result["checks"]
            if issue["id"].startswith(("LOOP-", "STATE-", "DEADEND-"))
        ]
        assert len(result["design"]["loops"]) == 1
        assert not result["design"]["states"][-1]["terminal"]


def test_source_recovery_cannot_be_hidden_by_terminal_flag(tmp_path):
    card, analysis, capability, design = outputs(tmp_path)
    design.states[-1].terminal = True
    design.transitions = [t for t in design.transitions if t.source != design.states[-1].id]
    checks = final_checks(card, analysis, capability, design)
    assert any(item.id == "DEADEND-" + design.states[-1].id for item in checks)


def test_unknown_request_only_queries_original_session(tmp_path, monkeypatch):
    class UnknownClient(StrategyFakeClient):
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            output = await super().strategy_prompt(session, role, payload, schema, instruction)
            if role == "strategy-analysis":
                raise DomainError("RESULT_UNKNOWN")
            return output

    fake = UnknownClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "interrupted", run
        assert fake.strategy_roles.count("strategy-analysis") == 1
        real_now = strategy.now
        monkeypatch.setattr(
            strategy,
            "now",
            lambda: (datetime.fromisoformat(real_now()) + timedelta(hours=1))
            .isoformat()
            .replace("+00:00", "Z"),
        )
        response = client.post(
            PREFIX + f"/runs/{run['run_id']}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202, response.text
        resumed = response.json()
        assert resumed["elapsed_seconds"] == run["elapsed_seconds"]
        assert resumed["created_at"] == run["created_at"]
        completed = wait(client, run["run_id"])
        assert completed["status"] == "completed", completed
        assert 0 < completed["elapsed_seconds"] - resumed["elapsed_seconds"] < 3600
        assert fake.strategy_roles.count("strategy-analysis") == 1
        assert fake.strategy_roles.count("strategy-capability") == 1


def test_cancel_confirms_both_parallel_sessions(tmp_path):
    fake = StrategyFakeClient(delay=5)
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        run_id = start(client, task, source)
        for _ in range(100):
            if fake.strategy_peak == 2:
                break
            time.sleep(0.02)
        assert fake.strategy_peak == 2
        response = client.post(
            PREFIX + f"/runs/{run_id}/cancel",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 200, response.text
        run = wait(client, run_id)
        assert run["status"] == "cancelled", run
        assert client.get(PREFIX + f"/tasks/{task}/versions").json()["items"] == []
        assert "strategy-design" not in fake.strategy_roles


def test_strict_review_and_owner_isolation(tmp_path):
    fake = StrategyFakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        run = wait(client, start(client, task, source, review_mode="strict"))
        assert run["status"] == "completed", run
        assert fake.strategy_roles[-1] == "strategy-audit"
        user = client.app.state.platform.create_user(
            "strategy-other", "other", "strong-strategy-password"
        )
        token, _, _ = client.app.state.platform.login(user["username"], "strong-strategy-password")
        client.cookies.set("office_session", token)
        assert client.get(PREFIX + "/runs/" + run["run_id"]).status_code == 404
        assert client.get(PREFIX + f"/tasks/{task}").status_code == 404
        assert client.get(source["download_url"]).status_code == 404


def test_new_scenario_triggers_one_bounded_capability_recheck(tmp_path):
    from packages.contracts.strategy import CapabilityCheck, StrategyAddition

    class AddedScenario(StrategyFakeClient):
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            result = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is StrategyAnalysis:
                result.additions = [
                    StrategyAddition(
                        id="NEW-SC-01",
                        kind="scenario",
                        title="新增工况",
                        statement="待补充过渡条件",
                        refs=["R1-CF-01"],
                    )
                ]
            if schema is StrategyCapability and payload.get("existing_checks"):
                result.checks = [
                    CapabilityCheck(
                        id="CAP-NEW",
                        kind="chain",
                        requirement_ids=[],
                        equipment_ids=[],
                        scenario_ids=["NEW-SC-01"],
                        status="unknown",
                        basis="新增过渡条件待明确",
                        limitation="需补充动作幅度与时限",
                        verification="补充后核对执行能力",
                    )
                ]
                result.reviewed_ids = ["NEW-SC-01"]
            if schema is StrategyDecision:
                result.states[1].scenario_ids.append("NEW-SC-01")
                result.loops[0].scenario_ids.append("NEW-SC-01")
            return result

    fake = AddedScenario()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        assert fake.strategy_roles.count("strategy-capability") == 2
        assert len(fake.strategy_roles) == 4
        result = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()["result"]
        assert result["delivery_state"] == "draft"
        assert any(c["id"] == "CAP-NEW" for c in result["capability"]["checks"])
        assert any(i["id"] == "ADD-NEW-SC-01" for i in result["checks"])
        assert not any(i["id"] == "RECHECK-NEW-SC-01" for i in result["checks"])


def test_known_hardware_mismatch_creates_request_and_keeps_draft(tmp_path):
    class Mismatch(StrategyFakeClient):
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            result = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is StrategyCapability:
                result.checks[1].status = "mismatch"
                result.checks[1].limitation = "执行速率不足，需工艺组选型变更。"
            if schema is StrategyDesign:
                result.loops[0].status = "conditional"
            return result

    fake = Mismatch()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        result = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()["result"]
        assert result["delivery_state"] == "draft"
        assert result["changes"][0]["proposer"] == "仪控组"
        assert result["changes"][0]["recipient"] == "工艺组"
        assert result["changes"][0]["status"] == "draft_pending_submission"


def test_repeated_submission_returns_original_run_and_invalid_upload_rejected(tmp_path):
    fake = StrategyFakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        key = uid()
        body = {
            "schema_version": "1.0",
            "source_id": source["source_id"],
            "workflow_version": "legacy-v8",
        }
        first = client.post(PREFIX + f"/tasks/{task}/runs", json=body, headers=headers(client, key))
        second = client.post(
            PREFIX + f"/tasks/{task}/runs", json=body, headers=headers(client, key)
        )
        assert first.status_code == second.status_code == 202
        assert first.json()["run_id"] == second.json()["run_id"]
        run = wait(client, first.json()["run_id"])
        assert run["status"] == "completed", run
        assert len(fake.strategy_roles) == 3
        invalid = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": ("bad.docx", b"not a zip")},
            headers=headers(client, uid()),
        )
        assert invalid.status_code == 422


def test_strict_upgrade_reuses_unchanged_design_without_new_professional_calls(tmp_path):
    fake = StrategyFakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = create_and_upload(client)
        first = wait(client, start(client, task, source))
        assert first["status"] == "completed", first
        assert len(fake.strategy_roles) == 3
        second = wait(
            client,
            start(
                client, task, source, review_mode="strict", expected_version_id=first["version_id"]
            ),
        )
        assert second["status"] == "completed", second
        assert fake.strategy_roles == [
            "strategy-analysis",
            "strategy-capability",
            "strategy-design",
            "strategy-audit",
        ]
        assert all(
            "复用" in step["activity"]
            for step in second["steps"]
            if step["role"] != "strategy-audit"
        )


def test_strategy_files_follow_standard_backup_restore(tmp_path):
    from scripts.backup import backup, restore

    original = tmp_path / "backend"
    with TestClient(
        create_app(Settings(state_dir=original), client_factory=StrategyFakeClient)
    ) as client:
        task, source = create_and_upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        artifact = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()[
            "artifact"
        ]
    backup(original, tmp_path / "backup")
    restore(tmp_path / "backup", tmp_path / "restored")
    with TestClient(
        create_app(Settings(state_dir=tmp_path / "restored"), client_factory=StrategyFakeClient)
    ) as client:
        restored = client.get(artifact["download_url"])
        assert restored.status_code == 200
        assert hashlib.sha256(restored.content).hexdigest() == artifact["sha256"]
        assert client.get(source["download_url"]).content == CARD.read_bytes()
