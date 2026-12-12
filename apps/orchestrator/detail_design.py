"""Execute chapter and use-case batches, then review and compile one design version."""

import asyncio
import os
from collections import defaultdict

from packages.adapters.detail_compile import assessments, trace_matrix
from packages.adapters.detail_harness import (
    REVIEW,
    Job,
    batches,
    plan,
    signal_row,
    source_cases,
    validate,
)
from packages.adapters.detail_input import finding
from packages.adapters.detail_model import LOGIC_TOPICS
from packages.contracts.detail import (
    DetailCase,
    DetailCases,
    DetailDesignCaseBatch,
    DetailDesignChapter,
    DetailDesignDocument,
    DetailDesignReview,
    DetailDesignSafety,
    DetailIntegration,
    DetailPublishedChapter,
    DetailResult,
    DetailStep,
)


async def wave(engine, run_id, calls):
    concurrency = max(1, min(8, int(os.getenv("DETAIL_DESIGN_CONCURRENCY", "5"))))
    gate = asyncio.Semaphore(concurrency)
    steps = engine.run(run_id).steps
    existing = {step.key for step in steps}
    checkpoints = engine.store.get(run_id, kind="run")["data"]["checkpoints"]
    engine.update(
        run_id,
        steps=[
            *steps,
            *(
                DetailStep(key=key, role=role, title=title, status="pending")
                for key, role, title, *_ in calls
                if key not in existing and not checkpoints.get(key, {}).get("reused_from_run")
            ),
        ],
    )

    async def execute(args):
        key, role, title, payload, schema, instruction = args
        async with gate:
            return await engine.call(
                run_id,
                key,
                role,
                title,
                payload,
                schema,
                lambda value: validate(value, payload),
                instruction=instruction,
            )

    values = await asyncio.gather(*(execute(args) for args in calls), return_exceptions=True)
    errors = [value for value in values if isinstance(value, BaseException)]
    if errors:
        raise next(
            (
                err
                for err in errors
                if isinstance(err, TimeoutError)
                or getattr(err, "code", "") in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"}
            ),
            errors[0],
        )
    return values


def compile_cases(designed, entries, card):
    lookup = {item["id"]: item for item in entries}
    requirements = {r.id for r in card.requirements}
    scenarios = {s.id for s in card.scenarios}
    return [
        DetailCase(
            id=c.id,
            kind=lookup[c.id]["kind"],
            title=lookup[c.id]["title"],
            scenario_ids=[ref for ref in lookup[c.id]["seed_refs"] if ref in scenarios],
            requirement_ids=[ref for ref in c.refs if ref in requirements],
            entry=c.entry + "\n许可与质量：" + c.permits,
            logic="\n".join(f"{index}. {step}" for index, step in enumerate(c.steps, 1)),
            outputs=c.outputs,
            exit=c.exit,
            recovery=c.recovery,
            feedback=c.feedback,
            timeout=c.failure,
            targets=c.targets,
            refs=c.refs,
            supplements=[c.transition, c.verification],
        )
        for c in designed
    ]


async def run_design(engine, run_id, project, card, run_request):
    saved = engine.store.get(run_id, kind="run")["data"]
    schemas = {model.__name__: model for model in (DetailDesignChapter, DetailDesignCaseBatch)}
    author_prefixes = (
        "doc-architecture-", "doc-functions-", "doc-states-", "doc-interfaces-", "doc-faults-", "doc-verification-", "doc-cases-",
    )
    author_steps = [step for step in saved["public"].get("steps", []) if step["key"].startswith(author_prefixes)]
    checkpoints = saved.get("checkpoints", {})
    author_keys = {key for key, cp in checkpoints.items() if key.startswith(author_prefixes) and cp.get("schema") in schemas}
    if author_steps and {step["key"] for step in author_steps} == author_keys:
        # A request/schema budget fix must not repartition already frozen work.
        jobs = []
        for step in author_steps:
            cp = checkpoints[step["key"]]
            jobs.append(Job(step["key"], cp["role"], step["title"], schemas[cp["schema"]],
                            cp.get("base_instruction", cp["instruction"]), cp.get("base_payload", cp["payload"])))
        entries = source_cases(card)
    else:
        jobs, entries = plan(project, card, run_request.information)
    engine.update(
        run_id,
        stage="parallel",
        event=(
            "并行编制详细设计",
            f"共{len(jobs)}批，分别编写工程章节与{len(entries)}项控制用例。",
        ),
    )
    calls = [(j.key, j.role, j.title, j.payload, j.schema, j.instruction) for j in jobs]
    values = await wave(engine, run_id, calls)
    engine.update(
        run_id,
        stage="merge",
        event=("汇合设计章节和用例", "建立正文定位、输出请求归属及跨批次复核范围。"),
    )
    chapters, batches_by_id = {}, {}
    for job, result in zip(jobs, values):
        if isinstance(result, DetailDesignCaseBatch):
            batches_by_id.update({c.id: c for c in result.cases})
        else:
            # A context page is a worker unit, not a separate report chapter.
            title = job.payload["chapter"]
            if title in chapters:
                saved = chapters[title]
                chapters[title] = saved.model_copy(
                    update={
                        "blocks": [*saved.blocks, *result.blocks],
                        "findings": [*saved.findings, *result.findings],
                        "fault_rules": [*saved.fault_rules, *result.fault_rules],
                    }
                )
            else:
                chapters[title] = DetailPublishedChapter.model_validate(result.model_dump())
    designed = [batches_by_id[row["id"]] for row in entries]
    cases = compile_cases(designed, entries, card)
    owners = defaultdict(list)
    for case in cases:
        for target in dict.fromkeys(case.targets):
            owners[target].append(case.id)
    shared = {target: ids for target, ids in owners.items() if len(ids) > 1}
    facts = {
        f.id: f for f in [*card.requirements, *card.strategy_facts, *card.hardware_requirements]
    }
    signal_map = {s.id: s for s in card.signals}
    summaries = [
        {
            "chapter": chapter,
            "summary": draft.summary,
            "block_titles": [b.title for b in draft.blocks],
        }
        for chapter, draft in chapters.items()
    ]

    # Supply detailed reasoning paths in each review batch and concise global
    # summaries for competing writers outside it.
    def review_payload(page):
        keys = {c.id for c in page}
        overlaps = {target: cases for target, cases in shared.items() if keys.intersection(cases)}
        chapter_excerpt = (
            [
                [j.key, j.title, drafted.summary, [b.text for b in drafted.blocks[:3]]]
                for j, drafted in zip(jobs, values)
                if j.schema.__name__ == "DetailDesignChapter"
                and ("仲裁" in j.title or "保护" in j.title)
            ]
            if run_request.review_mode == "strict"
            else []
        )
        refs = list(dict.fromkeys(ref for c in page for ref in c.refs))
        constraints = [[k, facts[k].title, facts[k].text] for k in refs if k in facts][:24]
        return {
            "project": project,
            "mode": run_request.review_mode,
            "logic_topics": LOGIC_TOPICS,
            "sections": summaries,
            "cross_chapter_detail": chapter_excerpt,
            "inherited_constraints": constraints,
            "cases": [c.model_dump(mode="json") for c in page],
            "signals": [signal_row(s) for s in card.signals if s.direction == "output"],
            "shared_outputs": [[key, signal_map[key].tag, ids] for key, ids in overlaps.items()],
            "review_refs": list(
                dict.fromkeys(
                    [
                        *sorted(keys),
                        *refs,
                        *overlaps,
                        *(j.key for j in jobs),
                        *(c for ids in overlaps.values() for c in ids),
                        "SOURCE:card",
                        "SOURCE:strategy",
                        "SOURCE:io",
                    ]
                )
            ),
        }

    engine.update(
        run_id,
        stage="integration",
        event=("全局一致性复核", "检查输出归属、进入和退出、冲突及硬件边界。"),
    )
    review_pages = list(
        batches(designed, review_payload, DetailDesignReview, REVIEW, max_count=28)
    ) or [review_payload([])]
    reviews = await wave(
        engine,
        run_id,
        [
            (
                f"doc-review-{i}",
                "detail-audit",
                f"一致性复核 {i}/{len(review_pages)}",
                page,
                DetailDesignReview,
                REVIEW,
            )
            for i, page in enumerate(review_pages, 1)
        ],
    )
    engine.update(
        run_id,
        stage="validate",
        event=("核对需求覆盖与交付质量", "逐项生成追溯，记录设计冻结条件与待验证性能。"),
    )
    logic = []
    for topic in LOGIC_TOPICS:
        rows = [
            check for review in reviews for check in review.logic_checks if check.topic == topic
        ]
        logic.append(next((row for row in rows if row.status == "open"), rows[0]))
    review_findings = [item for review in reviews for item in review.findings]
    review_result = DetailDesignReview(
        schema_version="1.0",
        summary="\n".join(review.summary for review in reviews),
        logic_checks=logic,
        findings=review_findings,
    )
    integration = DetailIntegration(
        schema_version="1.0",
        scope_id=card.sha256,
        summary="已按本项目范围建立架构、控制功能、状态及仲裁、硬件及异常响应和验证设计。待关闭条件见评审与追溯。",
        logic_checks=logic,
    )
    trace = trace_matrix(card, cases, integration)
    case_map = {case.id: case for case in cases}
    blocks_by_ref = defaultdict(list)
    for i, chapter in enumerate(chapters.values(), 1):
        for j, block in enumerate(chapter.blocks, 1):
            for ref in block.refs:
                blocks_by_ref[ref].append(f"§{i}.{j}")
    for row in trace:
        locations = blocks_by_ref[row.requirement_id]
        linked = [case_map[key] for key in row.case_ids]
        row.signal_ids = list(
            dict.fromkeys(
                [
                    *row.signal_ids,
                    *(target for case in linked for target in case.targets),
                    *(ref for case in linked for ref in case.refs if ref in signal_map),
                ]
            )
        )
        if locations:
            row.design_refs = list(dict.fromkeys([*locations, *row.design_refs]))
        if row.status == "unresponded" and (locations or row.case_ids):
            row.status = "conditional"
            row.reason = "已定位正文或用例中的设计响应，验收及工程确认按计划执行。"
        if row.kind == "hardware" and not locations and not row.case_ids:
            row.status = "unresponded"
            row.reason = "已登记原硬件行，正文尚无实质响应定位。"
    rules = [
        rule.model_copy(update={"id": f"FS-{i:03}"})
        for i, rule in enumerate(
            (rule for chapter in chapters.values() for rule in chapter.fault_rules), 1
        )
    ]
    checks = [
        *card.findings,
        *(item for chapter in chapters.values() for item in chapter.findings),
        *review_findings,
    ]
    checks = [check.model_copy(update={"id": f"DD-{i:03}"}) for i, check in enumerate(checks, 1)]
    missing = [row.requirement_id for row in trace if row.status == "unresponded"]
    if missing:
        checks.append(
            finding(
                "TRACE-OPEN",
                f"{len(missing)}条原始需求或硬件输入尚无实质设计响应定位，逐项见追溯矩阵。",
                missing[:256],
            )
        )
    if shared:
        checks.append(
            finding(
                "SHARED-OUTPUT",
                f"{len(shared)}个输出有多用例请求，须依据正文仲裁及用例组合验证核定。",
                list(shared)[:256],
                "按共享资源逐项验证授权、相反命令、超时及退出。",
            )
        )
    if not cases:
        checks.append(
            finding(
                "CASE-INPUT-GAP",
                "输入未识别到可逐条追溯的工况或保护条目，补齐工况、因果和恢复条件后完成用例设计。",
                ["SOURCE:card", "SOURCE:strategy"],
            )
        )
    result = DetailResult(
        schema_version="1.0",
        project=project,
        input=card,
        safety=DetailDesignSafety(
            schema_version="1.0",
            scope_id=card.sha256,
            summary="故障规则按设备、模块和控制域组织。",
            rules=rules,
        ),
        case_design=DetailCases(
            schema_version="1.0",
            scope_id=card.sha256,
            summary="工况、保护和异常/组合事件分组编制。",
            applicability=[],
        ),
        integration=integration,
        cases=cases,
        applicability=[],
        trace=trace,
        assessments=assessments(card),
        checks=checks,
        delivery_state="draft"
        if any(f.severity in {"critical", "major"} for f in checks)
        or any(row.status == "open" for row in logic)
        else "ready_for_review",
        metrics={
            "原始需求": len(card.requirements),
            "硬件输入": len(card.hardware_requirements),
            "控制用例": len(cases),
            "逻辑接口": len(card.signals),
            "未响应需求": len(missing),
            "附条件响应": sum(row.status == "conditional" for row in trace),
            "未决共享输出关系": len(shared),
            "已执行动态验证": 0,
        },
        document=DetailDesignDocument(
            chapters=chapters,
            use_cases=designed,
            case_groups={entry["id"]: entry["group"] for entry in entries},
            shared_outputs=shared,
            review=review_result,
        ),
    )
    await engine.publish(run_id, result)
