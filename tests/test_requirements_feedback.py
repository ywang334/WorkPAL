import json
import os
from pathlib import Path

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.requirements_catalog import compile_catalog, source_tables
from packages.adapters.requirements_validate import coverage_checks, validate_card
from packages.contracts.requirements import ControlRequirements
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.test_api import headers
from tests.test_requirements_workflow import PREFIX, create, generate, wait

SOURCE = Path(os.environ.get("WORKPAL_TEST_FIXTURES", ".")) / "AP1000主给水系统测控资料_完整版.md"


def upload(client, task, approval="unknown"):
    response = client.post(
        PREFIX + f"/tasks/{task}/sources",
        files={"files": (SOURCE.name, SOURCE.read_bytes(), "text/markdown")},
        data={"metadata": json.dumps({"schema_version": "1.0", "approval": approval})},
        headers=headers(client),
    )
    assert response.status_code == 200, response.text
    return response.json()["items"][0]["source_id"]


def test_confirmed_source_is_compiled_and_independently_reviewed_to_clean_pass(tmp_path):
    fake = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        source = upload(client, task, "approved_design")
        run = wait(
            client, generate(client, task, workflow_version="parallel-v2", source_ids=[source])
        )
        assert run["status"] == "completed", run
        assert not run["incomplete_stages"]
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        result = ControlRequirements.model_validate(version["result"])
        assert (
            result.audit.verdict == "pass" and result.version.delivery_state == "candidate_baseline"
        )
        assert not validate_card(result) and not coverage_checks(result)
        assert len(result.control_functions) == 17 and len(result.protection_requirements) == 12
        assert len(result.operating_modes) == 30 and len(result.actuators) == 9
        assert result.module.design_baseline == "SIM-MFW-BL-02"
        assert all(value.approved for req in result.protection_requirements for value in req.values)
        assert all(
            call[1].get("review_only")
            for call in fake.calls
            if call[0]
            in {
                "requirements-function",
                "requirements-mode",
                "requirements-performance",
                "requirements-protection",
                "requirements-measurement",
            }
        )
        assert any(call[0] == "requirements-auditor" for call in fake.calls)
        rerun = wait(client, generate(client, task, workflow_version="parallel-v2", operation="audit", version_id=version["version_id"], current_information=""))
        assert rerun["status"] == "completed" and rerun["audit"]["verdict"] == "pass"
        assert client.get(PREFIX + f"/tasks/{task}/versions/{version['version_id']}").json()["result"] == version["result"]
        before_calls = len(fake.calls)
        fake.ready = False
        reused = wait(client, generate(client, task, review_mode="basic", baseline={"kind":"generated_card", "task_id":task, "version_id":version["version_id"]}, current_information=""))
        assert reused["status"] == "completed" and len(fake.calls) == before_calls
        fast = client.get(PREFIX + f"/tasks/{task}/versions/{reused['version_id']}").json()
        assert fast["result"]["review_mode"] == "basic" and fast["result"]["audit"]["verdict"] == "pass"
        assert fast["version_id"] != version["version_id"]


def test_advice_draft_and_explicit_confirmation_create_new_pass_version(tmp_path):
    fake = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        source = upload(client, task)
        before = wait(
            client, generate(client, task, workflow_version="parallel-v2", source_ids=[source])
        )
        assert before["status"] == "completed", before
        version = client.get(PREFIX + f"/tasks/{task}/versions/{before['version_id']}").json()
        assert version["result"]["audit"]["verdict"] == "fail"
        url = PREFIX + f"/tasks/{task}/versions/{before['version_id']}"
        advice = client.get(url + "/advice").json()
        assert advice["items"]
        assert any(item["kind"] == "system" for item in advice["items"])
        entries = [
            {
                "issue_id": item["issue_id"],
                "text": item["options"][0]["content"],
                "evidence_ids": item["options"][0]["evidence_ids"],
            }
            for item in advice["items"]
        ]
        body = {
            "schema_version": "1.0",
            "version_id": before["version_id"],
            "entries": entries,
            "approved_source_ids": [source],
            "confirm_design_inputs": False,
        }
        saved = client.put(url + "/feedback", json=body, headers=headers(client))
        assert saved.status_code == 200, saved.text
        assert client.get(url + "/advice").json()["draft"]["entries"] == entries
        rejected = client.post(url + "/refine", json=body, headers=headers(client))
        assert rejected.status_code == 422
        body["confirm_design_inputs"] = True
        response = client.post(url + "/refine", json=body, headers=headers(client))
        assert response.status_code == 202, response.text
        final = wait(client, response.json()["run_id"])
        assert final["status"] == "completed", final
        new = client.get(PREFIX + f"/tasks/{task}/versions/{final['version_id']}").json()
        assert new["number"] > version["number"] and new["version_id"] != version["version_id"]
        assert new["result"]["audit"]["verdict"] == "pass", new["result"]["audit"]
        assert all(
            item["status"] in {"resolved", "not_applicable"} for item in new["result"]["issues"]
        )
        evidence = {item["evidence_id"]: item for item in new["result"]["evidence_records"]}
        for issue in new["result"]["issues"]:
            assert "须经本次独立审核" not in issue["closure_reason"]
            if issue["severity"] == "critical" and issue["status"] == "resolved":
                assert any(not evidence[key]["excerpt"].startswith("#") for key in issue["closure_evidence_ids"])
        assert client.get(url).json()["result"] == version["result"]
        original = client.get(PREFIX + f"/tasks/{task}").json()["sources"]
        assert (
            next(item for item in original if item["source_id"] == source)["approval"] == "unknown"
        )
        assert any(
            item["approval"] == "approved_design" and item["name"] == "项目设计输入确认.md"
            for item in original
        )


def test_table_header_alignment_is_lossless_and_unconfirmed_numbers_cannot_compile(tmp_path):
    from packages.adapters.requirements_extract import extract_source
    from packages.contracts.requirements import EvidenceRecord
    from tests.test_requirements_validation import sample

    text = (
        SOURCE.read_text()
        .replace("| 执行设备 | 项目位号 | 确定动作", "| 执行设备 | 确定动作")
        .replace(
            "| --- | --- | --- | --- | --- | --- |\n| AC-01",
            "| --- | --- | --- | --- | --- |\n| AC-01",
        )
    )
    p = tmp_path / "old-header.md"
    p.write_text(text)
    records, _, _ = extract_source(p, "header", p.name)
    evidence = [
        EvidenceRecord(
            evidence_id="EV-" + r.record_id[4:],
            record_id=r.record_id,
            source_file=r.source_file,
            document_title=r.source_file,
            revision="",
            locator_type=r.locator_type,
            locator=r.locator,
            excerpt=r.text,
            source_type=r.source_type,
            evidence_status="reference_only",
        )
        for r in records
    ]
    rows = source_tables(evidence)
    assert rows["AC-03"]["fields"]["项目位号"] == "SIM-MFCV-A/B"
    assert rows["AC-03"]["evidence"].excerpt in text
    result = sample()
    result.evidence_records = evidence
    assert compile_catalog(result) is False


def test_basic_review_keeps_missing_protection_as_a_blocker_without_model_reaudit(tmp_path):
    fake = FakeClient()
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)) as client:
        task = create(client)
        run = wait(client, generate(client, task, review_mode="basic"))
        assert run["status"] == "completed", run
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        assert version["result"]["review_mode"] == "basic"
        assert version["result"]["audit"]["verdict"] == "fail"
        assert any(issue["severity"] == "critical" and issue["status"] in {"open", "unresolved"} for issue in version["result"]["issues"])
        assert not any(role == "requirements-auditor" for role, _ in fake.calls)


def test_advice_edit_is_persisted_and_used_in_the_recompiled_card(tmp_path):
    from packages.contracts.common import uid

    fake = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        source = upload(client, task)
        first = wait(
            client, generate(client, task, workflow_version="parallel-v2", source_ids=[source])
        )
        url = PREFIX + f"/tasks/{task}/versions/{first['version_id']}"
        advice = client.get(url + "/advice").json()
        entries = [
            {
                "issue_id": item["issue_id"],
                "text": item["options"][0]["content"],
                "evidence_ids": item["options"][0]["evidence_ids"],
            }
            for item in advice["items"]
        ]
        entries[0]["text"] = "补充记录要求：每次恢复授权必须记录操作员、时间戳及恢复原因。"
        entries[0]["evidence_ids"] = []
        prior = ControlRequirements.model_validate(client.get(url).json()["result"])
        metric = source_tables(prior.evidence_records)["PF-06"]
        fields = dict(metric["fields"])
        fields["动态要求"] = fields["动态要求"].replace("10 %FS/s", "8 %FS/s")
        entries[1]["text"] = "\n".join(label + "：" + value for label, value in fields.items())
        entries[1]["evidence_ids"] = [metric["evidence"].evidence_id]
        body = {
            "schema_version": "1.0",
            "version_id": first["version_id"],
            "entries": entries,
            "approved_source_ids": [source],
            "confirm_design_inputs": True,
        }
        key = uid()
        response = client.post(url + "/refine", json=body, headers=headers(client, key))
        assert response.status_code == 202, response.text
        again = client.post(url + "/refine", json=body, headers=headers(client, key))
        assert again.status_code == 202 and again.json()["run_id"] == response.json()["run_id"]
        final = wait(client, response.json()["run_id"])
        assert final["status"] == "completed", final
        new = client.get(PREFIX + f"/tasks/{task}/versions/{final['version_id']}").json()
        assert entries[0]["text"] in json.dumps(new["result"], ensure_ascii=False)
        revised = next(item for item in new["result"]["performance_metrics"] if item["id"] == "R3-PF-06")
        assert any(value["value"] == 8 and value["unit"] == "%FS/s" for value in revised["values"])
        assert prior.performance_metrics != ControlRequirements.model_validate(new["result"]).performance_metrics
        assert (
            client.get(url + "/advice").json()["draft"]["entries"][0]["text"] == entries[0]["text"]
        )
        assert client.post(url + "/refine", json=body, headers=headers(client)).status_code == 409


def test_advice_rejects_foreign_issues_sources_and_unfilled_template(tmp_path):
    fake = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        first = wait(client, generate(client, task, workflow_version="parallel-v2"))
        url = PREFIX + f"/tasks/{task}/versions/{first['version_id']}"
        other = create(client, "another-project")
        foreign = upload(client, other)
        body = {
            "schema_version": "1.0",
            "version_id": first["version_id"],
            "entries": [{"issue_id": "ISS-NOT-IN-VERSION", "text": "custom", "evidence_ids": []}],
        }
        assert client.put(url + "/feedback", json=body, headers=headers(client)).status_code == 422
        body.update(entries=[], approved_source_ids=[foreign], confirm_design_inputs=True)
        assert client.post(url + "/refine", json=body, headers=headers(client)).status_code == 404
        advice = client.get(url + "/advice").json()
        body.update(
            entries=[
                {
                    "issue_id": advice["items"][0]["issue_id"],
                    "text": "对象：\n参数：\n依据：",
                    "evidence_ids": [],
                }
            ],
            approved_source_ids=[],
            confirm_design_inputs=False,
        )
        assert client.post(url + "/refine", json=body, headers=headers(client)).status_code == 422

        approved = upload(client, task, "approved_design")
        changed = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": ("补充资料.md", SOURCE.read_bytes().replace(b"10 %FS/s", b"8 %FS/s"), "text/markdown")},
            headers=headers(client, "conflicting-source"),
        )
        assert changed.status_code == 200, changed.text
        body.update(entries=[], approved_source_ids=[approved, changed.json()["items"][0]["source_id"]], confirm_design_inputs=True)
        conflict = client.post(url + "/refine", json=body, headers=headers(client))
        assert conflict.status_code == 422 and conflict.json()["error"]["code"] == "SOURCE_CONFLICT"


def test_registered_catalog_preserves_rate_units_and_exact_configuration_objects(tmp_path):
    from packages.adapters.requirements_extract import extract_source
    from packages.contracts.requirements import EvidenceRecord
    from tests.test_requirements_validation import sample

    records, _, _ = extract_source(SOURCE, "complete", SOURCE.name)
    result = sample()
    result.evidence_records = [
        EvidenceRecord(
            evidence_id="EV-" + row.record_id[4:], record_id=row.record_id,
            source_file=row.source_file, document_title=row.source_file, revision="",
            locator_type=row.locator_type, locator=row.locator, excerpt=row.text,
            source_type="approved_design", evidence_status="direct",
        )
        for row in records
    ]
    assert compile_catalog(result)
    rate = next(item for item in result.performance_metrics if item.id == "R3-PF-06")
    assert {(value.value, value.unit) for value in rate.values} >= {(10, "%FS/s"), (6, "%FS/s")}
    config = next(item for item in result.measurement_requirements if item.id == "R5-MS-17")
    assert config.measurement_ids == ["MS-17"] and config.actuator_ids == []
    assert not coverage_checks(result)

    # The full fixture must fit real audit requests, and every source record
    # and full object must still be visited after index compaction.
    from apps.orchestrator.requirements import RequirementsEngine
    from apps.orchestrator.requirements_parallel import partition_jobs
    from packages.adapters.opencode import requirements_context_bytes
    from packages.adapters.requirements_harness import audit_page, audit_units
    from packages.adapters.requirements_json import json_request
    from packages.contracts.requirements import CardAuditStage

    payload = {"result": RequirementsEngine.audit_payload(result, {}), "grounded_audit": "source-object-review-v2"}
    units = audit_units(payload)
    positions = {id(unit): index for index, unit in enumerate(units)}
    pages = partition_jobs(
        lambda rows, index: audit_page(
            payload, units, positions[id(rows[0])], positions[id(rows[-1])] + 1, index
        ), units, CardAuditStage, "independent review",
    )
    assert pages[-1]["audit_scope"]["last_unit"] == len(units)
    assert sum(page["audit_scope"]["last_unit"] - page["audit_scope"]["first_unit"] + 1 for page in pages) == len(units)
    assert all(requirements_context_bytes(json_request(page, CardAuditStage, "independent review")) <= 56000 for page in pages)
    assert next(item for page in pages for item in page["result"].get("performance_metrics", []) if item["id"] == rate.id) == rate.model_dump(mode="json", exclude_defaults=True)
    from packages.adapters.requirements_batches import evidence_rows

    visited = {
        row[metadata["columns"].index("evidence_id")]
        for page in pages for metadata, row in evidence_rows(page)
    }
    assert visited == {item.evidence_id for item in result.evidence_records}
    passive = next(item for item in result.protection_requirements if item.id == "R4-PT-09")
    linked_page = next(page for page in pages if any(
        item["id"] == passive.id for item in page["result"].get("protection_requirements", [])
    ))
    assert set(passive.actuator_ids) <= {item["id"] for item in linked_page["result"]["actuators"]}
    assert any("被动" in item["purpose"] for item in linked_page["result"]["actuators"])


def test_audit_keeps_current_and_referenced_history_without_mutating_the_card():
    import copy

    from packages.adapters.requirements_harness import current_design_payload

    payload = {"result": {
        "control_functions": [{"id": "R1-1", "evidence_ids": ["EV-history"]}],
        "issues": [{"id": "ISS-old", "status": "resolved", "evidence_ids": ["EV-closed"], "closure_evidence_ids": ["EV-current"]}],
        "evidence_records": [{
            "source_file": "source.md", "columns": ["evidence_id", "record_id", "excerpt"],
            "rows": [["EV-current", "SRC-current", "当前设计内容"],
                     ["EV-history", "SRC-history", "引用的原始依据"],
                     ["EV-unused", "SRC-unused", "未引用的旧归档内容"],
                     ["EV-closed", "SRC-closed", "旧版形成缺口时的内容"]],
        }],
    }}
    original = copy.deepcopy(payload)
    selected = current_design_payload(payload, {"SRC-current"})
    assert selected["result"]["evidence_records"][0]["rows"] == original["result"]["evidence_records"][0]["rows"][:2]
    assert selected["historical_context"]["evidence_records"][0]["rows"] == original["result"]["evidence_records"][0]["rows"][-1:]
    assert selected["result"]["issues"] == []
    assert {**selected["historical_context"]["original_reports"][0], **selected["result"]["issue_resolutions"][0]} == original["result"]["issues"][0]
    assert payload == original


def test_audit_rejects_invented_quotes_and_keeps_a_grounded_failure():
    import pytest

    from apps.orchestrator.requirements_parallel import check_stage
    from packages.contracts.requirements import CardAuditStage
    from tests.test_requirements_validation import sample

    result = sample()
    stage = result.audit.model_copy(deep=True)
    issue = result.issues[0].model_copy(deep=True)
    issue.requirement_ids = ["R1-1"]
    issue.evidence_ids = ["EV-actual"]
    issue.status = "unresolved"
    issue.description = "退出条件缺少复归判据。【原文：动作完成后退出，恢复条件待项目确认】"
    stage.issues = [issue]
    stage.verdict = "fail"
    payload = {
        "grounded_audit": "source-object-review-v2",
        "result": {
            "control_functions": [{"id": "R1-1"}],
            "evidence_records": [{"columns": ["evidence_id", "excerpt"], "rows": [
                ["EV-actual", "动作完成后退出，恢复条件待项目确认。"]
            ]}],
        },
    }
    check_stage(stage, payload, CardAuditStage)
    assert stage.verdict == "fail" and stage.issues == [issue]
    payload["result"]["issues"] = [{"id": "ISS-old", "closure_reason": "须经本次独立审核后才能关闭"}]
    issue.description = "ISS-old的状态与关闭前提矛盾。【原文：须经本次独立审核后才能关闭】"
    check_stage(stage, payload, CardAuditStage)
    assert stage.verdict == "fail"
    issue.description = "【原文：实际上原资料没有写过这一段】"
    with pytest.raises(ValueError, match="逐字引文"):
        check_stage(stage, payload, CardAuditStage)
    issue.description = "未在当前片找到其他专业的全部内容。"
    with pytest.raises(ValueError, match="逐字引文"):
        check_stage(stage, payload, CardAuditStage)
    issue.description = "【原文：动作完成后退出，恢复条件待项目确认】"
    with pytest.raises(ValueError, match="不构成审核问题"):
        check_stage(stage, payload, CardAuditStage)

    payload["audit_scope"] = {"source_only": True}
    payload["result"]["control_functions"] = []
    issue.requirement_ids = []
    payload["result"]["evidence_records"][0]["rows"] = [
        ["EV-actual", "SG水位峰值限值规定为5 %FS。"],
        ["EV-other", "SG水位峰值限值规定为6 %FS。"],
    ]
    issue.description = "缺少其他分片的完整指标字段。【原文：SG水位峰值限值规定为5 %FS】"
    with pytest.raises(ValueError, match="仅含来源记录"):
        check_stage(stage, payload, CardAuditStage)
    issue.evidence_ids = ["EV-actual", "EV-other"]
    issue.description = "同一变量给出两个限值，存在实际冲突。【原文：SG水位峰值限值规定为5 %FS】【原文：SG水位峰值限值规定为6 %FS】"
    check_stage(stage, payload, CardAuditStage)
    assert stage.verdict == "fail"
