import asyncio
import io
import json
import time
from pathlib import Path

import pytest
from docx import Document

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from apps.orchestrator.requirements_document import (
    AUTHOR,
    AUTHOR_CHARACTERS,
    author_jobs,
    check_document_stage,
    source_groups,
)
from packages.adapters.requirements_json import json_request
from packages.adapters.requirements_validate import validate_card
from packages.contracts.requirements import ControlRequirements
from packages.contracts.requirements_document import (
    RequirementDocumentBlock,
    RequirementDocumentDraft,
    RequirementDocumentPlan,
    RequirementDocumentReview,
)
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.test_requirements_workflow import PREFIX, create, generate, wait


def test_document_pipeline_exports_full_content_and_preserves_sources_without_card_forms(tmp_path):
    fake = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client, "核电厂应急柴油发电机")
        information = "DG-01应在失去外电后启动，达到额定电压频率并经许可后合闸。故障未复归不得重新启动。\n尚未执行动态验证；启动时间限值待设计确认。"
        run = wait(
            client,
            generate(client, task, workflow_version="document-v3", current_information=information),
        )
        assert run["status"] == "completed", run
        version = client.get(f"{PREFIX}/tasks/{task}/versions/{run['version_id']}").json()
        result = ControlRequirements.model_validate(version["result"])
        assert validate_card(result) == []
        assert (
            result.document.coverage["source_records"]
            == result.document.coverage["referenced_records"]
        )
        data = client.get(version["artifact"]["download_url"]).content
        document = Document(io.BytesIO(data))
        text = "\n".join(p.text for p in document.paragraphs)
        assert "DG-01" in text and "故障未复归不得重新启动" in text
        assert "尚未执行动态验证" in text and "启动时间限值待设计确认" in text
        assert "卡片" not in text and "对象 / 变量" not in text
        path = tmp_path / "actual.docx"
        path.write_bytes(data)
        from packages.adapters.strategy_input import read_strategy_card

        strategy_input = read_strategy_card(path)
        assert any("DG-01" in r.text for r in strategy_input.requirements)
        for paragraph in document.paragraphs:
            if "DG-01" in paragraph.text:
                paragraph.text = paragraph.text.replace("DG-01", "DG-99")
        document.save(path)
        changed = read_strategy_card(path)
        assert any("DG-99" in r.text for r in changed.requirements)
        assert changed.sha256 != strategy_input.sha256
        assert len([p for p in fake.calls if p[0] == "requirements-auditor"]) == 2
        # Re-export must use stored semantic content, with no new inference.
        calls = len(fake.calls)
        from packages.contracts.common import uid
        from tests.test_api import headers

        response = client.post(
            f"{PREFIX}/tasks/{task}/versions/{run['version_id']}/exports",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 200 and len(fake.calls) == calls
        # Strict document generation with no new input can reuse saved content,
        # including while the model is unavailable.
        fake.ready = False
        reused = wait(
            client,
            generate(
                client,
                task,
                workflow_version="document-v3",
                current_information="",
                baseline={
                    "kind": "generated_card",
                    "task_id": task,
                    "version_id": run["version_id"],
                },
            ),
        )
        assert reused["status"] == "completed", reused
        assert len(fake.calls) == calls
        saved = client.get(f"{PREFIX}/tasks/{task}/versions/{reused['version_id']}").json()
        assert saved["result"]["document"] == result.document.model_dump(mode="json")

        # Explicit older clients must not export a stale narrative after editing
        # the legacy lists.
        import copy

        from packages.contracts.requirements import CardGenerate

        engine = client.app.state.requirements
        original = engine.store.get(run["run_id"], kind="run")
        context = copy.deepcopy(original["data"]["context"])
        context.update(base_result=result.model_dump(mode="json"), workflow_version="parallel-v2")
        copied = engine.run(run["run_id"]).model_copy(deep=True)
        copied.generation_mode = "improve"
        copied.request = CardGenerate(
            schema_version="1.0",
            workflow_version="parallel-v2",
            current_information="新增联锁",
            baseline={"kind": "generated_card", "task_id": task, "version_id": run["version_id"]},
        )
        legacy = engine.initial_result(copied, engine.task(task, client.user_id), context)
        assert legacy.document is None


def test_document_rejects_dropped_source_and_out_of_scope_citations():
    output = RequirementDocumentDraft(
        summary="结果",
        blocks=[RequirementDocumentBlock(kind="prose", text="仅一条", source_ids=[1])],
    )
    with pytest.raises(ValueError, match="尚未处理"):
        check_document_stage(
            output, {"sources": [{"id": 1}, {"id": 2}], "primary_source_ids": [1, 2]}
        )
    output.blocks[0].source_ids = [3]
    with pytest.raises(ValueError, match="未提供"):
        check_document_stage(output, {"sources": [{"id": 1}], "primary_source_ids": [1]})


def test_source_assignment_is_complete_and_authors_do_not_receive_other_parts():
    sources = [
        {
            "id": i,
            "locator": f"冷却系统；正文块{i}",
            "locator_type": "docx_heading",
            "file": "冷却.docx",
            "text": "水" * 1000,
        }
        for i in range(1, 13)
    ]
    groups = source_groups(sources)
    plan = RequirementDocumentPlan(
        summary="全量分配",
        title="闭式冷却",
        scope="换热器及冷却泵",
        shared_constraints=[],
        chapters=[
            {
                "key": "C01",
                "title": "冷却控制",
                "topic": "functions",
                "group_ids": [g["id"] for g in groups],
                "instruction": "控制冷却泵及温度",
            }
        ],
    )
    check_document_stage(plan, {"source_groups": groups})
    jobs = author_jobs(plan, groups)
    assert len(jobs) > 1
    assert [s["id"] for job in jobs for s in job["sources"]] == list(range(1, 13))
    assert all(sum(len(s["text"]) for s in job["sources"]) <= AUTHOR_CHARACTERS for job in jobs)
    assert not set(jobs[0]["primary_source_ids"]) & set(jobs[1]["primary_source_ids"])
    plan.chapters[0].group_ids.pop()
    with pytest.raises(ValueError, match="完整"):
        check_document_stage(plan, {"source_groups": groups})


def test_document_prompt_does_not_inherit_short_legacy_extraction_limits():
    request = json_request(
        {"document_protocol": "requirements-document-v1", "sources": [], "primary_source_ids": []},
        RequirementDocumentDraft,
        AUTHOR,
    )
    assert "每段说明尽量60字" not in request["system"]
    assert 'maxItems":2' not in request["parts"][0]["text"]
    assert all(enabled is False for enabled in request["tools"].values())


def test_planner_compacts_metadata_without_dropping_any_source_text():
    payload = {
        "document_protocol": "requirements-document-v1",
        "source_groups": [
            {
                "id": "G001",
                "heading": "温度控制",
                "file": "设计.docx",
                "sources": [
                    {
                        "id": 1,
                        "evidence_id": "EV-1",
                        "text": "阀门阈值为12.5%FS，尚未验证。",
                        "status": "reference_only",
                    },
                    {
                        "id": 2,
                        "evidence_id": "EV-2",
                        "text": "λ=0.7；保护保持独立，不得自动复归。",
                        "status": "direct",
                    },
                ],
            }
        ],
    }
    request = json_request(payload, RequirementDocumentPlan, "分配章节")
    sent = json.loads(request["parts"][0]["text"])["source_groups"][0]
    assert sent["text"] == "\n".join(s["text"] for s in payload["source_groups"][0]["sources"])
    assert sent["evidence_status"] == ["direct", "reference_only"]
    assert sent["id"] == "G001" and "sources" not in sent
    assert len(payload["source_groups"][0]["sources"]) == 2


def test_named_prohibition_is_retained_verbatim_in_its_source_part():
    from apps.orchestrator.requirements_document import retain_named_source_constraints

    sources = [
        {"id": 1, "text": "AA-P仅作模型输入，不得替代BB-P独立保护。"},
        {"id": 2, "text": "泵应按有效请求启动。"},
    ]
    jobs = [
        {"key": "C01-P01", "primary_source_ids": [1]},
        {"key": "C02-P01", "primary_source_ids": [2]},
    ]
    drafts = {
        j["key"]: RequirementDocumentDraft(
            summary="正文",
            blocks=[
                RequirementDocumentBlock(
                    kind="prose", text="独立保护使用BB-P。", source_ids=j["primary_source_ids"]
                )
            ],
        )
        for j in jobs
    }
    assert retain_named_source_constraints(jobs, drafts, sources) == 1
    assert drafts["C01-P01"].blocks[-1].text == sources[0]["text"]
    assert drafts["C01-P01"].blocks[-1].source_ids == [1]
    assert len(drafts["C02-P01"].blocks) == 1
    assert retain_named_source_constraints(jobs, drafts, sources) == 0


def test_cross_chapter_findings_reach_all_related_correction_jobs():
    from apps.orchestrator.requirements_document import correction_jobs, finding_affects
    from packages.contracts.requirements_document import RequirementDocumentFinding

    finding = RequirementDocumentFinding(
        part_key="C10-P01",
        block_index=0,
        severity="major",
        reason="计时在C12-P01的验证条款中也需要同步。",
        source_ids=[1],
        suggestion="统一计时起点",
        related_part_keys=["C12-P01"],
    )
    assert finding_affects(finding, {"key": "C10-P01", "chapter": {"key": "C10"}})
    assert finding_affects(finding, {"key": "C12-P01", "chapter": {"key": "C12"}})
    assert not finding_affects(finding, {"key": "C03-P01", "chapter": {"key": "C03"}})
    jobs = [{"key": key} for key in ("C10-P01", "C12-P01", "C03-P01")]
    # A correct reference is context, not a request to rewrite that section.
    assert correction_jobs(jobs, [finding]) == jobs[:1]
    peer_error = finding.model_copy(update={"part_key": "C12-P01"})
    assert correction_jobs(jobs, [finding, peer_error]) == jobs[:2]
    assert correction_jobs(jobs, [finding.model_copy(update={"severity": "minor"})]) == []


@pytest.mark.parametrize(
    "candidate,expected",
    [
        ("主给水与启动给水系统控制需求说明书章节规划", "主给水与启动给水系统控制需求说明书"),
        ("冷却系统控制需求说明书（章节规划）", "冷却系统控制需求说明书"),
        ("任务分工：应急供电系统控制需求说明书", "应急供电系统控制需求说明书"),
        ("章节规划", "辅助系统控制需求说明书"),
        ("主给水与启动给水系统测控需求说明书章节规划", "主给水与启动给水系统控制需求说明书"),
        ("Cooling system requirements specification", "Cooling system requirements specification"),
    ],
)
def test_document_title_is_a_deliverable_name(candidate, expected):
    from packages.adapters.requirements_document_names import document_title

    assert document_title(candidate, "辅助系统") == expected


def test_saved_document_plan_metadata_is_normalized_without_new_inference(tmp_path):
    class PlanningTitle(FakeClient):
        async def requirements_prompt(self, session, role, payload, schema, instruction):
            result = await super().requirements_prompt(session, role, payload, schema, instruction)
            if schema is RequirementDocumentPlan:
                result.title = "主给水与启动给水系统控制需求说明书章节规划"
                result.scope = "覆盖主给水与启动给水系统。不得替代独立保护。各章应形成完整正文。"
            return result

    fake = PlanningTitle()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run = wait(client, generate(client, task, workflow_version="document-v3"))
        assert run["status"] == "completed", run
        version = client.get(f"{PREFIX}/tasks/{task}/versions/{run['version_id']}").json()
        body = version["result"]["document"]
        assert body["title"] == "主给水与启动给水系统控制需求说明书"
        assert body["scope"] == "覆盖主给水与启动给水系统。不得替代独立保护。"
        doc = Document(io.BytesIO(client.get(version["artifact"]["download_url"]).content))
        assert doc.paragraphs[0].text == body["title"]
        assert "各章应形成" not in "\n".join(p.text for p in doc.paragraphs)

        # Old saved metadata must also normalize on baseline reuse, while the
        # engineering body remains byte-for-byte equal as structured content.
        engine = client.app.state.requirements
        row = engine.store.get(run["run_id"], kind="run")
        context = dict(row["data"]["context"])
        context["base_result"] = version["result"]
        context["base_result"]["document"]["title"] += "章节规划"
        context["base_result"]["document"]["scope"] += "各章应形成完整正文。"
        calls = len(fake.calls)
        restored = engine.initial_result(
            engine.run(run["run_id"]), engine.task(task, client.user_id), context
        )
        assert restored.document.title == body["title"].removesuffix("章节规划")
        assert restored.document.scope == "覆盖主给水与启动给水系统。不得替代独立保护。"
        assert (
            restored.document.sections
            == ControlRequirements.model_validate(version["result"]).document.sections
        )
        assert len(fake.calls) == calls


def test_session_connection_failure_reconnects_before_sending_model_request(tmp_path):
    import httpx

    class InterruptedSession(FakeClient):
        interrupted = False

        async def create_session(self, title):
            if "/analysis/" in title and not self.interrupted:
                self.interrupted = True
                raise httpx.ReadError("session response connection closed")
            return await super().create_session(title)

    fake = InterruptedSession()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        run = wait(client, generate(client, create(client), workflow_version="document-v3"))
        assert run["status"] == "completed", run
        assert fake.interrupted
        row = client.app.state.requirements.store.get(run["run_id"], kind="run")
        cp = next(
            cp for key, cp in row["data"]["checkpoints"].items() if key.startswith("analysis/")
        )
        assert cp["preflight_retries"] == 1 and not cp.get("format_repair_count")
        assert len([1 for role, _ in fake.calls if role == "requirements-function"]) == 1
        assert not any(e["kind"] == "retry" for e in run["events"])
        assert any(e["title"].startswith("编写正文 · ") for e in run["events"])


def test_table_caption_is_preserved_in_word_and_downstream_projection(tmp_path):
    class Caption(FakeClient):
        async def requirements_prompt(self, session, role, payload, schema, instruction):
            if schema is RequirementDocumentDraft:
                return schema(
                    summary="完整表格",
                    blocks=[
                        RequirementDocumentBlock(
                            kind="table",
                            heading="控制约束",
                            text="保护请求优先于过程控制。",
                            columns=["编号", "要求"],
                            rows=[["AA-01", "闭锁时禁止启动。"]],
                            source_ids=payload["primary_source_ids"],
                        )
                    ],
                )
            return await super().requirements_prompt(session, role, payload, schema, instruction)

    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: Caption())
    ) as client:
        task = create(client)
        run = wait(
            client,
            generate(
                client,
                task,
                workflow_version="document-v3",
                current_information="保护请求优先于过程控制。AA-01：闭锁时禁止启动。",
            ),
        )
        assert run["status"] == "completed", run
        version = client.get(f"{PREFIX}/tasks/{task}/versions/{run['version_id']}").json()
        assert any("保护请求优先" in r["statement"] for r in version["result"]["control_functions"])
        document = Document(io.BytesIO(client.get(version["artifact"]["download_url"]).content))
        assert any(p.text == "保护请求优先于过程控制。" for p in document.paragraphs)


def test_document_cancel_aborts_all_parallel_author_sessions(tmp_path):
    class Cancellable(FakeClient):
        def __init__(self):
            super().__init__()
            self.waiting = set()
            self.aborted = set()
            self.release = asyncio.Event()

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            if schema is RequirementDocumentDraft:
                self.waiting.add(session)
                await self.release.wait()
                raise DomainError("AGENT_RUNTIME_FAILED")
            return await super().requirements_prompt(session, role, payload, schema, instruction)

        async def abort(self, session):
            self.aborted.add(session)
            if self.aborted == self.waiting:
                self.release.set()
            return True

    fake = Cancellable()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        rid = generate(
            client,
            create(client),
            workflow_version="document-v3",
            current_information="闭锁时禁止启泵，应按授权复归。" * 700,
        )
        for _ in range(500):
            if len(fake.waiting) == 5:
                break
            time.sleep(0.01)
        assert len(fake.waiting) == 5
        from tests.test_api import headers

        response = client.post(
            PREFIX + f"/runs/{rid}/cancel", json={"schema_version": "1.0"}, headers=headers(client)
        )
        assert response.status_code == 200
        assert response.json()["status"] == "cancelled"
        assert fake.aborted == fake.waiting
        assert not response.json()["active_stages"]


def test_uncertain_document_request_queries_original_session_and_reuses_finished_parts(tmp_path):
    class Uncertain(FakeClient):
        failed = False
        originals = []

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            answer = await super().requirements_prompt(session, role, payload, schema, instruction)
            if schema is RequirementDocumentDraft and not self.failed:
                self.failed = True
                self.originals.append(session)
                raise DomainError("REQUIREMENTS_RESULT_UNKNOWN", "network interrupted", 503)
            return answer

        async def recover(self, session, schema, role, **kwargs):
            assert session in self.originals
            return await super().recover(session, schema, role, **kwargs)

    fake = Uncertain()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client, "硼酸输送")
        run = wait(client, generate(client, task, workflow_version="document-v3"))
        assert run["status"] == "result_unknown", run
        calls = len(fake.calls)
        from packages.contracts.common import uid
        from tests.test_api import headers

        response = client.post(
            PREFIX + f"/runs/{run['run_id']}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202
        final = wait(client, run["run_id"])
        assert final["status"] == "completed", final
        assert len(fake.calls) == calls + 2  # only the two independent review calls


def test_document_authors_and_reviewers_run_concurrently(tmp_path, monkeypatch):
    import apps.orchestrator.requirements_document as module
    import packages.adapters.requirements_json as adapter

    # Exercise the two-reviewer case independently of private deployment models.
    # Small-context review sharding is covered separately below.
    monkeypatch.setattr(adapter, "document_context_budget", lambda: 480_000)
    monkeypatch.setattr(module, "AUTHOR_CHARACTERS", 800)

    class Concurrent(FakeClient):
        active = 0
        maximum = 0
        reviewers = 0
        review_maximum = 0

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            if schema is RequirementDocumentDraft:
                self.active += 1
                self.maximum = max(self.maximum, self.active)
            if schema is RequirementDocumentReview:
                self.reviewers += 1
                self.review_maximum = max(self.review_maximum, self.reviewers)
            await asyncio.sleep(0.03)
            result = await super().requirements_prompt(session, role, payload, schema, instruction)
            if schema is RequirementDocumentDraft:
                self.active -= 1
            if schema is RequirementDocumentReview:
                self.reviewers -= 1
            return result

    fake = Concurrent()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        run = wait(
            client,
            generate(
                client,
                create(client),
                workflow_version="document-v3",
                current_information="冷却泵应投入备用切换。" * 500,
            ),
        )
        assert run["status"] == "completed", run
        assert fake.maximum > 1 and fake.review_maximum == 2


def test_exemplar_output_is_never_used_as_generation_input():
    source = Path("apps/orchestrator/requirements_document.py").read_text()
    assert "output.docx" not in source and "AP1000" not in source
    assert "stages/stages-1" not in source


def test_review_findings_require_real_source_quotes():
    payload = {
        "sources": [{"id": 1, "text": "独立保护请求优先于过程控制。"}],
        "parts": [{"key": "C01-P01", "blocks": [{}]}],
    }
    data = {
        "summary": "核对",
        "findings": [
            {
                "part_key": "C01-P01",
                "block_index": 0,
                "severity": "major",
                "reason": "原文优先级遗漏",
                "source_ids": [1],
                "suggestion": "补入优先级",
                "source_quote": "独立保护请求优先于过程控制",
            }
        ],
    }
    check_document_stage(RequirementDocumentReview.model_validate(data), payload)
    data["findings"][0]["source_quote"] = "凭空虚构的原文要求"
    with pytest.raises(ValueError, match="逐字引文"):
        check_document_stage(RequirementDocumentReview.model_validate(data), payload)


def test_review_quote_feedback_locates_all_errors_without_accepting_fuzzy_quotes():
    payload = {
        "sources": [
            {"id": 1, "text": "OP-01  保护请求优先。故障复归必须授权。"},
            {"id": 2, "text": "测量量程不可作为运行能力上限。"},
        ],
        "parts": [{"key": "C01-P01", "blocks": [{}]}],
    }
    findings = [
        {"source_ids": [1], "source_quote": "OP-01 保护请求优先。"},
        {"source_ids": [1], "source_quote": "保护请求优先。...故障复归必须授权。"},
        {"source_ids": [1], "source_quote": "测量量程不可作为运行能力上限。"},
    ]
    value = RequirementDocumentReview(
        summary="核对",
        findings=[
            dict(part_key="C01-P01", block_index=0, severity="major", reason="核对原文",
                 suggestion="保留原文约束", **finding)
            for finding in findings
        ],
    )
    before = value.model_dump()
    with pytest.raises(ValueError, match="逐字引文") as error:
        check_document_stage(value, payload)
    details = error.value.repair_feedback
    feedback = json.loads(details[details.index("["):])
    assert "第2、3项" in str(error.value)
    assert "verbatim_candidates" not in str(error.value)
    assert [item["finding_index"] for item in feedback] == [1, 2]
    assert feedback[1]["exact_match_source_ids"] == [2]
    assert all(
        candidate["text"] in payload["sources"][candidate["source_id"] - 1]["text"]
        for item in feedback for candidate in item["verbatim_candidates"]
    )
    assert value.model_dump() == before
    value.findings = value.findings[:1]
    value.findings[0].part_key = "`C01-P01`"
    value.findings[0].related_part_keys = [" C02-P01 "]
    payload["document_outline"] = [{"key": "C01-P01"}, {"key": "C02-P01"}]
    check_document_stage(value, payload)
    assert value.findings[0].source_quote == "OP-01  保护请求优先。"
    assert value.findings[0].part_key == "C01-P01"
    assert value.findings[0].related_part_keys == ["C02-P01"]
    value.findings[0].part_key = "C02-P01"
    with pytest.raises(ValueError, match="定位"):
        check_document_stage(value, payload)


def test_review_corrects_single_miscitation_only_when_frozen_block_proves_location():
    payload = {
        "sources": [
            {"id": 1, "text": "原有联锁责任。", "file": "input.docx", "locator": "保护；正文块1"},
            {"id": 2, "text": "保护请求优先于普通调节。", "file": "input.docx", "locator": "保护；正文块2"},
        ],
        "parts": [{"key": "C01-P01", "blocks": [{"source_ids": [2]}]}],
    }
    value = RequirementDocumentReview(summary="核对", findings=[
        dict(part_key="C01-P01", block_index=0, severity="major", reason="核对优先级",
             suggestion="保留原文", source_ids=[1], source_quote="保护请求优先于普通调节"),
    ])
    check_document_stage(value, payload)
    assert value.findings[0].source_ids == [2]
    value.findings[0].source_ids = [1]
    payload["sources"].append({**payload["sources"][1], "id": 3, "locator": "保护；正文块3"})
    with pytest.raises(ValueError, match="逐字引文"):
        check_document_stage(value, payload)
    assert value.findings[0].source_ids == [1]


def test_ragged_table_repair_receives_validator_reason_without_changing_content():
    from packages.adapters.opencode import OpenCodeClient
    from packages.adapters.requirements_json import extract_json
    from packages.domain.core import DomainError

    raw = {
        "summary": "保留模式表",
        "blocks": [{"kind": "table", "columns": ["编号", "模式", "名称"],
                    "rows": [["M0", "初始化"], ["M1", "启动"]], "source_ids": [1]}],
    }
    session, role = "ses_ragged_table", "requirements-mode"
    message = {
        "info": {"role": "assistant", "sessionID": session,
                 "parentID": OpenCodeClient.message_id(session), "agent": role,
                 "time": {"completed": 1}, "finish": "stop"},
        "parts": [{"type": "text", "text": json.dumps(raw)}],
    }
    with pytest.raises(DomainError) as error:
        extract_json(message, session, RequirementDocumentDraft, role)
    assert error.value.invalid_output == raw
    assert "blocks.0" in error.value.repair_feedback
    assert "columns=3列" in error.value.repair_feedback
    assert "rows[0]=2格" in error.value.repair_feedback
    assert "rows[1]=2格" in error.value.repair_feedback
    # A complete original row, with the redundant header corrected, is valid.
    raw["blocks"][0]["columns"] = ["编号", "模式名称"]
    assert RequirementDocumentDraft.model_validate(raw).blocks[0].rows == [
        ["M0", "初始化"], ["M1", "启动"]
    ]


@pytest.mark.parametrize("repaired", [True, False])
def test_review_quote_repair_and_final_rejected_response_are_preserved(tmp_path, repaired):
    class QuoteErrors(FakeClient):
        attempts = 0
        fixed = False

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            if schema is not RequirementDocumentReview or payload["focus"] != "accuracy":
                return await super().requirements_prompt(session, role, payload, schema, instruction)
            self.attempts += 1
            original = next(s for s in payload["sources"] if len(s["text"]) >= 5)
            if self.attempts > 1:
                assert '"finding_index":0' in payload["format_feedback"]
                assert payload["previous_invalid_output"]["findings"][0]["source_quote"] == (
                    f"并不存在的引用{self.attempts - 1}"
                )
            return schema(
                summary="核对原文",
                findings=[dict(
                    part_key=payload["parts"][0]["key"], block_index=0, severity="major",
                    reason="保留原文约束", suggestion="按原文保留",
                    source_ids=[original["id"]],
                    source_quote=(original["text"][:20] if (repaired or self.fixed) and self.attempts > 1
                                  else f"并不存在的引用{self.attempts}"),
                )],
            )

    fake = QuoteErrors()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        run = wait(client, generate(client, create(client), workflow_version="document-v3"))
        assert run["status"] == ("completed" if repaired else "interrupted"), run
        assert fake.attempts == (2 if repaired else 4)
        cp = client.app.state.requirements.store.get(run["run_id"], kind="run")["data"][
            "checkpoints"
        ]["document/review/accuracy/1"]
        assert cp["invalid_output"]["findings"][0]["source_quote"] == (
            "并不存在的引用1" if repaired else "并不存在的引用4"
        )
        assert ("并不存在的引用1" if repaired else "并不存在的引用4") in cp["repair_feedback"]
        if not repaired:
            import copy

            from packages.contracts.common import uid
            from tests.test_api import headers

            engine = client.app.state.requirements
            saved = copy.deepcopy({
                key: item for key, item in engine.store.get(run["run_id"], kind="run")["data"][
                    "checkpoints"
                ].items() if item["state"] == "completed"
            })
            assert run["recoverable"] and run["error_code"] == "AGENT_REPAIR_EXHAUSTED"
            fake.fixed = True
            response = client.post(
                PREFIX + f"/runs/{run['run_id']}/recover", json={"schema_version": "1.0"},
                headers=headers(client, uid()),
            )
            assert response.status_code == 202, response.text
            assert wait(client, run["run_id"])["status"] == "completed"
            after = engine.store.get(run["run_id"], kind="run")["data"]["checkpoints"]
            assert all(after[key] == item for key, item in saved.items())


def test_missing_heading_locator_is_attached_without_new_model_call():
    output = RequirementDocumentDraft(
        summary="完成",
        blocks=[RequirementDocumentBlock(kind="prose", text="阀门应隔离", source_ids=[2])],
    )
    payload = {
        "primary_source_ids": [1, 2],
        "sources": [
            {
                "id": 1,
                "text": "3.2 阀门",
                "locator": "3.2 阀门；正文块1",
                "locator_type": "docx_heading",
            },
            {
                "id": 2,
                "text": "阀门应隔离",
                "locator": "3.2 阀门；正文块2",
                "locator_type": "docx_heading",
            },
        ],
    }
    check_document_stage(output, payload)
    assert set(output.blocks[0].source_ids) == {1, 2}


def test_large_reviews_are_sharded_without_losing_source_rows(monkeypatch):
    import packages.adapters.requirements_json as adapter
    from apps.orchestrator.requirements_document import review_jobs

    monkeypatch.setattr(adapter, "document_context_budget", lambda: 30_000)
    sources = [{"id": i, "text": "完整原文" * 500} for i in range(1, 8)]
    parts = [
        {
            "key": f"C{i:02}",
            "chapter": str(i),
            "blocks": [{"kind": "prose", "text": "完整正文" * 500, "source_ids": [i]}],
        }
        for i in range(1, 8)
    ]
    jobs = review_jobs({"document_protocol": "requirements-document-v1"}, sources, parts)
    assert len(jobs) > 2
    for focus in ["accuracy", "coverage"]:
        relevant = [p for k, p in jobs if k.startswith(focus)]
        assert {p["key"] for job in relevant for p in job["parts"]} == {p["key"] for p in parts}
        assert {s["id"] for job in relevant for s in job["sources"]} == set(range(1, 8))


def test_revision_keeps_all_sources_already_cited_in_the_draft(tmp_path, monkeypatch):
    import apps.orchestrator.requirements_document as module
    import packages.adapters.requirements_json as adapter

    # The source-preservation fixture intentionally requires a large context.
    monkeypatch.setattr(adapter, "document_context_budget", lambda: 480_000)
    monkeypatch.setattr(module, "AUTHOR_CHARACTERS", 800)

    class Revision(FakeClient):
        findings_sent = False
        revised = False

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            if schema is RequirementDocumentReview and not self.findings_sent:
                self.findings_sent = True
                first = payload["parts"][0]
                original = payload["sources"][0]
                return schema(
                    summary="核对来源",
                    findings=[
                        {
                            "part_key": first["key"],
                            "block_index": 0,
                            "severity": "major",
                            "reason": "本项须结合关联原文完整保留",
                            "source_ids": [original["id"]],
                            "source_quote": original["text"][:20],
                            "suggestion": "保留全部已引用原文",
                        }
                    ],
                )
            if payload.get("review_findings"):
                self.revised = True
                previous = {i for b in payload["previous_draft"]["blocks"] for i in b["source_ids"]}
                assert previous <= {s["id"] for s in payload["sources"]}
                assert len(previous) > 1
            return await super().requirements_prompt(session, role, payload, schema, instruction)

    fake = Revision()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        run = wait(
            client,
            generate(
                client,
                create(client),
                workflow_version="document-v3",
                current_information="泵组应在有效许可下切换，故障复归须授权。" * 250,
            ),
        )
        assert run["status"] == "completed", run
        assert fake.revised


def test_overlong_author_output_is_edited_before_semantic_review(tmp_path):
    class Verbose(FakeClient):
        edited = False

        async def requirements_prompt(self, session, role, payload, schema, instruction):
            if schema is RequirementDocumentDraft:
                from tests.document_requirements_fixtures import generated

                result = generated(payload, schema)
                if payload.get("existing_draft"):
                    self.edited = True
                    assert payload["style_budget"]["target_body_characters"] > 0
                else:
                    result.blocks[0].text = (result.blocks[0].text + " 同一要求的重复说明。") * 80
                return result
            if schema is RequirementDocumentReview:
                assert self.edited
                assert all(len(b["text"]) < 1500 for p in payload["parts"] for b in p["blocks"])
            return await super().requirements_prompt(session, role, payload, schema, instruction)

    fake = Verbose()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        run = wait(client, generate(client, create(client), workflow_version="document-v3"))
        assert run["status"] == "completed", run
        version = client.get(f"{PREFIX}/tasks/{run['task_id']}/versions/{run['version_id']}").json()
        assert version["result"]["document"]["coverage"]["edited_parts"] == 1
