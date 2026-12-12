"""Document strategy harness, separate from admitted legacy short-decision runs."""

import asyncio
import copy
import json

from apps.orchestrator.specialist_execution import SpecialistExecution
from packages.adapters.strategy_harness import (
    AUTHOR,
    PLAN,
    PROTOCOL,
    REGISTER,
    REPAIR,
    REVIEW,
    REVISION,
    author_jobs,
    document_budget,
    inspect_result,
    request,
    request_budget,
    source_groups,
    validate_stage,
)
from packages.contracts.strategy import (
    StrategyDocumentResult,
    StrategyEvent,
    StrategyFinding,
    StrategyRun,
    StrategyStep,
)
from packages.contracts.strategy_document import (
    StrategyDocument,
    StrategyDocumentDraft,
    StrategyDocumentPlan,
    StrategyDocumentRegister,
    StrategyDocumentReview,
    StrategyDocumentSection,
    StrategyRegisteredDecision,
)
from packages.domain.core import DomainError


class DocumentExecution(SpecialistExecution):
    execution_protocol = PROTOCOL
    run_type, step_type, event_type = StrategyRun, StrategyStep, StrategyEvent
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
        return request_budget()

    async def stage(self, run_id, key, role, title, payload, schema, instruction):
        data = self.store.get(run_id, kind="run")["data"]
        checkpoint = data["checkpoints"].get(key)
        if checkpoint:
            payload = checkpoint.get("base_payload", checkpoint["payload"])
            instruction = checkpoint.get("base_instruction") or next(
                (item["instruction"] for item in checkpoint.get("prior_attempts", [])),
                checkpoint["instruction"],
            )
        validation_payload = payload
        if schema is StrategyDocumentDraft:
            # Upstream citation footnotes can be inherited by a frozen draft
            # without being engineering facts. Keep their original locators for
            # validation; never manufacture missing engineering context.
            known = {s["id"] for s in payload["sources"]}
            footnotes = [
                s
                for s in data["input"].get("sources", [])
                if s["context"] == "metadata"
                and s["id"] not in known
                and s["id"] in payload["primary_source_ids"]
            ]
            if footnotes:
                validation_payload = {**payload, "sources": [*payload["sources"], *footnotes]}
        async with self.slots:
            if self.uncertain and (
                not checkpoint or checkpoint["state"] not in {"requested", "unknown", "completed"}
            ):
                raise DomainError("RESULT_UNKNOWN", "原请求待确认，已暂停发送后续任务", 503)
            try:
                return await self.call(
                    run_id,
                    key,
                    role,
                    title,
                    payload,
                    schema,
                    lambda value: validate_stage(value, validation_payload),
                    instruction=instruction,
                )
            except (DomainError, TimeoutError) as error:
                if isinstance(error, TimeoutError) or getattr(error, "code", None) in {
                    "RESULT_UNKNOWN",
                    "OPENCODE_TIMEOUT",
                }:
                    self.uncertain = True
                raise

    def repair_request(self, schema, payload, instruction, returned_output, error):
        if schema is StrategyDocumentReview and isinstance(returned_output, dict):
            return {
                **payload,
                "invalid_review": returned_output,
                "validation_error": error,
            }, instruction + (
                "\n本次只修正invalid_review的引用或位置格式，保留已有reason/suggestion及实质意见，"
                "不要重新审核、另造问题或删除发现项。根据sources逐字复制source_quote；"
                "根据sections中真实的零起点blocks索引定位draft_quote。返回修正后的完整意见JSON。"
            )
        return super().repair_request(schema, payload, instruction, returned_output, error)


async def collect(tasks):
    running = [asyncio.create_task(task) for task in tasks]
    try:
        results = await asyncio.gather(*running, return_exceptions=True)
    except asyncio.CancelledError:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        raise
    errors = [value for value in results if isinstance(value, BaseException)]
    if errors:
        raise next(
            (
                e
                for e in errors
                if isinstance(e, TimeoutError)
                or getattr(e, "code", None) in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"}
            ),
            errors[0],
        )
    return results


def save_data(engine, run_id, **values):
    row = engine.store.get(run_id, kind="run")
    row["data"].update(values)
    engine.store.put(run_id, row["owner_id"], row["task_id"], "run", row["data"], row["status"])


def section_payloads(jobs, drafts):
    return [
        {
            "key": job["key"],
            "title": job["chapter"]["title"],
            **draft.model_dump(mode="json"),
            "blocks": [
                {**block.model_dump(mode="json"), "block_index": i}
                for i, block in enumerate(draft.blocks)
            ],
        }
        for job, draft in zip(jobs, drafts)
    ]


def review_payloads(common, sources, parts, focuses):
    """Keep all source facts and whole chapters; shard only if the real budget requires."""
    pages, page = [], []
    for part in parts:
        candidate = [*page, part]
        payload = {**common, "sources": sources, "sections": candidate, "focus": "coherence"}
        size = len(
            json.dumps(
                request(payload, StrategyDocumentReview, REVIEW), ensure_ascii=False
            ).encode()
        )
        if size > request_budget() - 2000 and page:
            pages.append(page)
            page = []
        page.append(part)
        payload["sections"] = page
        if (
            len(
                json.dumps(
                    request(payload, StrategyDocumentReview, REVIEW), ensure_ascii=False
                ).encode()
            )
            > request_budget() - 2000
        ):
            raise DomainError(
                "STRATEGY_CONTEXT_BUDGET", "完整原文与单章方案超过核对预算；未截断或发送", 422
            )
    if page:
        pages.append(page)
    return [
        (
            f"{focus}/{i}",
            {
                **common,
                "sources": sources,
                "sections": selected,
                "focus": focus,
                "review_scope": "审核本片完整章节；未显示的其他正文不可当作缺失，跨片问题须回到原文和全局分工。",
            },
        )
        for focus in focuses
        for i, selected in enumerate(pages, 1)
    ]


async def generate(engine, run_id, card, project, user_request):
    executor = DocumentExecution(engine)
    groups = source_groups(card.sources)
    if not groups:
        raise DomainError("STRATEGY_CARD_UNREADABLE", "未读取到可用需求正文", 422)
    sources = [s.model_dump() for s in card.sources if s.context == "engineering"]
    current_row = engine.store.get(run_id, kind="run")
    policy = current_row["data"].get("document_policy") or {
        "revision": REVISION,
        "plan": PLAN,
        "author": AUTHOR,
        "review": REVIEW,
        "repair": REPAIR,
        "register": REGISTER,
        "budget": document_budget(card.sources),
    }
    if not current_row["data"].get("document_policy"):
        save_data(engine, run_id, document_policy=policy)
    budget = policy["budget"]
    common = {
        "project": project,
        "information": user_request["information"],
        "review_mode": user_request["review_mode"],
        "protocol": PROTOCOL,
        "source": {"name": card.name, "sha256": card.sha256},
    }
    engine.update(
        run_id,
        stage="prepare",
        event=("总体架构与设计分工", "读取完整需求，明确功能域、控制责任、跨章边界和方案章节。"),
    )
    plan = await executor.stage(
        run_id,
        "document/plan",
        "strategy-analysis",
        "总体架构与章节设计",
        {**common, "source_groups": groups, "document_budget": budget},
        StrategyDocumentPlan,
        policy["plan"],
    )
    shared = {
        **common,
        "design_principles": plan.design_principles,
        "coordination": plan.coordination,
        "outline": [{"key": c.key, "title": c.title, "purpose": c.purpose} for c in plan.chapters],
        "source_map": [{"id": g["id"], "heading": g["heading"]} for g in groups],
    }
    row = engine.store.get(run_id, kind="run")
    jobs = row["data"].get("document_jobs")
    if not jobs:
        jobs = [{**shared, **job} for job in author_jobs(plan, groups, budget)]
        save_data(engine, run_id, document_jobs=jobs, document_plan=plan.model_dump(mode="json"))
    engine.update(
        run_id,
        stage="parallel",
        event=("功能域并发设计", f"{len(jobs)}个章节任务按各自职责编写完整策略，最多4路并行。"),
    )
    drafts = await collect(
        executor.stage(
            run_id,
            "document/author/" + job["key"],
            "strategy-design",
            "策略设计 · " + job["chapter"]["title"],
            job,
            StrategyDocumentDraft,
            policy["author"],
        )
        for job in jobs
    )
    parts = section_payloads(jobs, drafts)
    engine.update(
        run_id,
        stage="audit",
        event=("两路独立内容核对", "并行核对原文准确性，以及覆盖、控制逻辑和跨章接口一致性。"),
    )
    reviews = await collect(
        executor.stage(
            run_id,
            "document/review/" + key,
            "strategy-audit",
            "原文与控制逻辑核对" if payload["focus"] == "accuracy" else "覆盖与跨章接口核对",
            payload,
            StrategyDocumentReview,
            policy["review"],
        )
        for key, payload in review_payloads(shared, sources, parts, ("accuracy", "coherence"))
    )
    findings = [finding for review in reviews for finding in review.findings]
    affected = {
        f.chapter_key
        for f in findings
        if (
            f.severity in {"critical", "major"}
            or f.severity == "minor"
            and f.category != "organization"
        )
    }
    summaries = [review.summary for review in reviews]
    if affected:
        engine.update(
            run_id,
            stage="design",
            event=("按核对意见定向修订", f"仅修订明确定位的{len(affected)}个章节，正确章节保留。"),
        )
        repair_jobs = []
        for job, draft in zip(jobs, drafts):
            if job["key"] not in affected:
                continue
            own_findings = [f for f in findings if f.chapter_key == job["key"]]
            related = {key for finding in own_findings for key in finding.related_chapter_keys}
            payload = {
                **job,
                "sources": list(
                    {item["id"]: item for item in [*sources, *job["sources"]]}.values()
                ),
                "previous_draft": draft.model_dump(mode="json"),
                "findings": [f.model_dump(mode="json") for f in own_findings],
                "related_sections": [p for p in parts if p["key"] in related],
            }
            repair_jobs.append((job["key"], payload))
        save_data(
            engine,
            run_id,
            document_repair_jobs=copy.deepcopy(repair_jobs),
            document_initial_reviews=[review.model_dump(mode="json") for review in reviews],
        )
        repaired = await collect(
            executor.stage(
                run_id,
                "document/repair/" + key,
                "strategy-design",
                "定向修订 · " + payload["chapter"]["title"],
                payload,
                StrategyDocumentDraft,
                policy["repair"],
            )
            for key, payload in repair_jobs
        )
        replacements = dict(zip((key for key, _ in repair_jobs), repaired))
        drafts = [replacements.get(job["key"], draft) for job, draft in zip(jobs, drafts)]
        parts = section_payloads(jobs, drafts)
        engine.update(
            run_id,
            stage="audit",
            event=(
                "修订后整合核对",
                "复核修改是否消除实质问题并保持其他章节和接口一致，不循环重写。",
            ),
        )
        final_reviews = await collect(
            executor.stage(
                run_id,
                "document/final-review/" + key,
                "strategy-audit",
                "修订后内容核对",
                payload,
                StrategyDocumentReview,
                policy["review"] + "\n本次须复核准确性及跨章节协同，重点确认此前修订后的实际正文。",
            )
            for key, payload in review_payloads(shared, sources, parts, ("coherence",))
        )
        findings = [finding for review in final_reviews for finding in review.findings]
        summaries += [review.summary for review in final_reviews]
    engine.update(
        run_id,
        stage="validate",
        event=(
            "方案结构与追溯核验",
            "核对引用、表格、图中连接和输入覆盖；不以编号覆盖代替工程正确性。",
        ),
    )
    sections = [
        StrategyDocumentSection(
            key=job["key"],
            title=job["chapter"]["title"],
            blocks=draft.blocks,
            decisions=draft.decisions,
            diagrams=draft.diagrams,
        )
        for job, draft in zip(jobs, drafts)
    ]
    raw_decisions = {
        f"D-{section.key}-{i}": {
            "key": f"D-{section.key}-{i}",
            "chapter": section.title,
            **decision.model_dump(mode="json"),
        }
        for section in sections
        for i, decision in enumerate(section.decisions, 1)
    }
    register = []
    if raw_decisions:
        engine.update(
            run_id,
            stage="design",
            event=("归并设计事项", "将跨章重复的设计推导、候选和输入问题合并为统一追踪清单。"),
        )
        merged = await executor.stage(
            run_id,
            "document/register",
            "strategy-analysis",
            "设计事项汇总与去重",
            {**common, "items": list(raw_decisions.values())},
            StrategyDocumentRegister,
            policy["register"],
        )
        for i, group in enumerate(merged.groups, 1):
            entries = [raw_decisions[key] for key in group.members]
            statuses = {entry["status"] for entry in entries}
            status = "input_conflict" if "input_conflict" in statuses else entries[0]["status"]
            register.append(
                StrategyRegisteredDecision(
                    id=f"D-{i:02}",
                    title=group.title,
                    status=status,
                    members=group.members,
                    resolution=group.resolution,
                    next_action=group.next_action,
                    source_ids=sorted({s for entry in entries for s in entry["source_ids"]}),
                )
            )
    document = StrategyDocument(
        title=plan.title,
        scope=plan.scope,
        summary=plan.summary,
        design_principles=plan.design_principles,
        sections=sections,
        sources=card.sources,
        review_summary="\n".join(summaries),
        findings=findings,
        coverage={},
        decision_register=register,
    )
    document.coverage = inspect_result(document)
    checks = [
        StrategyFinding(
            id=f"REVIEW-{i}",
            severity=f.severity,
            description=f.reason,
            refs=[f.chapter_key, *[f"S{s}" for s in f.source_ids]],
            next_action=f.suggestion,
        )
        for i, f in enumerate(findings, 1)
    ]
    for decision in register:
        if decision.status in {"input_conflict", "input_required"}:
            checks.append(
                StrategyFinding(
                    id=decision.id,
                    severity="major",
                    description=decision.title + "：" + decision.resolution,
                    refs=decision.members,
                    next_action=decision.next_action,
                )
            )
    save_data(engine, run_id, document_diagnostics=document.coverage)
    return StrategyDocumentResult(
        schema_version="1.0",
        project=project,
        input=card,
        document=document,
        checks=checks,
        delivery_state="draft"
        if any(c.severity in {"critical", "major"} for c in checks)
        else "ready_for_review",
    )
