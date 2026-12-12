import io
import json
from types import SimpleNamespace

import httpx
import pytest
from docx import Document

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters import requirements_json
from packages.adapters.hardware_input import read_hardware_strategy
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.strategy_harness import AUTHOR, PLAN, request, source_groups, validate_stage
from packages.adapters.strategy_input import read_strategy_card
from packages.adapters.strategy_model import prompt_strategy
from packages.contracts.common import uid
from packages.contracts.strategy_document import (
    StrategyDocumentDraft,
    StrategyDocumentFinding,
    StrategyDocumentPlan,
    StrategyDocumentReview,
)
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.strategy_document_fixtures import StrategyDocumentFakeClient
from tests.test_api import headers
from tests.test_strategy import PREFIX, wait


def input_word():
    doc = Document()
    for title, text in [
        (
            "系统边界",
            "DG-01向应急母线供电。仅允许一个节点拥有断路器写权限。无保护复归不得自动重启。",
        ),
        (
            "启动与恢复",
            "失去外电时启动柴油机；电压和频率合格、闭锁解除及许可有效后才允许合闸。故障期间禁止合闸。",
        ),
        (
            "接口与验证",
            "实际母线电压和断路器位置均带质量与时间戳；不使用计算电压代替实测。启动时间限值由设备资料确认，尚未执行现场验证。",
        ),
    ]:
        doc.add_heading(title, 1)
        doc.add_paragraph(text)
    stream = io.BytesIO()
    doc.save(stream)
    return stream.getvalue()


def upload(client):
    task = client.post(
        PREFIX + "/tasks",
        json={"schema_version": "1.0", "project": "应急柴油发电机与应急母线"},
        headers=headers(client, uid()),
    ).json()["task_id"]
    source = client.post(
        PREFIX + f"/tasks/{task}/sources",
        files={"files": ("应急母线需求.docx", input_word())},
        headers=headers(client, uid()),
    )
    assert source.status_code == 200, source.text
    return task, source.json()


def start(client, task, source):
    response = client.post(
        PREFIX + f"/tasks/{task}/runs",
        json={"schema_version": "1.0", "source_id": source["source_id"]},
        headers=headers(client, uid()),
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def test_document_default_arbitrary_word_parallel_design_and_editable_handoff(tmp_path):
    fake = StrategyDocumentFakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = upload(client)
        assert source["source_record_count"] == 6
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        assert run["request"]["workflow_version"] == "strategy-document-v1"
        assert fake.strategy_peak >= 2
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        result = version["result"]
        assert (
            result["document"]["coverage"]["source_records"]
            == result["document"]["coverage"]["referenced_records"]
        )
        assert len(result["document"]["sections"]) == 3
        assert not result["document"]["findings"]
        content = client.get(version["artifact"]["download_url"]).content
        doc = Document(io.BytesIO(content))
        body = "\n".join(p.text for p in doc.paragraphs)
        assert "断路器" in body and "无保护复归不得自动重启" in body
        assert not any(word in body for word in ["SG-A", "MFCV", "前馈—反馈"])
        assert len(doc.inline_shapes) == 1
        artifact = tmp_path / "strategy.docx"
        doc.save(artifact)
        hardware = read_hardware_strategy(artifact)
        assert hardware.signals and all(s.direction == "unknown" for s in hardware.signals)
        doc.tables[0].cell(1, 0).text = "DG-99新增反馈"
        doc.save(artifact)
        assert any("DG-99" in s.definition for s in read_hardware_strategy(artifact).signals)
        diag = client.get(
            PREFIX + f"/tasks/{task}/versions/{run['version_id']}/diagrams/diagram-C02-1"
        )
        assert diag.status_code == 200 and "<svg" in diag.text


def test_document_transport_has_independent_prompt_and_output_contract(tmp_path):
    path = tmp_path / "source.docx"
    path.write_bytes(input_word())
    card = read_strategy_card(path)
    groups = source_groups(card.sources)
    body = request({"source_groups": groups}, StrategyDocumentPlan, PLAN)
    assert "每段说明尽量不超过80字" not in body["system"]
    assert "只做架构选择" not in body["system"]
    assert not any(body["tools"].values())
    assert "控制策略方案" in body["system"]
    assert all(s.text in json.dumps(body, ensure_ascii=False) for s in card.sources)


def test_review_must_ground_both_source_and_actual_draft_location():
    payload = {
        "sources": [{"id": 1, "text": "无保护复归不得自动重新启动。"}],
        "sections": [{"key": "C01", "blocks": [{"text": "故障后直接自动重新启动。", "rows": []}]}],
    }
    finding = StrategyDocumentFinding(
        chapter_key="C01",
        block_index=0,
        category="accuracy",
        severity="major",
        reason="自动重启绕过复归。",
        suggestion="保留锁存直到复归授权。",
        source_ids=[1],
        source_quote="无保护复归不得自动重新启动",
        draft_quote="故障后直接自动重新启动",
    )
    review = StrategyDocumentReview(summary="存在实际矛盾。", findings=[finding])
    validate_stage(review, payload)
    finding.source_quote = "原文从未提供的内容"
    with pytest.raises(DomainError, match="逐字引文"):
        validate_stage(review, payload)
    finding.source_quote = "无保护复归不得自动重新启动"
    finding.draft_quote = "这句不在草稿里"
    with pytest.raises(DomainError, match="正文块"):
        validate_stage(review, payload)


def test_only_actual_erroneous_chapter_is_revised_then_independently_rechecked(tmp_path):
    class WrongRestart(StrategyDocumentFakeClient):
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if (
                schema is StrategyDocumentDraft
                and payload["key"] == "C02"
                and "previous_draft" not in payload
            ):
                value.blocks[0].text += "\n故障后直接自动重新启动。"
            if schema is StrategyDocumentReview and payload["focus"] == "accuracy":
                part = next(s for s in payload["sections"] if s["key"] == "C02")
                source = next(s for s in payload["sources"] if "无保护复归" in s["text"])
                value.findings = [
                    StrategyDocumentFinding(
                        chapter_key="C02",
                        block_index=0,
                        category="accuracy",
                        severity="major",
                        reason="原文要求保护复归，正文自动重启存在冲突。",
                        suggestion="原因消除且复归授权后才恢复启动。",
                        source_ids=[source["id"]],
                        source_quote="无保护复归不得自动重启",
                        draft_quote="故障后直接自动重新启动",
                        related_chapter_keys=["C01"],
                    )
                ]
                assert "故障后直接自动重新启动" in part["blocks"][0]["text"]
            return value

    fake = WrongRestart()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        repairs = [p for _, p in fake.calls if "previous_draft" in p]
        assert [p["key"] for p in repairs] == ["C02"]
        assert fake.strategy_roles.count("strategy-audit") == 3
        final = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()["result"]
        assert "故障后直接自动重新启动" not in json.dumps(
            final["document"]["sections"], ensure_ascii=False
        )


def test_resume_waits_for_the_original_planner_and_finishes_without_a_second_click(
    tmp_path, monkeypatch
):
    elapsed = 0
    monkeypatch.setattr(requirements_json, "monotonic", lambda: elapsed)

    class Unknown(StrategyDocumentFakeClient):
        recover_strategy = OpenCodeClient.recover_strategy
        polls = 0

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            output = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is StrategyDocumentPlan:
                self.original_session = session
                raise DomainError("RESULT_UNKNOWN", "未确认返回", 503)
            return output

        async def idle(self, session):
            nonlocal elapsed
            assert session == self.original_session
            self.polls += 1
            elapsed += 31
            return self.polls >= 2

        async def latest(self, session):
            assert session == self.original_session and self.polls >= 2
            return {
                "info": {
                    "role": "assistant",
                    "sessionID": session,
                    "parentID": OpenCodeClient.message_id(session),
                    "agent": "strategy-analysis",
                    "time": {"completed": 1},
                    "finish": "stop",
                },
                "parts": [{"type": "text", "text": self.sessions[session].model_dump_json()}],
            }

    fake = Unknown()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "interrupted"
        response = client.post(
            PREFIX + f"/runs/{run['run_id']}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202
        final = wait(client, run["run_id"])
        assert final["status"] == "completed", final
        assert fake.polls == 2
        assert fake.strategy_roles.count("strategy-analysis") == 1


def test_draft_coverage_and_graph_cannot_silently_omit_assigned_scope(tmp_path):
    from packages.adapters.strategy_harness import author_jobs, document_budget
    from tests.strategy_document_fixtures import document_output

    path = tmp_path / "input.docx"
    path.write_bytes(input_word())
    card = read_strategy_card(path)
    groups = source_groups(card.sources)
    plan = document_output(StrategyDocumentPlan, {"project": "应急母线", "source_groups": groups})
    job = author_jobs(plan, groups, document_budget(card.sources))[1]
    draft = document_output(StrategyDocumentDraft, job)
    for block in draft.blocks:
        block.source_ids = [job["primary_source_ids"][0]]
    with pytest.raises(DomainError, match="完整处理"):
        validate_stage(draft, job)
    draft = document_output(StrategyDocumentDraft, job)
    draft.diagrams = []
    with pytest.raises(DomainError, match="实际逻辑/状态图"):
        validate_stage(draft, job)


def test_inherited_citation_metadata_is_validated_without_changing_frozen_request(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from apps.orchestrator.strategy_document import DocumentExecution
    from packages.adapters.strategy_harness import author_jobs, document_budget
    from tests.strategy_document_fixtures import document_output

    path = tmp_path / "source.docx"
    path.write_bytes(input_word())
    card = read_strategy_card(path)
    groups = source_groups(card.sources)
    plan = document_output(StrategyDocumentPlan, {"project": "应急母线", "source_groups": groups})
    job = author_jobs(plan, groups, document_budget(card.sources))[1]
    draft = document_output(StrategyDocumentDraft, job)
    footnote = {
        "id": 99,
        "text": "依据：S9–S11、S13",
        "locator": "启动与恢复；段落9",
        "context": "metadata",
    }
    job["primary_source_ids"].append(99)
    data = {"checkpoints": {}, "input": {"sources": [footnote]}}
    engine = SimpleNamespace(
        db=None,
        store=SimpleNamespace(get=lambda *a, **kw: {"data": data}),
        client=None,
        timeout=1,
    )
    execution = DocumentExecution(engine)

    async def saved_call(run, key, role, title, payload, schema, validate, **kwargs):
        assert payload is job
        assert all(s["id"] != 99 for s in payload["sources"])
        validate(draft)
        return draft

    execution.call = saved_call
    asyncio.run(
        execution.stage(
            "r", "repair/C02", "strategy-design", "修订", job, StrategyDocumentDraft, AUTHOR
        )
    )
    assert any(99 in block.source_ids for block in draft.blocks)
    job["primary_source_ids"].append(100)
    with pytest.raises(DomainError, match="没有包含全部主责原文"):
        validate_stage(draft, job)


def test_register_covers_every_decision_once_and_cannot_downgrade_input_gap():
    from packages.contracts.strategy_document import StrategyDecisionGroup, StrategyDocumentRegister

    payload = {
        "items": [
            {"key": "D-C01-1", "status": "input_required"},
            {"key": "D-C02-1", "status": "input_required"},
            {"key": "D-C03-1", "status": "candidate"},
        ]
    }
    register = StrategyDocumentRegister(
        summary="同一缺口合并保留不同章节引用。",
        groups=[
            StrategyDecisionGroup(
                title="同一输入缺口",
                members=["D-C01-1", "D-C02-1"],
                resolution="缺反馈时限制自动动作。",
                next_action="补齐有效反馈。",
            ),
            StrategyDecisionGroup(
                title="候选策略",
                members=["D-C03-1"],
                resolution="采用候选跟踪。",
                next_action="开展验证。",
            ),
        ],
    )
    validate_stage(register, payload)
    register.groups[0].members.append("D-C03-1")
    register.groups.pop()
    with pytest.raises(DomainError, match="不能合并"):
        validate_stage(register, payload)


def test_session_connection_retry_does_not_duplicate_engineering_request(tmp_path):
    class SessionReconnect(StrategyDocumentFakeClient):
        session_calls = 0

        async def create_session(self, title):
            self.session_calls += 1
            if self.session_calls < 3:
                raise httpx.ReadError("test connection failure before model send")
            return await super().create_session(title)

    fake = SessionReconnect()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        assert fake.strategy_roles.count("strategy-analysis") == 1


def test_terminal_upstream_http2_error_retries_only_the_affected_chapter(tmp_path):
    class StreamFailure(StrategyDocumentFakeClient):
        def __init__(self):
            super().__init__()
            self.chapter_calls = []

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            if schema is StrategyDocumentDraft:
                chapter = payload["chapter"]["key"]
                self.chapter_calls.append((chapter, session, payload))
                if chapter == "C02" and sum(c[0] == chapter for c in self.chapter_calls) == 1:
                    return requirements_json.extract_json(
                        {
                            "info": {
                                "role": "assistant", "sessionID": session, "agent": role,
                                "parentID": OpenCodeClient.message_id(session),
                                "time": {"completed": 1},
                                "error": {"name": "UnknownError", "data": {"message": json.dumps({
                                    "message": "Upstream HTTP/2 stream failed",
                                    "type": "upstream_error", "code": "upstream_http2_stream_error",
                                })}},
                            },
                            "parts": [{"type": "text", "text": '{"summary":"partial'}],
                        },
                        session, schema, role,
                    )
            return await super().strategy_prompt(session, role, payload, schema, instruction)

    fake = StreamFailure()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "completed", run
        assert sorted(chapter for chapter, _, _ in fake.chapter_calls) == ["C01", "C02", "C02", "C03"]
        first, retry = [call for call in fake.chapter_calls if call[0] == "C02"]
        assert first[1] != retry[1] and first[2] == retry[2]
        stored = client.app.state.strategy.store.get(run["run_id"], kind="run")["data"]["checkpoints"]
        assert stored["document/author/C02"]["infra_retries"][0]["session"] == first[1]
        assert stored["document/author/C02"]["session"] == retry[1]

    other = OpenCodeClient.agent_error({
        "name": "UnknownError", "data": {"message": '{"type":"upstream_error","code":"other"}'},
    })
    assert other.code == "AGENT_RUNTIME_FAILED"


@pytest.mark.parametrize(
    ("http_status", "failures", "retries", "completed"),
    [(None, 2, 2, True), (503, 4, 3, False), (403, 4, 0, False)],
)
def test_audit_role_check_retries_only_transient_unsent_requests(
    tmp_path, monkeypatch, http_status, failures, retries, completed
):
    monkeypatch.setattr("apps.orchestrator.specialist_execution.PREFLIGHT_RETRY_DELAYS", (0, 0, 0))

    class PreflightAudit(StrategyDocumentFakeClient):
        def __init__(self):
            super().__init__()
            self.audit_checks = []
            self.audit_posts = []

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            send = super().strategy_prompt
            if schema is not StrategyDocumentReview or payload["focus"] != "coherence":
                return await send(session, role, payload, schema, instruction)

            async def api(method, path, **kwargs):
                if method == "GET":
                    assert path == "/agent"
                    self.audit_checks.append(session)
                    if len(self.audit_checks) <= failures:
                        if http_status is None:
                            raise httpx.ReadTimeout("role metadata timed out")
                        req = httpx.Request("GET", "http://localhost/agent")
                        response = httpx.Response(http_status, request=req)
                        response.raise_for_status()
                    return [{"name": role, "permission": [
                        {"permission": "*", "pattern": "*", "action": "deny"},
                    ]}]
                assert method == "POST" and path == f"/session/{session}/message"
                parent = kwargs["json"]["messageID"]
                self.audit_posts.append(parent)
                result = await send(session, role, payload, schema, instruction)
                return {
                    "info": {
                        "role": "assistant", "sessionID": session, "parentID": parent,
                        "agent": role, "time": {"completed": 1}, "finish": "stop",
                    },
                    "parts": [{"type": "text", "text": result.model_dump_json()}],
                }

            client = SimpleNamespace(
                api=api,
                settings=Settings(provider="fixture", model="fixture"),
                message_id=OpenCodeClient.message_id,
            )
            return await prompt_strategy(client, session, role, payload, schema, instruction)

    fake = PreflightAudit()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        row = client.app.state.strategy.store.get(run["run_id"], kind="run")
        checkpoints = row["data"]["checkpoints"]
        sibling = next(cp for key, cp in checkpoints.items() if key.startswith("document/review/accuracy/"))
        audit = next(cp for key, cp in checkpoints.items() if key.startswith("document/review/coherence/"))
        assert sibling["state"] == "completed"
        assert audit.get("preflight_retries", 0) == retries
        assert audit["attempt"] == 0
        assert fake.audit_checks == [audit["session"]] * (retries + 1)
        assert fake.audit_posts == ([OpenCodeClient.message_id(audit["session"])] if completed else [])
        assert sum(event["title"].endswith("连接重试") for event in run["events"]) == retries
        if completed:
            assert run["status"] == "completed", run
            assert audit["state"] == "completed"
        else:
            assert run["status"] == "failed" and run["recoverable"]
            assert run["error_code"] == "AGENT_PREFLIGHT_UNAVAILABLE"
            assert audit["state"] == "prepared"


def test_hvac_input_keeps_actual_valve_and_fan_objects_without_plant_template(tmp_path):
    doc = Document()
    doc.add_heading("控制目标", 1)
    doc.add_paragraph(
        "HV-01风机送风至房间，DV-01风门反馈有效后才允许风机启动；火警输入由独立责任方提供。"
    )
    doc.add_heading("故障恢复", 1)
    doc.add_paragraph("风门未到位禁止启动；运行风机故障时退出写权限，消防联动不可被正常调节覆盖。")
    path = tmp_path / "hvac.docx"
    doc.save(path)
    card = read_strategy_card(path)
    grouped = source_groups(card.sources)
    assert all(s.text in json.dumps(grouped, ensure_ascii=False) for s in card.sources)
    assert not any(term in AUTHOR for term in ["SG-A", "MFCV", "50 %FS"])


def test_upstream_reference_footnotes_are_preserved_but_not_new_control_requirements(tmp_path):
    document = Document()
    document.add_heading("设备启动策略", 1)
    document.add_paragraph("DG-01故障未复归不得自动重启，断路器反馈无效时拒绝合闸。")
    document.add_paragraph("机组状态、断路器状态与控制权分开管理，不以运行位代替许可。")
    document.add_paragraph("依据：S9–S11、S13")
    path = tmp_path / "actual-input.docx"
    document.save(path)
    card = read_strategy_card(path)
    assert card.sources[-1].context == "metadata"
    assert card.sources[-1].text == "依据：S9–S11、S13"
    assert "依据：" not in json.dumps(source_groups(card.sources), ensure_ascii=False)


def test_unique_verbatim_draft_quote_can_relocate_wrong_index_without_new_inference():
    payload = {
        "sources": [{"id": 1, "text": "原因未消除不得恢复自动。"}],
        "sections": [
            {
                "key": "C01",
                "blocks": [
                    {"text": "一般说明。", "rows": []},
                    {"text": "原因未消除也恢复自动。", "rows": []},
                ],
            }
        ],
    }
    finding = StrategyDocumentFinding(
        chapter_key="C01",
        block_index=0,
        category="accuracy",
        severity="major",
        reason="恢复条件违反原文。",
        suggestion="保留恢复前置条件。",
        source_ids=[1],
        source_quote="原因未消除不得恢复自动",
        draft_quote="原因未消除也恢复自动",
    )
    validate_stage(StrategyDocumentReview(summary="意见待定位。", findings=[finding]), payload)
    assert finding.block_index == 1


def test_draft_quote_can_match_a_verbatim_table_row_array():
    header = ["编号", "控制对象", "状态"]
    table = {"text": "职责清单", "columns": header, "rows": [header, ["01", "对象甲", "有效"]]}
    payload = {
        "sources": [{"id": 1, "text": "表格只保留一行表头。"}],
        "sections": [{"key": "C01", "blocks": [{"text": "说明", "rows": []}, table]}],
    }
    finding = StrategyDocumentFinding(
        chapter_key="C01",
        block_index=0,
        category="organization",
        severity="minor",
        reason="第一数据行重复表头。",
        suggestion="删除重复行。",
        source_ids=[1],
        source_quote="表格只保留一行表头",
        draft_quote=json.dumps(header, ensure_ascii=False),
    )
    review = StrategyDocumentReview(summary="表头重复。", findings=[finding])
    validate_stage(review, payload)
    assert finding.block_index == 1
    assert finding.draft_quote == "编号 | 控制对象 | 状态"

    finding.draft_quote = json.dumps(["编号", "控制对象", "状态改写"], ensure_ascii=False)
    with pytest.raises(DomainError, match="不能唯一定位"):
        validate_stage(review, payload)

    finding.block_index = 0
    finding.draft_quote = json.dumps(header, ensure_ascii=False)
    payload["sections"][0]["blocks"].append(table)
    with pytest.raises(DomainError, match="不能唯一定位"):
        validate_stage(review, payload)


@pytest.mark.parametrize(
    ("quote", "expected"),
    [
        (["对象", "条件"], "对象 | 条件"),
        ('["对象","条件"]（作为数据行重复出现）', "对象 | 条件"),
        ('["对象","条件"],["对象","条件"]', "对象 | 条件\n对象 | 条件"),
        ([["对象", "条件"], ["对象", "条件"]], "对象 | 条件\n对象 | 条件"),
        ("`| 对象 | 条件 |`", "对象 | 条件"),
        ("对象\t条件", "对象 | 条件"),
        ("“控制对象责任矩阵”", "控制对象责任矩阵"),
    ],
)
def test_review_normalizes_evidence_and_recovers_out_of_range_location(quote, expected):
    header = ["对象", "条件"]
    payload = {
        "sources": [{"id": 1, "text": "责任矩阵\n\t须有明确条件。"}],
        "sections": [{"key": "C02", "blocks": [
            {"text": "一般说明"},
            {"heading": "控制对象责任矩阵", "columns": header, "rows": [header, ["甲", "保持"]]},
        ]}],
    }
    finding = StrategyDocumentFinding(
        chapter_key="C02", block_index=99, category="organization", severity="minor",
        reason="第一数据行重复表头。", suggestion="删除重复数据行。",
        source_ids=[1], source_quote="“责任矩阵 须有明确条件”", draft_quote=quote,
    )
    review = StrategyDocumentReview(summary="定位表格。", findings=[finding])
    validate_stage(review, payload)
    assert finding.block_index == 1
    assert finding.source_quote == "责任矩阵\n\t须有明确条件"
    assert finding.draft_quote == expected
    replay = StrategyDocumentReview.model_validate(review.model_dump(mode="json"))
    validate_stage(replay, payload)
    assert replay == review


def test_review_rejects_unverified_evidence_and_reports_all_locations_atomically():
    table = {"columns": ["状态", "许可"], "rows": [["恢复", "须授权"], ["运行", "已许可"]]}
    payload = {
        "sources": [{"id": 1, "text": "恢复前\n须得到值班授权。甲 乙"}],
        "sections": [{"key": "C02", "blocks": [{"text": "一般说明"}, table, table]}],
        "outline": [{"key": "C03"}],
    }
    base = StrategyDocumentFinding(
        chapter_key="C02", block_index=1, category="accuracy", severity="minor",
        reason="核对恢复条件。", suggestion="保留原有许可。", source_ids=[1],
        source_quote="恢复前 须得到值班授权", draft_quote=["恢复", "须授权"],
    )
    review = StrategyDocumentReview(summary="核对引用。", findings=[
        base,
        base.model_copy(update={"block_index": 4, "related_chapter_keys": ["C09"], "source_ids": [99]}),
        base.model_copy(update={"draft_quote": '[["状态","许可"],["运行","已许可"]]'}),
        base.model_copy(update={"draft_quote": '["恢复","无需授权"]（数据行）'}),
        base.model_copy(update={"source_quote": "恢复前 无须得到值班授权"}),
        base.model_copy(update={"chapter_key": "C03"}),
        base.model_copy(update={"draft_quote": "", "block_index": 4}),
        base.model_copy(update={"draft_quote": '[["状态","许可"],["状态","许可"]]'}),
        base.model_copy(update={"source_quote": "甲   乙"}),
    ])
    before = review.model_dump()
    with pytest.raises(DomainError) as exc:
        validate_stage(review, payload)
    assert review.model_dump() == before
    diagnostics = json.loads(exc.value.repair_feedback.split("须核对支持关系：", 1)[1])
    by_index = {item["finding_index"]: item["fields"] for item in diagnostics}
    assert set(by_index) == {1, 2, 3, 4, 5, 6, 7, 8}
    assert by_index[1]["draft_quote"]["matching_block_indices"] == [1, 2]
    assert by_index[1]["related_chapter_keys"]["invalid_keys"] == ["C09"]
    assert by_index[1]["source_quote"]["invalid_source_ids"] == [99]
    assert by_index[2]["draft_quote"]["matching_block_indices"] == []
    assert by_index[3]["draft_quote"]["matching_block_indices"] == []
    assert set(by_index[4]) == {"source_quote"}
    assert set(by_index[5]) == {"chapter_key"}
    assert set(by_index[6]) == {"block_index"}
    assert by_index[7]["draft_quote"]["matching_block_indices"] == []
    assert set(by_index[8]) == {"source_quote"}


def test_review_reference_repair_keeps_original_opinion_and_resumes_original_repair_session(
    tmp_path,
):
    class ReviewRepairUnknown(StrategyDocumentFakeClient):
        repair_requests = 0

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is StrategyDocumentReview and payload["focus"] == "accuracy":
                source = next(s for s in payload["sources"] if "无保护复归" in s["text"])
                if "invalid_review" not in payload:
                    value.findings = [
                        StrategyDocumentFinding(
                            chapter_key="C01",
                            block_index=0,
                            category="accuracy",
                            severity="info",
                            reason="须保留保护复归权限。",
                            suggestion="按原文保留边界，不增加控制动作。",
                            source_ids=[source["id"]],
                            source_quote="错误改写的原文引用",
                        )
                    ]
                else:
                    self.repair_requests += 1
                    value = StrategyDocumentReview.model_validate(payload["invalid_review"])
                    value.findings[0].source_quote = "无保护复归不得自动重启"
                    self.sessions[session] = value
                    raise DomainError("RESULT_UNKNOWN", "修正已返回但接收未知", 503)
            return value

    fake = ReviewRepairUnknown()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, source = upload(client)
        run = wait(client, start(client, task, source))
        assert run["status"] == "interrupted", run
        response = client.post(
            PREFIX + f"/runs/{run['run_id']}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202
        final = wait(client, run["run_id"])
        assert final["status"] == "completed", final
        assert fake.repair_requests == 1
        result = client.get(PREFIX + f"/tasks/{task}/versions/{final['version_id']}").json()[
            "result"
        ]
        assert result["document"]["findings"][0]["reason"] == "须保留保护复归权限。"


def test_diagram_routing_preserves_edges_and_avoids_other_nodes():
    from itertools import pairwise

    from packages.adapters.strategy_graph_layout import layout
    from packages.contracts.strategy_document import StrategyDocumentDiagram

    diagram = StrategyDocumentDiagram(
        title="顺控与闭环",
        kind="control_loop",
        scope="真实节点及回路方向。",
        source_ids=[1],
        nodes=[{"id": f"n{i}", "label": f"功能块{i}"} for i in range(8)],
        edges=[
            {"source": f"n{a}", "target": f"n{b}", "label": "许可与反馈"}
            for a, b in [(0, 1), (1, 4), (4, 2), (2, 5), (5, 7), (7, 0), (4, 6), (6, 4), (1, 1)]
        ],
    )
    graph = layout(diagram)
    assert len(graph["edges"]) == len(diagram.edges)
    assert graph["height"] < 850
    for edge in graph["edges"]:
        assert all(
            0 <= x <= graph["width"] and 0 <= y <= graph["height"] for x, y in edge["points"]
        )
        for a, b in pairwise(edge["points"]):
            assert a[0] == b[0] or a[1] == b[1]
            for n in graph["nodes"]:
                if a[0] == b[0]:
                    assert not (
                        n["x"] < a[0] < n["x"] + n["width"]
                        and max(min(a[1], b[1]), n["y"])
                        < min(max(a[1], b[1]), n["y"] + n["height"])
                    )
                else:
                    assert not (
                        n["y"] < a[1] < n["y"] + n["height"]
                        and max(min(a[0], b[0]), n["x"]) < min(max(a[0], b[0]), n["x"] + n["width"])
                    )
