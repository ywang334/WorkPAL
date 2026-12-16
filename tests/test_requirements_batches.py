from collections import defaultdict

import pytest

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.opencode import (
    REQUIREMENTS_CONTEXT_BYTES,
    requirements_context_bytes,
    requirements_prompt_content,
)
from packages.adapters.requirements_batches import evidence_rows, merge_batch_reports
from packages.adapters.requirements_transport import flat_schema
from packages.contracts.common import uid
from packages.contracts.requirements import CardAuditStage
from packages.domain.core import DomainError
from packages.workpal import configuration
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.test_api import headers
from tests.test_requirements_workflow import PREFIX, create, generate

INPUT_CHARS = configuration()["engineering"]["analysis_characters"]

class BudgetedFake(FakeClient):
    def __init__(self):
        super().__init__()
        self.interrupted = False
        self.queries = []

    async def requirements_prompt(self, session, role, payload, schema, instruction):
        size = requirements_context_bytes(requirements_prompt_content(payload, schema, instruction))
        assert size <= REQUIREMENTS_CONTEXT_BYTES
        result = await super().requirements_prompt(session, role, payload, schema, instruction)
        if role == "requirements-source" and payload.get("evidence_batch", {}).get("index") == 2 and not self.interrupted:
            self.interrupted = True
            raise DomainError("RESULT_UNKNOWN")
        return result

    async def recover(self, session, *args, **kwargs):
        self.queries.append(session)
        return await super().recover(session, *args, **kwargs)


def upload(client, task, text):
    response = client.post(
        PREFIX + f"/tasks/{task}/sources",
        files={"files": ("长资料.txt", text.encode())},
        headers=headers(client, uid()),
    )
    assert response.status_code == 200, response.text
    return response.json()["items"][0]["source_id"]


def test_long_document_all_rounds_keep_all_evidence_and_recover_original_batch(tmp_path,monkeypatch):
    monkeypatch.setattr("apps.orchestrator.requirements.REQUIREMENTS_CONTEXT_BYTES",64000)
    fake = BudgetedFake()
    with TestClient(create_app(
        Settings(state_dir=tmp_path), client_factory=lambda _: fake, worker_enabled=False
    )) as client:
        task = create(client)
        # Similar size and short-line count to the document blocked by the old cap.
        text = "\n".join(f"第{index}项：" + "运行参数与异常后恢复条件待项目批准资料确认。" * 4 for index in range(473))
        text = text[:37204] + "末尾控制恢复要求必须保留。"
        source = upload(client, task, text)
        run_id = generate(client, task, source_ids=[source], current_information="")
        engine = client.app.state.requirements
        client.portal.call(engine.process, run_id)
        run = engine.run(run_id)
        assert run.status == "result_unknown", run
        calls_before = list(fake.calls)
        assert len(calls_before) == 2
        response = client.post(
            PREFIX + f"/runs/{run_id}/recover", json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202, response.text
        client.portal.call(engine.process, run_id)
        run = engine.run(run_id)
        assert run.status == "completed", run
        assert len(fake.queries) == 1
        assert fake.calls[:2] == calls_before
        assert run.completed_stages == run.total_stages == len(fake.calls) + 1
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run.version_id}").json()
        result = version["result"]
        assert len(result["round_records"]) == 3
        expected = {item["evidence_id"] for item in result["evidence_records"]}
        assert "末尾控制恢复要求必须保留。" in "".join(e["excerpt"] for e in result["evidence_records"])
        coverage = defaultdict(set)
        batches = defaultdict(int)
        for role, payload in fake.calls:
            key = (role, payload.get("round"))
            coverage[key].update(row[meta["columns"].index("evidence_id")] for meta, row in evidence_rows(payload))
            batches[key] += 1
        assert len(coverage) == 22
        for (role, round_no), ids in coverage.items():
            if role in {"requirements-source", "requirements-control", "requirements-auditor"} or round_no == 1:
                assert ids == expected
                assert batches[(role, round_no)] > 1
            else:
                assert ids and ids <= expected
        assert any("review_scope" in payload for _, payload in fake.calls)
        assert client.get(version["artifact"]["download_url"]).status_code == 200


@pytest.mark.parametrize("characters,expected_status", [(INPUT_CHARS, 202), (INPUT_CHARS + 1, 422)])
def test_total_character_boundary_and_api_limits(tmp_path, characters, expected_status):
    with TestClient(create_app(
        Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False
    )) as client:
        task = create(client)
        assert client.get(PREFIX + f"/tasks/{task}").json()["analysis_characters_limit"] == INPUT_CHARS
        source = upload(client, task, "控" * characters)
        response = client.post(
            PREFIX + f"/tasks/{task}/runs",
            json={"schema_version": "1.0", "source_ids": [source]},
            headers=headers(client, uid()),
        )
        assert response.status_code == expected_status, response.text
        if expected_status == 422:
            assert response.json()["error"]["code"] == "CONTEXT_BUDGET"
            assert f"{INPUT_CHARS:,}" in response.json()["error"]["message"]


def test_new_entity_ids_are_distinct_for_each_evidence_batch():
    schemas = [flat_schema({
        "analysis_transport": "flat-analysis-v4", "category": "R1", "round": 1,
        "evidence_batch": {"index": index},
    }) for index in (1, 2)]
    for field in ("requirement_id", "scenario_id", "equipment1_id", "issue1_id"):
        first, second = (set(schema["properties"][field]["enum"]) - {""} for schema in schemas)
        assert first and second and first.isdisjoint(second)


def test_audit_batch_failure_cannot_be_overridden_by_later_pass():
    def report(verdict):
        return CardAuditStage(
            schema_version="1.0", summary=verdict, verdict=verdict, issues=[],
            checks=[{"name": str(index), "text": verdict} for index in range(5)],
        )
    audit = merge_batch_reports(CardAuditStage, [report("fail"), report("pass")])
    assert audit.verdict == "fail"
    assert all("fail" in check.text and "pass" in check.text for check in audit.checks)
