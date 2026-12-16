"""Meaningful boundary and integration checks for the general workbook harness."""

import copy
import json
import os
from pathlib import Path

import pytest
from openpyxl import load_workbook

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.hardware_harness import (
    prepare_workbook_review,
    request,
    source_groups,
    validate_ledger,
    validate_merge_repair,
    validate_plan,
    validate_review,
    validate_topology,
)
from packages.adapters.hardware_input import read_hardware_strategy
from packages.adapters.hardware_workbook import allocate
from packages.adapters.opencode import OpenCodeClient
from packages.contracts.common import uid
from packages.contracts.hardware_workbook import (
    HardwareTopology,
    InterfaceLedger,
    InterfacePlan,
    LedgerRepair,
    SignalGroup,
    WorkbookReview,
)
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.hardware_fixtures import HardwareFakeClient
from tests.test_api import headers
from tests.test_hardware import start, upload, wait

ROOT = Path(os.environ.get("WORKPAL_TEST_FIXTURES", Path(__file__).resolve().parents[1]))


def group(key="A", kind="AI", independence="C1", status="source", alternative=None):
    return {
        "id": key,
        "system": "通风系统",
        "kind": kind,
        "direction": "input",
        "domain": "HVAC-A",
        "independence": independence,
        "range": "0～100%",
        "accuracy": "待仪表数据表",
        "electrical": "建议4～20mA",
        "timing": "100ms",
        "failure": "坏质量退出控制",
        "purpose": "通风压差监视",
        "status": status,
        "alternative_io": alternative,
        "station": "风机电气柜" if kind == "communication" else "",
        "protocol": "待ICD" if kind == "communication" else "",
        "points": [
            {
                "tag": key + "-DP",
                "device": "通风机房压差变送器",
                "name": "通风机房压差测量信号",
                "refs": ["P1"],
            }
        ],
    }


def topology(groups):
    return HardwareTopology(
        summary="独立分区",
        controller="功能冗余控制器",
        controller_basis="待CPU任务负荷核算",
        modules_per_branch=2,
        branches_per_cabinet=2,
        slots_per_base=2,
        capacity_basis="项目规划假设",
        specs=[
            {
                "id": "AI8",
                "kind": "AI",
                "model": "功能规格AI-8",
                "channels": 8,
                "electrical": "4～20mA",
                "basis": "容量假设",
                "status": "functional_proposal",
            }
        ],
        bindings=[
            {
                "group_id": g.id,
                "spec_id": "AI8",
                "partition": g.independence,
                "branch": g.independence,
                "note": "分开独立性",
            }
            for g in groups
            if g.kind == "AI" or g.alternative_io
        ],
        power="双路待核算",
        network="分区待ICD",
        redundancy="独立测量分开",
        freeze_items=[],
    )


def test_actual_input_preserves_tables_without_fixed_headers():
    c = read_hardware_strategy(ROOT / "stages/stages-3/input.docx")
    assert len(c.facts) > 300
    assert any("MCSF" in f.text for f in c.facts)
    gs = source_groups(c)
    assert sum(len(g["sources"]) for g in gs) == len(c.facts)
    assert len({g["section"] for g in gs}) > 10


def test_plan_reports_all_missing_duplicate_and_unknown_assignments():
    groups = [{"id": f"G{i:03}", "section": f"章节{i}"} for i in range(1, 105)]
    plan = InterfacePlan(summary="分工", system="系统", principles=[], jobs=[
        dict(id="J1", title="测量", scope="测量", group_ids=["G033", "G034", "G999"], context_group_ids=["G001", "G998"]),
        dict(id="J1", title="控制", scope="控制", group_ids=["G033"]),
    ])
    original = plan.model_dump()
    with pytest.raises(DomainError) as caught:
        validate_plan(plan, groups)
    details = json.loads(caught.value.repair_feedback.split("\n", 1)[1])
    assert len(details["required_group_ids"]) == 104
    assert len(details["missing"]) == 102 and "G001" in details["missing"]
    assert details["missing_groups"][0] == {"id": "G001", "section": "章节1"}
    assert details["duplicates"] == {"G033": 2}
    assert details["duplicate_assignments"]["G033"] == ["jobs.0.group_ids", "jobs.1.group_ids"]
    assert details["unknown"] == ["G999"] and details["duplicate_job_ids"] == {"J1": 2}
    assert details["unknown_context_group_ids"] == {"jobs.0.context_group_ids": ["G998"]}
    assert plan.model_dump() == original  # Diagnostics never fill or reassign model output.


def test_ledger_feedback_aggregates_coverage_and_exact_invalid_point_location():
    first, second = group(), group("B", kind="software", alternative="DI")
    second["points"][0].update(tag=first["points"][0]["tag"], refs=["P999"])
    ledger = InterfaceLedger(summary="接口", groups=[first, second], covered_group_ids=["G2", "G2", "G999"], open_items=[])
    with pytest.raises(DomainError) as caught:
        validate_ledger(ledger, ["G1", "G2"], {"P1"})
    errors = json.loads(caught.value.repair_feedback.split("\n", 1)[1])["errors"]
    assert errors[0]["missing"] == ["G1"] and errors[0]["duplicates"] == {"G2": 2}
    assert errors[0]["unknown"] == ["G999"]
    assert any(e["field"] == "groups.1.points.0.refs" and e["unknown"] == ["P999"] for e in errors)
    assert any(e["field"] == "groups.1.alternative_io" for e in errors)
    assert errors[-1]["duplicates"] == {"A-DP": ["A", "B"]}


def test_merge_feedback_identifies_original_points_parameters_and_missing_refs():
    from apps.orchestrator.hardware_workbook import WorkbookExecution

    first, second = group(), group("B")
    first["points"].append({**first["points"][0], "tag": "A-TEMP"})
    second["points"][0].update(tag="A-DP", refs=["P2"])
    original = InterfaceLedger(summary="", groups=[first, second], covered_group_ids=[], open_items=[]).groups
    changed = copy.deepcopy(original[0])
    changed.purpose = "错误改写"
    changed.points.pop()
    with pytest.raises(DomainError) as caught:
        validate_merge_repair(original, [changed], {"A-DP": ["A", "B"]})
    errors = json.loads(caught.value.repair_feedback.split("\n", 1)[1])["errors"]
    assert errors[0]["changed_parameters"]["purpose"] == {"expected": first["purpose"], "received": "错误改写"}
    assert errors[0]["missing_unchanged_points"] == [original[0].points[1].model_dump()]
    assert errors[1]["tag"] == "A-DP" and errors[1]["missing_refs"] == ["P2"]
    assert original[0].purpose == first["purpose"] and len(original[0].points) == 2
    executor = object.__new__(WorkbookExecution)
    payload, instruction = executor.repair_request(LedgerRepair, {}, "合并重复项", {}, caught.value.repair_feedback)
    assert '"A": ["A-TEMP"]' in instruction and "这些组不得整体删除" in instruction
    assert payload["validation_error"] == caught.value.repair_feedback


def test_allocator_mutual_exclusion_protection_and_independence():
    ledger = InterfaceLedger(
        summary="通风",
        covered_group_ids=["G1"],
        open_items=[],
        groups=[
            group(),
            group("B", independence="C2"),
            group("C", kind="communication", alternative="AI"),
            group("D", kind="software"),
            group("E", kind="protection"),
            group("F", status="conditional"),
        ],
    )
    t = topology(ledger.groups)
    validate_topology(t, ledger.groups, [])
    rows, modules, checks = allocate(ledger.groups, t, 20)
    assert sum(r["base"] for r in rows) == 2
    assert sum(r["upper"] for r in rows) == 4
    assert rows[0]["module"] != rows[1]["module"]
    assert rows[0]["module"] == rows[2]["module"]
    assert rows[0]["module"] == rows[5]["module"]
    assert rows[0]["cabinet"] == rows[1]["cabinet"]
    assert rows[0]["branch"] != rows[1]["branch"]
    assert all(not r["address"] for r in rows if r["kind"] in {"software", "protection"})
    assert len({r["address"] for r in rows if r["upper"]}) == 4
    assert all(m["used"] + m["spare"] == m["capacity"] for m in modules)
    bad = copy.deepcopy(ledger)
    bad.groups.append(bad.groups[0])
    with pytest.raises(DomainError):
        validate_ledger(bad, ["G1"], {"P1"})
    t.specs[0].status = "supplied"
    with pytest.raises(DomainError):
        validate_topology(t, ledger.groups, [])


def test_compiled_cabinets_exceed_model_limit_and_survive_json_reload():
    from pydantic import ValidationError

    from packages.adapters.hardware_workbook import make_result
    from packages.contracts.hardware import (
        HardwareCompiledDecision,
        HardwareDecision,
        HardwareInput,
        HardwareResult,
    )

    groups = InterfaceLedger(summary="", groups=[group(f"A{i}", independence=f"C{i}") for i in range(43)], covered_group_ids=[], open_items=[]).groups
    design = topology(groups)
    design.modules_per_branch = design.branches_per_cabinet = 1
    plan = InterfacePlan(summary="", system="通风系统", principles=[], jobs=[dict(id="J1", title="", scope="", group_ids=[])])
    result = make_result("通风系统", HardwareInput(name="原文", sha256="a" * 64, facts=[], signals=[]), [], plan, groups, design, WorkbookReview(summary="", verdict="pass", findings=[]), [], 0)
    assert len(result.decision.cabinets) == 43
    assert HardwareResult.model_validate_json(result.model_dump_json()).decision == result.decision
    with pytest.raises(ValidationError):
        HardwareDecision.model_validate(result.decision.model_dump())
    legacy = HardwareDecision(schema_version="1.0", summary="", cabinets=[], groups=[])
    assert HardwareCompiledDecision.model_validate(legacy).model_dump() == legacy.model_dump()


def test_export_failure_resumes_completed_workbook_without_new_model_calls(tmp_path, monkeypatch):
    from io import BytesIO

    from docx import Document

    from apps.orchestrator.hardware import HardwareEngine

    fake = WorkbookFake()
    original = HardwareEngine.publish

    async def broken_publish(self, run_id, result):
        raise ValueError("模拟工作簿投影失败")

    monkeypatch.setattr(HardwareEngine, "publish", broken_publish)
    document = Document()
    document.add_heading("通风控制策略方案", 0)
    document.add_heading("测量接口", 1)
    document.add_paragraph("测点 HVAC-DP：通风压差经现场变送器采集，用于控制许可。")
    document.add_heading("控制与保护边界", 1)
    document.add_paragraph("保护状态只读输入，不生成保护动作。")
    content = BytesIO()
    document.save(content)
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)) as client:
        task = client.post("/api/v1/hardware/tasks", json={"schema_version": "1.0", "project": "导出恢复"}, headers=headers(client, uid())).json()["task_id"]
        source = upload(client, task, content.getvalue(), "通风控制策略方案.docx")
        run_id = start(client, task, source, workflow="hardware-workbook-v2")
        run = wait(client, run_id)
        assert run["status"] == "interrupted" and run["recoverable"], run
        assert run["error_code"] == "HARDWARE_INTERNAL_ERROR"
        engine = client.app.state.hardware
        saved = copy.deepcopy(engine.store.get(run_id, kind="run")["data"]["checkpoints"])
        assert all(cp["state"] == "completed" for cp in saved.values())
        count = len(fake.calls)
        # Old records marked nonrecoverable must also become recoverable after a code fix.
        engine.update(run_id, status="failed", recoverable=False)
        monkeypatch.setattr(HardwareEngine, "publish", original)
        response = client.post(f"/api/v1/hardware/runs/{run_id}/recover", json={"schema_version": "1.0"}, headers=headers(client, uid()))
        assert response.status_code == 202, response.text
        final = wait(client, run_id)
        assert final["status"] == "completed", final
        assert len(fake.calls) == count
        assert engine.store.get(run_id, kind="run")["data"]["checkpoints"] == saved


def test_topology_feedback_reports_every_missing_binding_and_wrong_spec():
    from apps.orchestrator.hardware_workbook import WorkbookExecution

    groups = InterfaceLedger(summary="", groups=[group(), group("B"), group("C", kind="software")], covered_group_ids=[], open_items=[]).groups
    value = topology(groups)
    value.bindings = [value.bindings[0], value.bindings[0].model_copy(update={"spec_id": "UNKNOWN"}), value.bindings[0].model_copy(update={"group_id": "C"})]
    with pytest.raises(DomainError) as caught:
        validate_topology(value, groups, [])
    errors = json.loads(caught.value.repair_feedback.split("\n", 1)[1])["errors"]
    assert errors[0]["missing"] == ["B"] and errors[0]["unknown"] == ["C"]
    assert errors[0]["duplicates"] == {"A": 2}
    assert errors[1]["field"] == "bindings.1.spec_id" and errors[1]["received_kind"] is None
    assert errors[1]["compatible_spec_ids"] == ["AI8"]
    executor = object.__new__(WorkbookExecution)
    _, instruction = executor.repair_request(HardwareTopology, {}, "硬件规划", value.model_dump(), caught.value.repair_feedback)
    assert '["B"]' in instruction and "不得把物理组改成软件或保护类型" in instruction
    assert '"compatible_spec_ids": ["AI8"]' in instruction and "必须实际修改对应group_id的绑定" in instruction


def test_review_feedback_identifies_invalid_finding_and_conflicting_verdict():
    groups = InterfaceLedger(summary="", groups=[group()], covered_group_ids=[], open_items=[]).groups
    value = WorkbookReview(summary="审核", verdict="pass", findings=[dict(id="F1", severity="major", group_ids=["MISSING"], refs=["P999"], reason="问题", action="修订")])
    with pytest.raises(DomainError) as caught:
        validate_review(value, groups, {"P1"})
    errors = json.loads(caught.value.repair_feedback.split("\n", 1)[1])["errors"]
    assert errors[0]["field"] == "findings.0" and errors[0]["unknown_group_ids"] == ["MISSING"]
    assert errors[0]["unknown_refs"] == ["P999"]
    assert errors[1]["expected"] == "revise" and errors[1]["major_finding_ids"] == ["F1"]


def test_hardware_review_locates_unique_group_from_tag_or_source():
    first, second = [SignalGroup.model_validate(group(key)) for key in ("A", "B")]
    second.points[0].refs = ["P2"]
    review = WorkbookReview(summary="审核", verdict="revise", findings=[
        dict(id="F1", severity="major", group_ids=[], refs=["`P1`"], reason="问题", action="修订"),
        dict(id="F2", severity="major", group_ids=[" B-DP "], refs=["P2"], reason="问题", action="修订"),
    ])
    validate_review(review, [first, second], {"P1", "P2"})
    assert [(f.group_ids, f.refs) for f in review.findings] == [(["A"], ["P1"]), (["B"], ["P2"])]
    second.points[0].refs.append("P1")
    review.findings[0].group_ids = []
    review.findings[1].refs = []
    with pytest.raises(DomainError) as caught:
        validate_review(review, [first, second], {"P1", "P2"})
    errors = json.loads(caught.value.repair_feedback.split("\n", 1)[1])["errors"]
    assert errors[0]["groups_by_source"] == {"P1": ["A", "B"]}
    assert errors[1]["empty_refs"]


class WorkbookFake(HardwareFakeClient):
    async def strategy_prompt(self, session, role, payload, schema, instruction):
        if schema.__module__ != "packages.contracts.hardware_workbook":
            return await super().strategy_prompt(session, role, payload, schema, instruction)
        self.calls.append((role, payload))
        if schema is InterfacePlan:
            return InterfacePlan(
                summary="通风分工",
                system="通风系统",
                principles=["独立保护不入普通I/O"],
                jobs=[
                    {
                        "id": "J1",
                        "title": "通风接口",
                        "scope": "通风测量",
                        "group_ids": [g["id"] for g in payload["source_groups"]],
                    }
                ],
            )
        if schema is InterfaceLedger:
            value = group()
            value["points"][0]["refs"] = [payload["sources"][0]["id"]]
            values = [value]
            if payload.get("project") == "浏览器新版硬件展示":
                value["points"] = [
                    {
                        **value["points"][0],
                        "tag": f"HVAC-DP-{i:03}",
                        "name": f"通风压差测量{i}",
                        "device": f"通风机房压差变送器{i}",
                    }
                    for i in range(1, 31)
                ]
                for key, kind, alternative, status, count in [
                    ("B", "communication", "AI", "source", 2),
                    ("C", "software", None, "expanded", 2),
                    ("D", "protection", None, "source", 1),
                    ("E", "AI", None, "conditional", 1),
                ]:
                    extra = group(key, kind=kind, alternative=alternative, status=status)
                    extra["direction"] = (
                        "internal"
                        if kind == "software"
                        else "output"
                        if kind == "protection"
                        else "input"
                    )
                    extra["points"] = [
                        {
                            **extra["points"][0],
                            "tag": f"{key}-POINT-{i}",
                            "name": f"{key}类信号{i}",
                            "refs": value["points"][0]["refs"],
                        }
                        for i in range(count)
                    ]
                    values.append(extra)
            return InterfaceLedger(
                summary="通风接口展开",
                groups=values,
                covered_group_ids=payload["job"]["group_ids"],
                open_items=[],
            )
        if schema is HardwareTopology:
            return topology(
                InterfaceLedger(
                    summary="",
                    groups=payload["interface_groups"],
                    covered_group_ids=[],
                    open_items=[],
                ).groups
            )
        if schema is WorkbookReview:
            return WorkbookReview(summary="独立核对无内容错误", verdict="pass", findings=[])
        raise AssertionError(schema)


def test_workbook_plan_receives_missing_groups_and_repairs_in_same_run(tmp_path):
    from io import BytesIO

    from docx import Document

    class PartialPlan(WorkbookFake):
        plans = 0
        ledgers = 0

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema is InterfacePlan:
                self.plans += 1
                if self.plans == 1:
                    value.jobs[0].group_ids = [payload["source_groups"][-1]["id"]] * 2
                else:
                    details = json.loads(payload["validation_error"].split("\n", 1)[1])
                    assert len(details["missing"]) == len(payload["source_groups"]) - 1
                    assert details["missing_groups"][0]["section"]
                    assert json.dumps(details["missing"], ensure_ascii=False) in instruction
                    assert details["duplicates"] == {payload["source_groups"][-1]["id"]: 2}
                    assert len(payload["previous_invalid_output"]["jobs"][0]["group_ids"]) == 2
            elif schema is InterfaceLedger:
                self.ledgers += 1
                if self.ledgers == 1:
                    value.covered_group_ids = [g.id for g in value.groups]
                else:
                    assert "绝不是本次新建的groups[].id" in instruction
                    assert json.dumps(payload["job"]["group_ids"], ensure_ascii=False) in instruction
                    assert payload["previous_invalid_output"]["groups"] == value.model_dump()["groups"]
            return value

    fake = PartialPlan()
    document = Document()
    document.add_heading("通风控制策略方案", 0)
    document.add_heading("测量接口", 1)
    document.add_paragraph("测点 HVAC-DP：通风压差经现场变送器采集，用于控制许可。")
    document.add_heading("控制与保护边界", 1)
    document.add_paragraph("保护状态只读输入，不生成保护动作。")
    content = BytesIO()
    document.save(content)
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)) as client:
        task = client.post("/api/v1/hardware/tasks", json={"schema_version": "1.0", "project": "接口覆盖修复"}, headers=headers(client, uid())).json()["task_id"]
        source = upload(client, task, content.getvalue(), "通风控制策略方案.docx")
        run_id = start(client, task, source, workflow="hardware-workbook-v2")
        final = wait(client, run_id)
        assert final["status"] == "completed", final
        assert fake.plans == 2 and fake.ledgers == 2 and final["run_id"] == run_id
        cp = client.app.state.hardware.store.get(run_id, kind="run")["data"]["checkpoints"]["workbook/plan"]
        assert cp["attempt"] == 1 and cp["state"] == "completed"
        assert cp["prior_attempts"][0]["returned_output"]["jobs"][0]["group_ids"] == [cp["base_payload"]["source_groups"][-1]["id"]] * 2


@pytest.mark.parametrize("retry_legacy_run", [False, True])
def test_cross_job_duplicate_tag_is_repaired_before_topology(
    tmp_path, monkeypatch, retry_legacy_run
):
    from io import BytesIO

    from docx import Document

    from apps.orchestrator import hardware_workbook

    class SharedSignalFake(WorkbookFake):
        def __init__(self):
            super().__init__()
            self.repairs = 0

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            if schema is InterfacePlan:
                self.calls.append((role, payload))
                groups = [g["id"] for g in payload["source_groups"]]
                assert len(groups) >= 2
                return InterfacePlan(
                    summary="测量与通信分工",
                    system="通风系统",
                    principles=["现场测量与外部读取分别说明"],
                    jobs=[
                        dict(id="J1", title="仪表", scope="现场测量", group_ids=groups[:-1]),
                        dict(id="J2", title="通信", scope="外部读取", group_ids=groups[-1:]),
                    ],
                )
            if schema is InterfaceLedger:
                self.calls.append((role, payload))
                job = payload["job"]
                ref = payload["sources"][-1]["id"]
                value = group(job["id"], kind="AI" if job["id"] == "J1" else "communication")
                value["points"][0].update(tag="SHARED-DP", refs=[ref])
                if job["id"] == "J2":
                    value["points"].append({**value["points"][0], "tag": "REMOTE-QUALITY"})
                return InterfaceLedger(
                    summary=job["title"], groups=[value], covered_group_ids=job["group_ids"],
                    open_items=[],
                )
            if schema is LedgerRepair:
                self.calls.append((role, payload))
                self.repairs += 1
                assert payload["tag_conflicts"] == {"SHARED-DP": ["J1", "J2"]}
                first, second = copy.deepcopy(payload["affected_groups"])
                self.refs = set(first["points"][0]["refs"] + second["points"][0]["refs"])
                assert self.refs == {f["id"] for f in payload["sources"]}
                repeated = second["points"].pop(0)
                if self.repairs > 1:
                    assert "必须保留SHARED-DP及其原文引用" in payload["validation_error"]
                    assert payload["previous_invalid_output"]["replacements"]
                    first["points"][0]["refs"] += repeated["refs"]
                return LedgerRepair(
                    summary="合并测量来源引用",
                    replacements=[first, second],
                    remove_group_ids=[],
                    open_items=[],
                )
            return await super().strategy_prompt(session, role, payload, schema, instruction)

    document = Document()
    document.add_heading("通风设备控制策略方案", 0)
    document.add_heading("仪表采集", 1)
    document.add_paragraph("测点 SHARED-DP·通风机房压差经现场变送器采集，用于控制许可。")
    document.add_heading("外部通信", 1)
    document.add_paragraph("外部监控通过通信读取同一压差测量及独立诊断状态。")
    content = BytesIO()
    document.save(content)
    fake = SharedSignalFake()
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)) as c:
        task = c.post(
            "/api/v1/hardware/tasks",
            json={"schema_version": "1.0", "project": "通风系统"},
            headers=headers(c, uid()),
        ).json()["task_id"]
        source = upload(c, task, content.getvalue(), "通风控制策略方案.docx")
        original = None
        if retry_legacy_run:

            def legacy_validate(ledger, groups, sources, **kwargs):
                if kwargs.get("allow_duplicate_tags") and hardware_workbook.duplicate_tags(
                    ledger.groups
                ):
                    raise DomainError("STRATEGY_COVERAGE_INVALID", "接口展开存在重复Tag。", 503)
                validate_ledger(ledger, groups, sources)

            with monkeypatch.context() as legacy:
                legacy.setattr(hardware_workbook, "validate_ledger", legacy_validate)
                original = wait(c, start(c, task, source, workflow="hardware-workbook-v2"))
            assert original["status"] == "failed"
            assert len(fake.calls) == 3
            fake.calls.clear()

        result = wait(c, start(c, task, source, workflow="hardware-workbook-v2"))
        assert result["status"] == "completed", result
        assert [role for role, _ in fake.calls] == (
            ([] if retry_legacy_run else ["hardware-design", "hardware-interface", "hardware-interface"])
            + ["hardware-interface", "hardware-interface", "hardware-capability", "hardware-audit"]
        )
        store = c.app.state.hardware.store
        checkpoints = store.get(result["run_id"], kind="run")["data"]["checkpoints"]
        assert checkpoints["workbook/merge-repair"]["attempt"] == 1
        if original:
            for key in ("workbook/plan", "workbook/author/J1", "workbook/author/J2"):
                assert checkpoints[key]["reused_from_run"] == original["run_id"]
        version = c.get(f"/api/v1/hardware/tasks/{task}/versions/{result['version_id']}").json()
        workbook = version["result"]["workbook"]
        rows = {r["tag"]: r for r in workbook["rows"]}
        assert len(workbook["rows"]) == 2
        assert rows["SHARED-DP"]["address"]
        assert set(rows["SHARED-DP"]["refs"]) == fake.refs
        assert rows["REMOTE-QUALITY"]["kind"] == "communication"
        assert not rows["REMOTE-QUALITY"]["address"]


def test_oversized_workbook_review_preserves_all_input_fields_and_source_order():
    ledger = [SignalGroup.model_validate(group(key)).model_dump() for key in ("A", "B")]
    rows = [["S1", "甲", "第一条"], ["S2", "乙", "第二条"], ["S3", "甲", "第三条"]]
    bindings = [
        {
            "group_id": f"G{i}", "spec_id": "AI8", "partition": f"C1-{i}",
            "enclosure": "CAB-A", "branch": "输入", "note": "沿用原文",
        }
        for i in range(100)
    ]
    original = {
        "interface_groups": ledger,
        "sources": {"columns": ["id", "section", "text"], "rows": rows},
        "hardware_topology": {"controller": "功能规格", "bindings": bindings},
    }
    regular, instruction = prepare_workbook_review(original, 480_000)
    assert regular is original
    packed, packed_instruction = prepare_workbook_review(original, 1)
    assert packed_instruction.startswith(instruction)
    view = packed["interface_groups"]
    restored = [dict(zip(view["columns"], row, strict=True)) for row in view["rows"]]
    for entry in restored:
        entry["points"] = [
            dict(zip(view["point_columns"], point, strict=True)) for point in entry["points"]
        ]
    assert restored == ledger
    assert [
        [source_id, part["section"], text]
        for part in packed["sources"]["sections"]
        for source_id, text in part["rows"]
    ] == rows
    topology = packed["hardware_topology"]
    assert topology["controller"] == "功能规格"
    assert "hardware_topology.bindings.rows" in packed_instruction
    table = topology["bindings"]
    assert [dict(zip(table["columns"], row, strict=True)) for row in table["rows"]] == bindings

    def request_size(payload, instruction):
        return len(json.dumps(
            request(payload, WorkbookReview, instruction), ensure_ascii=False, separators=(",", ":")
        ).encode())

    budget = request_size(packed, packed_instruction)
    previous = {**packed, "hardware_topology": original["hardware_topology"]}
    assert request_size(previous, packed_instruction.split("\nhardware_topology", 1)[0]) > budget
    assert prepare_workbook_review(original, budget) == (packed, packed_instruction)


@pytest.mark.parametrize(
    "connection_failures,budget_failure", [(0, False), (1, False), (2, False), (0, True)]
)
def test_new_default_workflow_publishes_one_workbook_and_reuses(
    tmp_path, monkeypatch, connection_failures, budget_failure
):
    # This full-workbook fixture exercises publishing/reuse with a large model;
    # its capacity must not depend on private deployment configuration.
    review_budget = 1 if budget_failure else 480_000
    monkeypatch.setattr(
        "apps.orchestrator.hardware_workbook.WorkbookExecution.context_limit_bytes",
        lambda _, schema: review_budget if schema is WorkbookReview else 480_000,
    )
    class ConnectionFailureFake(WorkbookFake):
        def __init__(self):
            super().__init__()
            self.topology_sessions = []

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            if schema is HardwareTopology:
                self.topology_sessions.append(session)
                if len(self.topology_sessions) <= connection_failures:
                    self.calls.append((role, payload))
                    raise OpenCodeClient.agent_error({
                        "name": "APIError",
                        "data": {"isRetryable": True, "message": "socket closed"},
                    })
            return await super().strategy_prompt(session, role, payload, schema, instruction)

    fake = ConnectionFailureFake()
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)) as c:
        task = c.post(
            "/api/v1/hardware/tasks",
            json={"schema_version": "1.0", "project": "通用物理设计"},
            headers=headers(c, uid()),
        ).json()["task_id"]
        source = c.post(
            f"/api/v1/hardware/tasks/{task}/sources",
            data={"kind": "strategy"},
            files={"files": ("input.docx", (ROOT / "stages/stages-3/input.docx").read_bytes())},
            headers=headers(c, uid()),
        ).json()
        response = c.post(
            f"/api/v1/hardware/tasks/{task}/runs",
            json={"schema_version": "1.0", "source_id": source["source_id"]},
            headers=headers(c, uid()),
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        r = wait(c, run_id)
        if budget_failure:
            assert r["error_code"] == "STRATEGY_CONTEXT_BUDGET"
            assert r["recoverable"]
            assert len(fake.calls) == 3
            review_budget = 480_000
            resumed = c.post(
                f"/api/v1/hardware/runs/{run_id}/recover",
                json={"schema_version": "1.0"},
                headers=headers(c, uid()),
            )
            assert resumed.status_code == 202, resumed.text
            assert resumed.json()["run_id"] == run_id
            r = wait(c, run_id)
        cp = c.app.state.hardware.store.get(run_id, kind="run")["data"]["checkpoints"]
        if connection_failures:
            first, second = fake.topology_sessions
            assert first != second
            assert cp["workbook/topology"]["infra_retries"][0]["session"] == first
            assert fake.calls[2][1] == fake.calls[3][1], "reuse the frozen topology input"
        if connection_failures == 2:
            assert r["status"] == "failed" and r["error_code"] == "AGENT_INFRA_RETRYABLE"
            assert "模型服务连接中断" in r["error"]
            assert cp["workbook/author/J1"]["state"] == "completed"
            return
        assert r["status"] == "completed", r
        version = c.get(f"/api/v1/hardware/tasks/{task}/versions/{r['version_id']}").json()
        assert len(version["artifacts"]) == 1
        assert version["result"]["workbook"]["protocol"] == "hardware-workbook-v2"
        content = c.get(version["artifacts"][0]["download_url"]).content
        import io

        w = load_workbook(io.BytesIO(content), read_only=True)
        assert len(w.sheetnames) == 16
        assert "Tag" in list(next(w["14_下一阶段接口"].values))
        assert w["01_物理IO分配表"].max_row == 2
        from packages.adapters.detail_input import parse_source

        parsed = parse_source(content, "hardware.xlsx", "io")
        assert sum("Tag" in row for rs in parsed["tables"].values() for row in rs) == 1
        config = parse_source(content, "hardware.xlsx", "diagram")
        assert any("CAB-" in p["text"] for p in config["pages"])
        assert len(fake.calls) == 4 + connection_failures


def test_explicit_per_point_partition_expands_without_allocating_extra_cabinets():
    from packages.contracts.hardware_workbook import SignalGroup

    data = group()
    data["points"].append({**data["points"][0], "tag": "SECOND-DP"})
    g = SignalGroup.model_validate(data)
    t = topology([g])
    t.bindings[0].partition = "TEMP-{point.tag}"
    rows, modules, _ = allocate([g], t, None)
    assert rows[0]["module"] != rows[1]["module"]
    assert rows[0]["cabinet"] == rows[1]["cabinet"]
    assert all("{" not in m["partition"] for m in modules)


def test_assembled_ledger_does_not_inherit_per_author_limit():
    from packages.contracts.hardware_workbook import LedgerAssembly

    values = []
    for i in range(103):
        data = group(str(i))
        data["points"][0]["tag"] = f"UNIT-{i}-DP"
        values.append(data)
    assembled = LedgerAssembly(
        summary="多专业合并", groups=values, covered_group_ids=["G1"], open_items=[]
    )
    validate_ledger(assembled, ["G1"], {"P1"})
    assert len(assembled.groups) == 103
    with pytest.raises(ValueError):
        InterfaceLedger(
            summary="单一调用上限仍保留", groups=values, covered_group_ids=["G1"], open_items=[]
        )


def test_strategy_parser_accepts_generic_control_logic_title(tmp_path):
    from docx import Document

    path = tmp_path / "逻辑设计.docx"
    doc = Document()
    doc.add_heading("电气系统控制逻辑方案", 0)
    doc.add_paragraph("两台柴油机断路器按许可顺序控制，闭合前确认就绪、同期及无保护闭锁。")
    doc.add_paragraph(
        "测量输入包括母线电压、频率及每台设备就绪、故障反馈；外部保护仅作隔离只读监视。" * 12
    )
    doc.save(path)
    card = read_hardware_strategy(path)
    assert card.facts and card.sha256
