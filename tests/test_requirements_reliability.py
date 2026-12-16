import time

import pytest

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.opencode import OpenCodeClient
from packages.contracts.common import uid
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.test_api import headers
from tests.test_requirements_workflow import PREFIX, create, generate, wait


class Uncertain(FakeClient):
    def __init__(self):
        super().__init__()
        self.uncertain = True
        self.queries = []

    async def requirements_prompt(self, *args):
        result = await super().requirements_prompt(*args)
        if self.uncertain:
            self.uncertain = False
            raise DomainError("RESULT_UNKNOWN")
        return result

    async def recover(self, session, *args, **kwargs):
        self.queries.append(session)
        return await super().recover(session, *args, **kwargs)


def test_new_run_is_rejected_when_model_is_not_ready(tmp_path):
    fake = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        fake.ready = False
        response = client.post(
            PREFIX + f"/tasks/{task}/runs",
            json={
                "schema_version": "1.0",
                "baseline": None,
                "current_information": "模型尚未就绪的新任务",
            },
            headers=headers(client, uid()),
        )
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "DEPENDENCY_NOT_READY"
        assert not fake.calls


def test_uncertain_only_queries_original_and_reuses_completed_checkpoints(tmp_path):
    fake = Uncertain()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run_id = generate(client, task)
        run = wait(client, run_id)
        assert run["status"] == "result_unknown"
        assert len(fake.calls) == 1
        resumed = client.post(
            PREFIX + f"/runs/{run_id}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert resumed.status_code == 202
        run = wait(client, run_id)
        assert run["status"] == "completed", run
        assert len(fake.calls) == 22 and len(fake.queries) == 1
        assert fake.queries[0] == "ses_0"


def test_cancel_stops_publication_and_restart_does_not_repost(tmp_path):
    fake = FakeClient(delay=10)
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run_id = generate(client, task)
        for _ in range(100):
            if fake.calls:
                break
            time.sleep(0.01)
        cancelled = client.post(
            PREFIX + f"/runs/{run_id}/cancel",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert cancelled.status_code == 200
        assert wait(client, run_id)["status"] == "cancelled"
        assert client.get(PREFIX + f"/tasks/{task}/versions").json()["items"] == []
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    ) as client:
        assert client.get(PREFIX + f"/runs/{run_id}").json()["status"] == "cancelled"
        assert client.app.state.client.calls == []


def test_owner_isolation_csrf_and_idempotent_generation(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient)
    with TestClient(app) as client:
        task = create(client)
        assert (
            client.post(
                PREFIX + "/tasks", json={"schema_version": "1.0", "module_name": "bad"}
            ).status_code
            == 403
        )
        uploaded = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": ("source.txt", b"reference only")},
            headers=headers(client, uid()),
        ).json()["items"][0]
        body = {"schema_version": "1.0", "source_ids": [uploaded["source_id"]]}
        h = headers(client, uid())
        first = client.post(PREFIX + f"/tasks/{task}/runs", json=body, headers=h)
        assert first.status_code == 202
        assert (
            client.post(PREFIX + f"/tasks/{task}/runs", json=body, headers=h).json()["run_id"]
            == first.json()["run_id"]
        )
        run = wait(client, first.json()["run_id"])
        assert run["status"] == "completed", run
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        changed = client.patch(
            PREFIX + f"/tasks/{task}/sources/{uploaded['source_id']}",
            json={"schema_version": "1.0", "approval": "approved_design"},
            headers=headers(client, uid()),
        )
        assert changed.status_code == 409
        platform = app.state.platform
        platform.create_user("second-user", "第二账号", "second-user-password")
        token, _, _ = platform.login("second-user", "second-user-password")
        client.cookies.set("office_session", token)
        assert client.get(PREFIX + "/tasks").json()["items"] == []
        paths = [
            f"/tasks/{task}",
            f"/runs/{run['run_id']}",
            f"/tasks/{task}/versions",
            f"/tasks/{task}/versions/{run['version_id']}",
            f"/tasks/{task}/versions/{run['version_id']}/diff",
            f"/tasks/{task}/sources/{uploaded['source_id']}/download",
        ]
        for path in paths:
            assert client.get(PREFIX + path).status_code == 404, path
        assert client.get(version["artifact"]["download_url"]).status_code == 404
        own = create(client)
        bad = client.post(
            PREFIX + f"/tasks/{own}/runs",
            json={
                "schema_version": "1.0",
                "baseline": {
                    "kind": "generated_card",
                    "task_id": task,
                    "version_id": run["version_id"],
                },
            },
            headers=headers(client, uid()),
        )
        assert bad.status_code == 404
        client.cookies.clear()
        assert client.get(PREFIX + "/tasks").status_code == 401


class InvalidOnce(FakeClient):
    async def requirements_prompt(self, *args):
        result = await super().requirements_prompt(*args)
        if len(self.calls) == 1:
            raise DomainError("AGENT_OUTPUT_INVALID", "明确结束的格式错误", 503)
        return result


def test_only_completed_invalid_output_has_one_persisted_format_repair(tmp_path):
    fake = InvalidOnce()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run_id = generate(client, task)
        run = wait(client, run_id)
        assert run["status"] == "completed", run
        assert len(fake.calls) == 23
        checkpoints = client.app.state.requirements.store.get(run_id, client.user_id, "run")[
            "data"
        ]["checkpoints"]
        assert checkpoints["source"]["format_repair_count"] == 1
        assert checkpoints["source"]["prior_attempts"] == ["ses_0"]
        assert checkpoints["source"]["session_id"] == "ses_1"
        assert "format_feedback" in fake.calls[1][1]


def test_missing_scenario_exit_is_repaired_with_flat_feedback_and_preserved_output(tmp_path):
    class MissingExitOnce(FakeClient):
        invalid = None

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            result = await super().requirements_prompt(session, role, payload, schema, instruction)
            if role == "requirements-function" and self.invalid is None:
                self.invalid = {
                    "schema_version": "1.0", "transport_version": payload["analysis_transport"],
                    "summary": "整理启动工况，退出条件待资料确认",
                    "scenario_id": "SC-R1-01", "scenario_name": "启动工况", "scenario_lifecycle": "启动",
                    "scenario_entry_conditions": "依据启动规程确认", "scenario_objectives": "建立给水",
                    "scenario_actuator_ids": "", "scenario_response": "依据规程响应",
                    "scenario_recovery": "依据恢复规程确认", "scenario_evidence_ids": "",
                    "scenario_issue_ids": "",
                }
                transport = OpenCodeClient.__new__(OpenCodeClient)
                return await transport.extract_result({"info": {
                    "role": "assistant", "sessionID": session, "parentID": transport.message_id(session),
                    "agent": role, "time": {"completed": 1}, "finish": "stop", "structured": self.invalid,
                }}, session, schema, role)
            if role == "requirements-function" and payload["round"] == 1:
                assert "scenario_exit_conditions: missing" in payload["format_feedback"]
                assert payload["previous_invalid_output"] == self.invalid
            return result

    fake = MissingExitOnce()
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake, worker_enabled=False)) as client:
        run_id = generate(client, create(client))
        engine = client.app.state.requirements
        frozen = engine.store.get(run_id, client.user_id, "run")
        frozen["data"]["context"]["analysis_transport"] = "flat-analysis-v5"
        frozen["data"]["context"].pop("harness_version", None)
        engine.store.put(run_id, client.user_id, frozen["task_id"], "run", frozen["data"], "queued")
        client.portal.call(engine.process, run_id)
        run = wait(client, run_id)
        assert run["status"] == "completed", run
        assert run["completed_stages"] == run["total_stages"] == 23
        assert len(fake.calls) == 23
        row = client.app.state.requirements.store.get(run["run_id"], client.user_id, "run")
        assert row["data"]["context"]["analysis_transport"] == "flat-analysis-v5"
        cp = row["data"]["checkpoints"]["r1/R1"]
        assert cp["format_repair_count"] == 1
        assert len(cp["prior_attempts"]) == 1
        assert cp["state"] == "completed"


def test_large_invalid_output_does_not_overflow_repair_context_or_drop_evidence(tmp_path,monkeypatch):
    monkeypatch.setattr("apps.orchestrator.requirements.REQUIREMENTS_CONTEXT_BYTES",64000)
    from packages.adapters.opencode import requirements_context_bytes, requirements_prompt_content
    from packages.contracts.requirements import CardControlStage

    class LargeInvalidOnce(FakeClient):
        invalid = {"unstructured_note": "参数尚未确认" * 2200}

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            assert requirements_context_bytes(requirements_prompt_content(payload, schema, instruction)) <= 64000
            assert payload["evidence_text"] == "原文" * 8500
            result = await super().requirements_prompt(session, role, payload, schema, instruction)
            if len(self.calls) == 1:
                exc = DomainError("AGENT_OUTPUT_INVALID", "模型输出字段不完整", 503)
                exc.invalid_output = self.invalid
                raise exc
            assert "format_feedback" in payload
            assert "previous_invalid_output" not in payload
            return result

    fake = LargeInvalidOnce()
    with TestClient(create_app(
        Settings(state_dir=tmp_path), client_factory=lambda _: fake, worker_enabled=False
    )) as client:
        engine = client.app.state.requirements
        run_id = generate(client, create(client))
        client.portal.call(
            engine._stage, run_id, "r1/control", "requirements-control", CardControlStage,
            {"evidence_text": "原文" * 8500}, "整理完整原文",
        )
        cp = engine.store.get(run_id, client.user_id, "run")["data"]["checkpoints"]["r1/control"]
        assert cp["state"] == "completed"
        assert cp["invalid_output"] == fake.invalid
        assert len(fake.calls) == 2


def test_cancel_unknown_inactive_session_confirms_and_unblocks_task(tmp_path):
    fake = Uncertain()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run_id = generate(client, task)
        assert wait(client, run_id)["status"] == "result_unknown"
        response = client.post(
            PREFIX + f"/runs/{run_id}/cancel",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 200
        assert response.json()["status"] == "cancelled"
        assert len(fake.calls) == 1


class UncertainInSecondRound(Uncertain):
    async def requirements_prompt(self, *args):
        result = await FakeClient.requirements_prompt(self, *args)
        if len(self.calls) == 10:
            raise DomainError("RESULT_UNKNOWN")
        return result


def test_second_round_restart_uses_round_snapshot_and_original_unknown_session(tmp_path):
    fake = UncertainInSecondRound()
    config = Settings(state_dir=tmp_path)
    with TestClient(create_app(config, client_factory=lambda _: fake)) as client:
        task = create(client)
        run_id = generate(client, task)
        assert wait(client, run_id)["status"] == "result_unknown"
        saved = client.app.state.requirements.store.get(run_id, client.user_id, "run")["data"][
            "round_snapshot"
        ]
        assert saved["through_round"] == 1
        assert len(fake.calls) == 10
    with TestClient(create_app(config, client_factory=lambda _: fake)) as client:
        response = client.post(
            PREFIX + f"/runs/{run_id}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202
        run = wait(client, run_id)
        assert run["status"] == "completed", run
        assert len(fake.calls) == 22 and fake.queries == ["ses_9"]
        latest = client.app.state.requirements.store.get(run_id, client.user_id, "run")["data"][
            "round_snapshot"
        ]
        assert latest["through_round"] == 3
        assert latest["result"]["round_records"][0] == saved["result"]["round_records"][0]


class NoNewInformation(FakeClient):
    async def requirements_prompt(self, session, role, payload, schema, instruction):
        from packages.contracts.requirements import CardAnalysisStage

        if schema is CardAnalysisStage and payload["round"] > 1:
            self.calls.append((role, payload))
            result = CardAnalysisStage(
                schema_version="1.0",
                summary="本轮无新增资料，原条目与问题保持。",
                requirements=[],
                scenarios=[],
                equipment=[],
                issues=[],
            )
            self.sessions[session] = result
            return result
        return await super().requirements_prompt(session, role, payload, schema, instruction)


def test_empty_second_and_third_round_deltas_preserve_existing_card(tmp_path):
    fake = NoNewInformation()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run = wait(client, generate(client, task))
        assert run["status"] == "completed", run
        result = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()["result"]
        assert len(result["round_records"]) == 3
        assert [r["id"] for r in result["control_functions"]] == ["R1-001"]
        assert result["protection_requirements"][0]["values"][0]["value"] is None
        assert len(fake.calls) == 22


class NoExtractableRequirement(NoNewInformation):
    async def requirements_prompt(self, session, role, payload, schema, instruction):
        from packages.contracts.requirements import CardAnalysisStage

        if schema is CardAnalysisStage:
            self.calls.append((role, payload))
            result = CardAnalysisStage(
                schema_version="1.0",
                summary="资料不足，无法形成可验证条目。",
                requirements=[],
                scenarios=[],
                equipment=[],
                issues=[],
            )
            self.sessions[session] = result
            return result
        return await super().requirements_prompt(session, role, payload, schema, instruction)


def test_no_extractable_items_still_export_explicit_gaps_not_invented_requirements(tmp_path):
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=NoExtractableRequirement)
    ) as client:
        task = create(client)
        run = wait(client, generate(client, task))
        assert run["status"] == "completed", run
        result = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()["result"]
        assert result["audit"]["verdict"] == "fail"
        assert result["control_functions"][0]["id"] == "R1-GAP"
        assert result["protection_requirements"][0]["values"][0]["value"] is None
        assert any(
            i["id"] == "ISS-NO-CONTENT-R4" and i["severity"] == "critical" for i in result["issues"]
        )


class BrokenReferences(FakeClient):
    always_broken = False

    async def requirements_prompt(self, session, role, payload, schema, instruction):
        from packages.contracts.requirements import CardAnalysisStage

        result = await super().requirements_prompt(session, role, payload, schema, instruction)
        if (
            schema is CardAnalysisStage
            and role == "requirements-protection"
            and (not payload.get("structural_repair") or self.always_broken)
        ):
            result.requirements[0].actuator_ids = ["UNDEFINED-ACTUATOR"]
        return result


@pytest.mark.parametrize("legacy,stages", [(True,25),(False,24)])
def test_bounded_reference_correction_keeps_values_and_independent_audits(tmp_path,legacy,stages):
    fake = BrokenReferences()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake,worker_enabled=False)
    ) as client:
        task = create(client)
        run_id=generate(client,task)
        engine=client.app.state.requirements
        if legacy:
            row=engine.store.get(run_id,kind="run")
            row["data"]["context"].pop("harness_version")
            row["data"]["context"]["analysis_transport"]="flat-analysis-v5"
            engine.store.put(run_id,client.user_id,task,"run",row["data"],row["status"])
        client.portal.call(engine.process,run_id)
        run = wait(client,run_id)
        assert run["status"] == "completed", run
        assert run["completed_stages"] == run["total_stages"] == stages
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        assert len(version["result"]["round_records"]) == 3
        assert len(version["result"]["round_records"][-1]["prior_audits"]) == 1
        assert version["result"]["protection_requirements"][0]["values"][0]["value"] is None
        assert len(fake.calls) == stages-1
        assert client.get(version["artifact"]["download_url"]).status_code == 200


def test_unfixable_references_never_publish_invalid_word(tmp_path):
    fake = BrokenReferences()
    fake.always_broken = True
    original_prompt = fake.requirements_prompt

    async def direct_claim(*args):
        value = await original_prompt(*args)
        if hasattr(value, "requirements") and args[1] == "requirements-protection":
            value.requirements[0].evidence_status = "direct"
        return value

    fake.requirements_prompt = direct_claim
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run = wait(client, generate(client, task))
        assert run["status"] == "failed" and run["error_code"] == "REQUIREMENTS_INVALID"
        assert client.get(PREFIX + f"/tasks/{task}/versions").json()["items"] == []


def test_checkpoint_reuses_reference_sets_but_rejects_changed_facts(tmp_path):
    import pytest

    from packages.contracts.requirements import CardControlStage

    fake = FakeClient()
    with TestClient(
        create_app(
            Settings(state_dir=tmp_path), client_factory=lambda _: fake, worker_enabled=False
        )
    ) as client:
        task = create(client)
        run_id = generate(client, task)
        engine = client.app.state.requirements
        payload = {"evidence_ids": ["EV-a", "EV-b"], "description": "冻结事实"}
        args = (run_id, "r1/control", "requirements-control", CardControlStage)
        first = client.portal.call(engine.stage, *args, payload, "test")
        second = client.portal.call(
            engine.stage, *args, {**payload, "evidence_ids": ["EV-b", "EV-a"]}, "test"
        )
        assert first == second and len(fake.calls) == 1
        with pytest.raises(DomainError, match="指纹不一致"):
            client.portal.call(engine.stage, *args, {**payload, "description": "改变事实"}, "test")


def test_confirmed_cancel_wins_a_concurrent_runtime_error_and_late_checkpoint_write(tmp_path):
    import asyncio

    from packages.contracts.requirements import CardRun

    class CancelRace(FakeClient):
        def __init__(self):
            super().__init__()
            self.release = asyncio.Event()

        async def requirements_prompt(self, *args):
            await super().requirements_prompt(*args)
            await self.release.wait()
            raise DomainError("AGENT_RUNTIME_FAILED", "取消时模型也返回终止错误", 503)

        async def abort(self, session):
            self.release.set()
            await asyncio.sleep(0.05)
            return True

    fake = CancelRace()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run_id = generate(client, task)
        for _ in range(100):
            if fake.calls:
                break
            time.sleep(0.01)
        engine = client.app.state.requirements
        stale = engine.store.get(run_id, client.user_id, "run")
        cancelled = client.post(
            PREFIX + f"/runs/{run_id}/cancel",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        late = CardRun.model_validate(stale["data"]["public"])
        late.status, late.error_code = "failed", "AGENT_RUNTIME_FAILED"
        engine.save_run(stale, late)
        assert engine.run(run_id, client.user_id).status == "cancelled"
        assert client.get(PREFIX + f"/tasks/{task}/versions").json()["items"] == []


def test_persistent_format_errors_pause_after_three_known_completed_repairs(tmp_path):
    from packages.adapters.validation_repair import (
        truncated_output,
    )

    class BrokenFormat(FakeClient):

        async def requirements_prompt(self, *args):
            await super().requirements_prompt(*args)
            if len(self.calls) == 2:
                raise truncated_output({"parts": [{"type": "text", "text": "{"}]})
            raise DomainError("AGENT_OUTPUT_INVALID", "明确结束的无效 JSON", 503)

    fake = BrokenFormat()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run = wait(client, generate(client, task))
        assert run["status"] == "interrupted" and run["recoverable"]
        assert len(fake.calls) == 4
        cp = client.app.state.requirements.store.get(run["run_id"], client.user_id, "run")["data"][
            "checkpoints"
        ]["source"]
        assert cp["format_repair_count"] == 3 and len(cp["prior_attempts"]) == 3
        assert cp["last_response_truncated"] is False
        assert client.get(PREFIX + f"/tasks/{task}/versions").json()["items"] == []
