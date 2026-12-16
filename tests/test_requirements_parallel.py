import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from apps.orchestrator.requirements_parallel import partition_evidence
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.requirements_batches import evidence_rows
from packages.adapters.requirements_json import extract_json, json_request
from packages.contracts.requirements import CardAnalysisStage, CardIssue, CardWorkPlan
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.test_api import headers
from tests.test_requirements_workflow import PREFIX, create, generate, wait


def submit(client, task, **kwargs):
    return generate(client, task, workflow_version="parallel-v2", **kwargs)


def test_five_professionals_are_concurrent_independent_and_only_one_audit_pass(tmp_path):
    class Concurrent(FakeClient):
        def __init__(self):
            super().__init__()
            self.professionals = set()
            self.professional_gate = asyncio.Event()
            self.audit_active = 0
            self.max_audit_active = 0

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            if schema is CardAnalysisStage:
                self.professionals.add(role)
                if len(self.professionals) == 5:
                    self.professional_gate.set()
                await asyncio.wait_for(self.professional_gate.wait(), 2)
                assert not payload["existing_requirements"]
                assert not payload["known_equipment"] and not payload["known_scenarios"]
            if role == "requirements-auditor":
                self.audit_active += 1
                self.max_audit_active = max(self.max_audit_active, self.audit_active)
                await asyncio.sleep(0.05)
            result = await super().requirements_prompt(session, role, payload, schema, instruction)
            if role == "requirements-auditor":
                self.audit_active -= 1
            return result

    fake = Concurrent()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        # Every subsequent document-based acceptance uses the renamed input.
        source = Path(os.environ.get("WORKPAL_TEST_FIXTURES", ".")) / "AP1000主给水系统测控资料_完整版.md"
        upload = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": (source.name, source.read_bytes(), "text/markdown")},
            headers=headers(client),
        )
        assert upload.status_code == 200, upload.text
        run = wait(
            client, submit(client, task, source_ids=[upload.json()["items"][0]["source_id"]])
        )
        assert run["status"] == "completed", run
        assert not run["incomplete_stages"]
        assert not run["active_stages"]
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        assert len(version["result"]["round_records"]) == 1
        assert len(version["result"]["round_records"][0]["audit_pieces"]) == len(
            [call for call in fake.calls if call[0] == "requirements-auditor"]
        )
        assert fake.max_audit_active > 1
        assert len(fake.professionals) == 5
        assert len([call for call in fake.calls if call[0] == "requirements-control"]) == 1
        row = client.app.state.requirements.store.get(run["run_id"], kind="run")
        assert len(row["data"]["checkpoints"]) == run["completed_stages"] - 1
        assert all(cp["state"] == "completed" for cp in row["data"]["checkpoints"].values())
        audits = [payload for role, payload in fake.calls if role == "requirements-auditor"]
        audit_ids = {
            row[metadata["columns"].index("evidence_id")]
            for payload in audits
            for metadata, row in evidence_rows(payload)
        }
        assert audit_ids == {item["evidence_id"] for item in version["result"]["evidence_records"]}


def test_multiple_missing_fields_use_one_complete_repair_and_preserve_valid_parallel_work(tmp_path):
    class Missing(FakeClient):
        broken = False
        repaired = False

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            result = await super().requirements_prompt(session, role, payload, schema, instruction)
            if role == "requirements-function":
                if not self.broken:
                    self.broken = True
                    error = DomainError(
                        "AGENT_OUTPUT_INVALID", "requirements.0.id/title/statement: missing", 503
                    )
                    error.invalid_output = {"summary": "缺少多个字段"}
                    raise error
                assert (
                    schema is CardAnalysisStage and "一次修复所有错误" in payload["format_feedback"]
                )
                assert payload["previous_invalid_output"] == {"summary": "缺少多个字段"}
                self.repaired = True
            return result

    fake = Missing()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        run = wait(client, submit(client, create(client)))
        assert run["status"] == "completed" and fake.repaired, run
        assert not run["incomplete_stages"]
        assert len([c for c in fake.calls if c[0] == "requirements-function"]) == 2
        assert all(
            cp["state"] == "completed"
            for cp in client.app.state.requirements.store.get(run["run_id"], kind="run")["data"][
                "checkpoints"
            ].values()
        )


def test_repeated_invalid_output_exhausts_bounded_repair_and_exports_explicit_draft(tmp_path):
    class Stuck(FakeClient):
        async def requirements_prompt(self, *args):
            result = await super().requirements_prompt(*args)
            if args[1] == "requirements-performance":
                error = DomainError("AGENT_OUTPUT_INVALID", "所有必需字段缺失", 503)
                error.invalid_output = {"summary": "相同的无效返回"}
                raise error
            return result

    fake = Stuck()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        run = wait(client, submit(client, create(client)))
        assert run["status"] == "completed", run
        assert len(run["incomplete_stages"]) == 1
        assert len([c for c in fake.calls if c[0] == "requirements-performance"]) == 4
        v = client.get(PREFIX + f"/tasks/{run['task_id']}/versions/{run['version_id']}").json()
        assert (
            v["result"]["audit"]["verdict"] == "fail"
            and v["result"]["version"]["delivery_state"] == "draft"
        )


@pytest.mark.parametrize("network_failure", [False, True])
def test_unknown_parallel_request_recovers_only_original_session(
    tmp_path, monkeypatch, network_failure
):
    class Unknown(FakeClient):
        once = False
        queries = []

        async def requirements_prompt(self, *args):
            result = await super().requirements_prompt(*args)
            if args[1] == "requirements-function" and not self.once:
                self.once = True
                if network_failure:
                    import httpx

                    raise httpx.ReadError("connection closed after model request")
                raise DomainError("RESULT_UNKNOWN")
            return result

        async def recover_requirements_json(self, session, schema, role, *, budget):
            self.queries.append(session)
            return self.sessions[session]

    fake = Unknown()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        rid = submit(client, create(client))
        run = wait(client, rid)
        assert run["status"] == "result_unknown", run
        row = client.app.state.requirements.store.get(rid, kind="run")
        original = {key: cp["session_id"] for key, cp in row["data"]["checkpoints"].items()}
        from apps.orchestrator import requirements_parallel

        def changed_builder(*args, **kwargs):
            raise AssertionError("Recovery must use frozen professional job inputs")

        monkeypatch.setattr(requirements_parallel, "professional_payload", changed_builder)
        response = client.post(
            PREFIX + f"/runs/{rid}/recover", json={"schema_version": "1.0"}, headers=headers(client)
        )
        assert response.status_code == 202, response.text
        final = wait(client, rid)
        assert final["status"] == "completed", final
        assert len(fake.queries) == 1
        assert len([c for c in fake.calls if c[0] == "requirements-function"]) == 1
        current = client.app.state.requirements.store.get(rid, kind="run")
        assert all(
            current["data"]["checkpoints"][key]["session_id"] == sid
            for key, sid in original.items()
        )


@pytest.mark.parametrize("closure_basis", ["missing", "reference"])
def test_unsupported_closure_is_retained_open_before_saving_the_stage(tmp_path, closure_basis):
    class UnsupportedClosure(FakeClient):
        async def requirements_prompt(self, *args):
            report = await super().requirements_prompt(*args)
            if args[1] == "requirements-measurement":
                issue = CardIssue(
                    id="ISS-R5-B1-CLOSURE",
                    severity="critical",
                    category="source_gap",
                    owner_role="requirements-measurement",
                    description="测点批准依据待核验",
                    requirement_ids=[report.requirements[0].id],
                    evidence_ids=report.requirements[0].evidence_ids,
                    required_material="项目批准依据",
                    impact="仍需复核",
                    next_action="补充依据",
                    status="resolved",
                )
                issue.closure_reason = "" if closure_basis == "missing" else "使用所引资料关闭"
                issue.closure_evidence_ids = (
                    [] if closure_basis == "missing" else issue.evidence_ids
                )
                report.issues.append(issue)
            return report

    fake = UnsupportedClosure()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run = wait(client, submit(client, task, review_mode="basic"))
        assert run["status"] == "completed", run
        cp = client.app.state.requirements.store.get(run["run_id"], kind="run")["data"][
            "checkpoints"
        ]["analysis/R5/batch-1"]
        assert cp["state"] == "completed" and not cp.get("format_repair_count")
        assert cp["closure_adjustments"][0]["original_issues"][0]["status"] == "resolved"
        issue_id = cp["closure_adjustments"][0]["original_issues"][0]["id"]
        assert (
            next(item for item in cp["result"]["issues"] if item["id"] == issue_id)["status"]
            == "unresolved"
        )
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        assert (
            next(item for item in version["result"]["issues"] if item["id"] == issue_id)["status"]
            == "unresolved"
        )
        assert len([role for role, _ in fake.calls if role == "requirements-measurement"]) == 1


def test_legacy_saved_invalid_closure_recovers_without_repeating_model_work(tmp_path, monkeypatch):
    class MeasurementIssue(FakeClient):
        async def requirements_prompt(self, *args):
            report = await super().requirements_prompt(*args)
            if args[1] == "requirements-measurement":
                report.issues.append(
                    CardIssue(
                        id="ISS-R5-B1-CLOSURE",
                        severity="critical",
                        category="source_gap",
                        owner_role="requirements-measurement",
                        description="测点批准依据待核验",
                        requirement_ids=[report.requirements[0].id],
                        evidence_ids=report.requirements[0].evidence_ids,
                        required_material="项目批准依据",
                        impact="仍需复核",
                        next_action="补充依据",
                        status="unresolved",
                    )
                )
            return report

    fake = MeasurementIssue()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        engine = client.app.state.requirements
        original_merge = engine.merge_issues
        injected = False

        def legacy_merge(result, items):
            nonlocal injected
            if not injected and any(
                item.owner_role == "requirements-measurement" for item in items
            ):
                injected = True
                row = engine.store.get(engine.active_id, kind="run")
                cp = row["data"]["checkpoints"]["analysis/R5/batch-1"]
                cp["result"]["issues"][0].update(
                    status="resolved", closure_reason="", closure_evidence_ids=[]
                )
                engine.store.put(
                    row["id"], row["owner_id"], row["task_id"], "run", row["data"], row["status"]
                )
                raise DomainError("ISSUE_CLOSURE_INVALID", "问题关闭必须提供证据与原因", 503)
            return original_merge(result, items)

        monkeypatch.setattr(engine, "merge_issues", legacy_merge)
        task = create(client)
        rid = submit(client, task, review_mode="basic")
        stopped = wait(client, rid)
        assert stopped["status"] == "failed" and stopped["error_code"] == "ISSUE_CLOSURE_INVALID"
        before = engine.store.get(rid, kind="run")["data"]["checkpoints"]
        original_calls = list(fake.calls)
        response = client.post(
            PREFIX + f"/runs/{rid}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, "legacy-recover"),
        )
        assert response.status_code == 202, response.text
        final = wait(client, rid)
        assert final["status"] == "completed", final
        assert fake.calls == original_calls
        after = engine.store.get(rid, kind="run")["data"]["checkpoints"]
        for key, old in before.items():
            assert after[key].get("session_id") == old.get("session_id")
            assert after[key]["fingerprint"] == old["fingerprint"]
            for field in ("requirements", "equipment", "scenarios"):
                assert after[key]["result"].get(field) == old["result"].get(field)
        assert (
            after["analysis/R5/batch-1"]["closure_adjustments"][0]["original_issues"][0]["status"]
            == "resolved"
        )
        assert any(event["title"] == "保留待复核问题" for event in final["events"])
        assert final["completed_stages"] == final["total_stages"]


def test_topic_assignment_keeps_complete_rows_and_covers_the_entire_input():
    groups = [
        {
            "source_id": "source",
            "columns": ["evidence_id", "excerpt"],
            "rows": [
                ["EV1", "# 系统边界"],
                ["EV2", "完整原文一"],
                ["EV3", "## 控制模式"],
                ["EV4", "完整原文二"],
                ["EV5", "## 参考资料"],
                ["EV6", "完整原文三"],
            ],
        }
    ]
    routed = partition_evidence(groups)
    assert {row[0] for rows in routed.values() for _, row in rows} == {
        "EV1",
        "EV2",
        "EV3",
        "EV4",
        "EV5",
        "EV6",
    }
    assert any(row == ["EV4", "完整原文二"] for _, row in routed["R2"])
    assert not any(row[0] == "EV4" for _, row in routed["R4"])


def test_cancellation_aborts_every_concurrent_session_and_sends_no_queued_jobs(tmp_path):
    class Cancellable(FakeClient):
        def __init__(self):
            super().__init__()
            self.waiting = set()
            self.aborted = set()
            self.release = asyncio.Event()

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            if schema is CardAnalysisStage:
                self.waiting.add(session)
                await self.release.wait()
                raise DomainError("AGENT_RUNTIME_FAILED")
            return await super().requirements_prompt(session, role, payload, schema, instruction)

        async def abort(self, session):
            self.aborted.add(session)
            if len(self.aborted) == len(self.waiting):
                self.release.set()
            return True

    fake = Cancellable()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        rid = submit(client, create(client))
        for _ in range(150):
            if len(fake.waiting) == 5:
                break
            time.sleep(0.01)
        assert len(fake.waiting) == 5
        pending = set(fake.waiting)
        response = client.post(
            PREFIX + f"/runs/{rid}/cancel", json={"schema_version": "1.0"}, headers=headers(client)
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "cancelled"
        assert response.json()["active_stages"] == []
        assert fake.aborted == pending
        assert client.get(PREFIX + f"/runs/{rid}").json()["status"] == "cancelled"
        assert (
            client.get(PREFIX + f"/tasks/{response.json()['task_id']}/versions").json()["items"]
            == []
        )


def test_uncertain_request_pauses_new_batches_until_the_original_is_queried(tmp_path):
    class Uncertain(FakeClient):
        once = False

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            result = await super().requirements_prompt(session, role, payload, schema, instruction)
            if role == "requirements-function" and not self.once:
                self.once = True
                raise DomainError("RESULT_UNKNOWN")
            return result

        async def recover_requirements_json(self, session, schema, role, *, budget):
            return self.sessions[session]

    fake = Uncertain()
    fake.delay = 0.04
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        source = Path(os.environ.get("WORKPAL_TEST_FIXTURES", ".")) / "AP1000主给水系统测控资料_完整版.md"
        upload = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": (source.name, source.read_bytes(), "text/markdown")},
            headers=headers(client),
        )
        rid = submit(client, task, source_ids=[upload.json()["items"][0]["source_id"]])
        stopped = wait(client, rid)
        assert stopped["status"] == "result_unknown", stopped
        assert (
            len(
                [
                    call
                    for call in fake.calls
                    if call[0] not in {"requirements-control", "requirements-auditor"}
                ]
            )
            == 5
        )
        response = client.post(
            PREFIX + f"/runs/{rid}/recover", json={"schema_version": "1.0"}, headers=headers(client)
        )
        assert response.status_code == 202
        done = wait(client, rid)
        assert done["status"] == "completed", done


def test_json_response_disables_tools_and_never_parses_reasoning():
    role = "requirements-control"
    session = "ses_json_protocol"
    body = json_request({}, CardWorkPlan, "分配任务")
    assert body["format"] == {"type": "text"} and not any(body["tools"].values())
    professional = json_request({"category": "R4"}, CardAnalysisStage, "独立任务")
    model_schema = json.loads(professional["parts"][0]["text"])["output_schema"]
    assert model_schema["properties"]["equipment"]["const"] == []
    assert model_schema["properties"]["scenarios"]["const"] == []
    assert "CardEquipment" not in model_schema["$defs"]
    assert (
        model_schema["$defs"]["CardIssue"]["properties"]["owner_role"]["const"]
        == "requirements-protection"
    )
    plan = {
        "schema_version": "1.0",
        "summary": "已分工",
        "jobs": [{"category": f"R{i}", "instruction": "独立处理本专业"} for i in range(1, 6)],
    }
    info = {
        "role": "assistant",
        "sessionID": session,
        "parentID": OpenCodeClient.message_id(session),
        "agent": role,
        "time": {"completed": 1},
        "finish": "stop",
    }
    result = extract_json(
        {
            "info": info,
            "parts": [
                {"type": "reasoning", "text": "private"},
                {"type": "text", "text": json.dumps(plan)},
            ],
        },
        session,
        CardWorkPlan,
        role,
    )
    assert len(result.jobs) == 5
    with pytest.raises(DomainError):
        extract_json(
            {"info": info, "parts": [{"type": "reasoning", "text": json.dumps(plan)}]},
            session,
            CardWorkPlan,
            role,
        )
    with pytest.raises(DomainError) as truncated:
        extract_json(
            {
                "info": {**info, "finish": "length"},
                "parts": [{"type": "text", "text": json.dumps(plan)}],
            },
            session,
            CardWorkPlan,
            role,
        )
    assert truncated.value.output_truncated
    limited = json_request(
        {"category": "R5", "output_limits": {"requirements": 1, "equipment": 1, "issues": 0}},
        CardAnalysisStage,
        "缩小输出",
    )
    schema = json.loads(limited["parts"][0]["text"])["output_schema"]
    assert schema["properties"]["requirements"]["maxItems"] == 1
    assert schema["properties"]["equipment"]["maxItems"] == 1
    assert schema["properties"]["issues"]["maxItems"] == 0
    with pytest.raises(DomainError):
        extract_json(
            {"info": info, "parts": [{"type": "tool", "tool": "StructuredOutput"}]},
            session,
            CardWorkPlan,
            role,
        )


def test_unused_optional_text_nulls_do_not_require_inference_but_estimates_stay_strict():
    from tests.requirements_fixtures import generated

    role = "requirements-protection"
    session = "ses_optional_text"
    raw = generated(role, {"category": "R4", "response_protocol": "json-message-v1"}).model_dump(
        mode="json"
    )
    raw["issues"][0]["closure_reason"] = None
    value = raw["requirements"][0]["values"][0]
    for name in ("method", "assumptions", "uncertainty", "verification"):
        value[name] = None
    info = {
        "role": "assistant",
        "sessionID": session,
        "parentID": OpenCodeClient.message_id(session),
        "agent": role,
        "time": {"completed": 1},
        "finish": "stop",
    }

    def parse():
        return extract_json(
            {"info": info, "parts": [{"type": "text", "text": json.dumps(raw)}]},
            session,
            CardAnalysisStage,
            role,
        )

    result = parse()
    assert result.requirements[0].values[0].value is None
    assert result.issues[0].closure_reason == ""
    assert raw["issues"][0]["closure_reason"] is None
    value.update(value=5, evidence_status="estimate")
    with pytest.raises(DomainError):
        parse()


def test_declared_gaps_are_traced_without_changing_original_numeric_facts():
    from apps.orchestrator.requirements_parallel import register_declared_gaps
    from tests.requirements_fixtures import generated

    stage = generated(
        "requirements-protection", {"category": "R4", "response_protocol": "json-message-v1"}
    )
    stage.issues = []
    stage.requirements[0].issue_ids = []
    original = stage.requirements[0].values[0].model_dump()
    register_declared_gaps(stage, "R4")
    assert stage.requirements[0].values[0].model_dump() == original
    assert stage.issues[0].severity == "critical" and stage.issues[0].status == "unresolved"
    assert stage.requirements[0].issue_ids == [stage.issues[0].id]
    register_declared_gaps(stage, "R4")
    assert len(stage.issues) == 1


def test_literal_newlines_in_json_text_are_preserved_but_other_controls_are_rejected():
    role = "requirements-control"
    session = "ses_visible_newlines"
    raw = {
        "schema_version": "1.0",
        "summary": "资料要求\n保持原文",
        "jobs": [{"category": f"R{i}", "instruction": "独立处理本专业"} for i in range(1, 6)],
    }
    info = {
        "role": "assistant",
        "sessionID": session,
        "parentID": OpenCodeClient.message_id(session),
        "agent": role,
        "time": {"completed": 1},
        "finish": "stop",
    }
    text = json.dumps(raw, ensure_ascii=False).replace("\\n", "\n")
    result = extract_json(
        {"info": info, "parts": [{"type": "text", "text": text}]}, session, CardWorkPlan, role
    )
    assert result.summary == raw["summary"]
    with pytest.raises(DomainError):
        extract_json(
            {
                "info": info,
                "parts": [{"type": "text", "text": text.replace("资料要求", "资料\x00要求")}],
            },
            session,
            CardWorkPlan,
            role,
        )


def test_many_audit_check_names_have_a_bounded_overview_without_losing_pieces():
    import copy

    from apps.orchestrator.requirements_parallel import summarize_audits
    from packages.contracts.requirements import CardAuditStage

    pieces = [
        CardAuditStage(
            schema_version="1.0",
            summary=f"原始分片{i}",
            verdict="fail" if i == 7 else "pass",
            checks=[{"name": f"原始检查{i}-{j}", "text": f"完整保留意见{i}-{j}"} for j in range(5)],
            issues=[],
        )
        for i in range(11)
    ]
    original = copy.deepcopy(pieces)
    combined = summarize_audits(pieces)
    assert combined.verdict == "fail" and len(combined.checks) == 5
    assert "55 项" in combined.summary
    assert pieces == original and sum(len(piece.checks) for piece in pieces) == 55


def test_parallel_activity_is_saved_per_session_and_does_not_leak_after_terminal(tmp_path):
    from apps.orchestrator.requirements_parallel import update_activity
    from packages.adapters.requirements_activity import notify_progress

    class Progress(FakeClient):
        set_requirements_progress = OpenCodeClient.set_requirements_progress

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            notify_progress(self, session, state="submitted")
            notify_progress(
                self, session, state="receiving", characters=123, summary="公开任务摘要：" + role
            )
            notify_progress(
                self, session, state="receiving", characters=456, summary="公开任务摘要：" + role
            )
            return await super().requirements_prompt(session, role, payload, schema, instruction)

    fake = Progress()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        rid = submit(client, create(client))
        run = wait(client, rid)
        assert run["status"] == "completed", run
        assert not fake.requirements_progress_handlers
        progress = [event for event in run["events"] if event["kind"] == "progress"]
        specialist_summaries = [
            event
            for event in progress
            if event["stage"].startswith("analysis/")
            and event["summary"].startswith("公开任务摘要：")
        ]
        assert {event["role"] for event in specialist_summaries} == {
            "requirements-function",
            "requirements-mode",
            "requirements-performance",
            "requirements-protection",
            "requirements-measurement",
        }
        for role in {event["role"] for event in specialist_summaries}:
            assert len([event for event in specialist_summaries if event["role"] == role]) == 1
        engine = client.app.state.requirements
        checkpoints = engine.store.get(rid, kind="run")["data"]["checkpoints"]
        key = next(iter(checkpoints))
        update_activity(
            engine,
            rid,
            key,
            checkpoints[key]["session_id"],
            {"state": "receiving", "summary": "late callback"},
        )
        assert client.get(PREFIX + "/runs/" + rid).json()["events"] == run["events"]
