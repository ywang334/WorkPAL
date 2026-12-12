"""Bounded, recoverable ledger authors -> topology -> deterministic allocation -> review."""

import asyncio
import json

from apps.orchestrator.specialist_execution import SpecialistExecution
from packages.adapters.hardware_harness import (
    AUTHOR,
    MERGE_REPAIR,
    PLAN,
    PROTOCOL,
    REPAIR,
    TOPOLOGY,
    duplicate_tags,
    fail,
    prepare_workbook_review,
    request,
    source_groups,
    validate_ledger,
    validate_merge_repair,
    validate_plan,
    validate_review,
    validate_topology,
)
from packages.adapters.hardware_workbook import allocate, make_result
from packages.adapters.requirements_json import document_context_budget
from packages.contracts.hardware import HardwareEvent, HardwareRun, HardwareStep
from packages.contracts.hardware_workbook import (
    HardwareTopology,
    InterfaceLedger,
    InterfacePlan,
    LedgerAssembly,
    LedgerRepair,
    WorkbookReview,
)


class WorkbookExecution(SpecialistExecution):
    execution_protocol = PROTOCOL
    run_type, step_type, event_type = HardwareRun, HardwareStep, HardwareEvent
    request_builder = staticmethod(request)
    instructions = {}

    def __init__(self, engine):
        self.db, self.store, self.client, self.timeout = (
            engine.db,
            engine.store,
            engine.client,
            engine.timeout,
        )
        self.slots = asyncio.Semaphore(4)
        self.uncertain = False

    def context_limit_bytes(self, schema):
        return document_context_budget()

    def repair_request(self, schema, payload, instruction, returned_output, error):
        payload, instruction = super().repair_request(schema, payload, instruction, returned_output, error)
        if schema in {InterfacePlan, InterfaceLedger, LedgerRepair, HardwareTopology}:
            try:
                details = json.loads(error.split("\n", 1)[1])
            except (IndexError, ValueError):
                return payload, instruction
            missing = details.get("missing", [])
            if schema is InterfacePlan and missing:
                instruction += (
                    "\n当前jobs.*.group_ids仍遗漏这些具体原文组：" + json.dumps(missing, ensure_ascii=False)
                    + "。必须把每个遗漏编号实际写入一个相关job的group_ids数组，保留其他有效分工。"
                    "即使该组只是目录条目、标题或边界说明，也必须主分配；不要只声称覆盖，"
                    "不要仅放context_group_ids，不要求为目录新增物理点。返回完整分工JSON。"
                )
            if schema is InterfaceLedger:
                coverage = next((item for item in details.get("errors", []) if item.get("field") == "covered_group_ids"), None)
                if coverage:
                    instruction += (
                        "\ncovered_group_ids引用的是冻结原文组job.group_ids，绝不是本次新建的groups[].id。"
                        "本次covered_group_ids必须完整返回：" + json.dumps(coverage["expected"], ensure_ascii=False)
                        + "。不要增删原文组编号；保留有效groups、points和refs，返回完整接口JSON。"
                    )
            if schema is LedgerRepair:
                missing = {item["group_id"]: [p["tag"] for p in item["missing_unchanged_points"]]
                           for item in details.get("errors", []) if item.get("missing_unchanged_points")}
                if missing:
                    instruction += (
                        "\n以下是被误删或改动的无冲突信号，必须按validation_error中的原始字段恢复到原组："
                        + json.dumps(missing, ensure_ascii=False)
                        + "。这些组不得整体删除。保留其原组参数与点字段，仅合并真正重复的行。"
                    )
            if schema is HardwareTopology:
                coverage = next((item for item in details.get("errors", []) if item.get("field") == "bindings.*.group_id"), None)
                if coverage:
                    instruction += (
                        "\nbindings仍缺少以下必须绑定的物理/备选组：" + json.dumps(coverage["missing"], ensure_ascii=False)
                        + "。请实际补齐每组的spec_id、partition等字段，保留其他正确绑定。"
                        "unknown/duplicates中的绑定须按validation_error修正，不得把物理组改成软件或保护类型规避覆盖。"
                    )
                wrong_specs = [{key: item[key] for key in ("group_id", "spec_id", "expected_kind", "received_kind", "compatible_spec_ids")}
                               for item in details.get("errors", []) if "expected_kind" in item]
                if wrong_specs:
                    instruction += (
                        "\n以下绑定的spec_id类型错误，必须实际修改对应group_id的绑定：" + json.dumps(wrong_specs, ensure_ascii=False)
                        + "。从compatible_spec_ids中按电气、容量及独立性要求选择匹配规格；没有合格规格则补充功能规格。"
                        "DO不能绑定DI规格，AO不能绑定AI规格；不得仅修改summary或改写接口组类型。保留其他有效内容，返回完整硬件规划JSON。"
                    )
        return payload, instruction

    async def stage(self, run_id, key, role, title, payload, schema, instruction, validator):
        cp = self.store.get(run_id, kind="run")["data"]["checkpoints"].get(key)
        if cp:
            payload = cp.get("base_payload", cp["payload"])
            instruction = cp.get("base_instruction", cp["instruction"])
        async with self.slots:
            if self.uncertain and (
                not cp or cp["state"] not in {"requested", "unknown", "completed"}
            ):
                from packages.domain.core import DomainError

                raise DomainError("RESULT_UNKNOWN", "原请求待确认，后续任务暂停。", 503)
            try:
                return await self.call(
                    run_id, key, role, title, payload, schema, validator, instruction=instruction
                )
            except Exception as e:
                if isinstance(e, TimeoutError) or getattr(e, "code", None) in {
                    "RESULT_UNKNOWN",
                    "OPENCODE_TIMEOUT",
                }:
                    self.uncertain = True
                raise


async def run_workbook(engine, run_id, card, catalog, start, project):
    x = WorkbookExecution(engine)
    groups = source_groups(card)
    gm = {g["id"]: g for g in groups}
    common = {
        "project": project,
        "source": {"name": card.name, "sha256": card.sha256},
        "information": start.information,
        "supplied_interfaces": [i.model_dump() for i in start.interfaces],
        "supplied_catalog": [c.model_dump() for c in catalog],
        "constraints": {
            "spare_percent": start.spare_percent,
            "cabinet_width_mm": start.cabinet_width_mm,
        },
    }
    plan = await x.stage(
        run_id,
        "workbook/plan",
        "hardware-design",
        "接口分工与边界规划",
        {**common, "source_groups": groups},
        InterfacePlan,
        PLAN,
        lambda v: validate_plan(v, groups),
    )
    engine.update(
        run_id,
        stage="parallel",
        event=(
            "按对象并发展开接口",
            f"{len(plan.jobs)}个专业范围，最多4路并发；通信/内部/保护分列。",
        ),
    )

    async def author(job):
        ids = list(dict.fromkeys([*job.group_ids, *job.context_group_ids]))
        sources = [s for i in ids for s in gm[i]["sources"]]
        return await x.stage(
            run_id,
            "workbook/author/" + job.id,
            "hardware-interface",
            job.title,
            {
                **common,
                "job": job.model_dump(),
                "other_jobs": [
                    {"title": j.title, "scope": j.scope} for j in plan.jobs if j.id != job.id
                ],
                "principles": plan.principles,
                "sources": sources,
            },
            InterfaceLedger,
            AUTHOR,
            lambda v: validate_ledger(v, job.group_ids, {s["id"] for s in sources}),
        )

    tasks = [asyncio.create_task(author(j)) for j in plan.jobs]
    try:
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    except asyncio.CancelledError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    errors = [e for e in outcomes if isinstance(e, BaseException)]
    if errors:
        raise errors[0]
    ledger = [g for value in outcomes for g in value.groups]
    source_ids = {s.id for s in card.facts}
    merged = LedgerAssembly(
        summary="接口合并", groups=ledger, open_items=[], covered_group_ids=list(gm)
    )
    validate_ledger(merged, list(gm), source_ids, allow_duplicate_tags=True)
    open_items = [i for v in outcomes for i in v.open_items]

    async def repair_ledger(ledger, affected, key, title, context, instruction, check=None):
        def apply(patch):
            replaced = {g.id for g in patch.replacements}.union(patch.remove_group_ids)
            return [g for g in ledger if g.id not in replaced] + patch.replacements

        def validate_repair(patch):
            removed = set(patch.remove_group_ids)
            existing = {g.id for g in ledger}
            replaced = {g.id for g in patch.replacements}
            if removed - existing:
                fail("不能删除不存在的接口组。")
            if removed - affected or (replaced & existing) - affected:
                fail("定向修订不可改写未被定位的既有接口组。")
            candidate = apply(patch)
            validate_ledger(
                LedgerAssembly(
                    summary="修订", groups=candidate, open_items=[], covered_group_ids=list(gm)
                ),
                list(gm),
                source_ids,
            )
            if check:
                check(candidate)

        patch = await x.stage(
            run_id,
            key,
            "hardware-interface",
            title,
            {
                **context,
                "affected_groups": [g.model_dump() for g in ledger if g.id in affected],
                "existing_group_ids": [g.id for g in ledger],
            },
            LedgerRepair,
            instruction,
            validate_repair,
        )
        return apply(patch), patch.open_items

    adopted = engine.store.get(run_id, kind="run")["data"].get("adopted_ledger")
    if adopted:
        if adopted["input_sha256"] != card.sha256:
            fail("复用修订台账的输入指纹不一致。")
        merged = LedgerAssembly(
            summary="复用同一冻结输入已完成的定向修订，后续重新分配和独立审查。",
            groups=adopted["groups"],
            open_items=adopted["open_items"],
            covered_group_ids=list(gm),
        )
        validate_ledger(merged, list(gm), source_ids)
        ledger = merged.groups
        open_items.extend(merged.open_items)
        engine.program_stage(
            run_id,
            "workbook/adopt-ledger",
            "hardware-interface",
            "复用已修订台账",
            {
                "origin_run_id": adopted["origin_run_id"],
                "origin_checkpoint": adopted["origin_checkpoint"],
                "input_sha256": card.sha256,
            },
            merged,
            "保留原修订来源；零新增接口展开调用，重新进行硬件规划和独立审查。",
        )
    elif conflicts := duplicate_tags(ledger):
        affected = {group_id for ids in conflicts.values() for group_id in ids}
        referenced = {ref for g in ledger if g.id in affected for p in g.points for ref in p.refs}
        engine.update(
            run_id,
            event=("合并接口台账", f"发现{len(conflicts)}个跨专业重复Tag，定向核对接口责任。"),
        )
        ledger, added = await repair_ledger(
            ledger,
            affected,
            "workbook/merge-repair",
            "定向修订重复Tag",
            {
                "project": project,
                "source": common["source"],
                "information": start.information,
                "supplied_interfaces": [
                    i.model_dump() for i in start.interfaces if i.tag in conflicts
                ],
                "principles": plan.principles,
                "job_scopes": [
                    {
                        "id": job.id,
                        "title": job.title,
                        "scope": job.scope,
                        "affected_group_ids": [g.id for g in outcome.groups if g.id in affected],
                    }
                    for job, outcome in zip(plan.jobs, outcomes, strict=True)
                    if any(g.id in affected for g in outcome.groups)
                ],
                "sources": [f.model_dump() for f in card.facts if f.id in referenced],
                "tag_conflicts": conflicts,
            },
            MERGE_REPAIR,
            lambda candidate: validate_merge_repair(merged.groups, candidate, conflicts),
        )
        open_items.extend(added)

    async def topology(suffix, ledger):
        engine.update(
            run_id,
            stage="design",
            event=("硬件架构与选型规划", "按功能域和独立测量分区；数量和地址由程序生成。"),
        )
        return await x.stage(
            run_id,
            "workbook/topology" + suffix,
            "hardware-capability",
            "硬件规划" + suffix,
            {
                **common,
                "principles": plan.principles,
                "interface_groups": [g.model_dump() for g in ledger],
                "spare_percent": start.spare_percent,
            },
            HardwareTopology,
            TOPOLOGY,
            lambda v: validate_topology(v, ledger, catalog),
        )

    async def review(suffix, ledger, design):
        engine.update(
            run_id,
            stage="audit",
            event=("独立内容与分配审查", "核对真实输入、接口台账、模块分组和场景计数。"),
        )
        rows, modules, checks = allocate(ledger, design, start.spare_percent)
        payload, instruction = prepare_workbook_review(
            {
                **common,
                "sources": {
                    "columns": ["id", "section", "text"],
                    "rows": [[f.id, f.section, f.text] for f in card.facts],
                },
                "interface_groups": [g.model_dump() for g in ledger],
                "hardware_topology": design.model_dump(),
                "allocation_summary": {
                    "scenario_definitions": {
                        "base": "本版非条件性普通硬接线设计行；不是采购冻结数量。",
                        "upper": "仅为已列明候选点全部选用硬接线时的规模，含互斥备选和条件性点；不是数量尚未展开设备的最终工程上限。",
                    },
                    "logical": len(rows),
                    "base": sum(r["base"] for r in rows),
                    "upper": sum(r["upper"] for r in rows),
                    "modules": {
                        "columns": [
                            "id",
                            "cabinet",
                            "branch",
                            "slot",
                            "spec_id",
                            "partition",
                            "capacity",
                            "used",
                            "base_used",
                            "tags",
                        ],
                        "rows": [
                            [
                                m[k]
                                for k in [
                                    "id",
                                    "cabinet",
                                    "branch",
                                    "slot",
                                    "spec_id",
                                    "partition",
                                    "capacity",
                                    "used",
                                    "base_used",
                                    "tags",
                                ]
                            ]
                            for m in modules
                        ],
                    },
                    "program_checks": checks,
                },
            },
            x.context_limit_bytes(WorkbookReview),
        )
        return await x.stage(
            run_id,
            "workbook/review" + suffix,
            "hardware-audit",
            "独立内容审查" + suffix,
            payload,
            WorkbookReview,
            instruction,
            lambda v: validate_review(v, ledger, source_ids),
        )

    async def repair_with(audit, ledger, key, title):
        affected = {i for f in audit.findings for i in f.group_ids}
        return await repair_ledger(
            ledger,
            affected,
            key,
            title,
            {
                **common,
                "sources": [f.model_dump() for f in card.facts],
                "review": audit.model_dump(),
            },
            REPAIR,
        )

    if adopted and adopted.get("prior_review"):
        ledger, added = await repair_with(
            WorkbookReview.model_validate(adopted["prior_review"]),
            ledger,
            "workbook/repair-adopted",
            "沿用原审查补齐接口责任",
        )
        open_items += added
    design = await topology("", ledger)
    audit = await review("", ledger, design)
    if audit.verdict == "revise":
        ledger, added = await repair_with(audit, ledger, "workbook/repair", "定向修订接口")
        open_items += added
        design = await topology("/revised", ledger)
        audit = await review("/revised", ledger, design)
    if start.review_mode == "strict":
        strict = await review("/strict", ledger, design)
        # A fresh pass cannot erase still-open major findings from the prior review.
        if audit.verdict == "pass":
            audit = strict
        elif strict.verdict == "revise":
            audit.findings.extend(strict.findings)
    engine.update(
        run_id,
        stage="validate",
        event=(
            "统一台账校核与工作簿投影",
            "点表、模块、槽位、端子及统计全部来自同一数据，保留复审结论。",
        ),
    )
    result = make_result(
        project,
        card,
        catalog,
        plan,
        ledger,
        design,
        audit,
        [*open_items, *design.freeze_items],
        start.spare_percent,
    )
    await engine.publish(run_id, result)
