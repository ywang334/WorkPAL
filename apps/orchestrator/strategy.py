"""Three specialist roles, two reasoning waves, and persisted original requests."""

import asyncio
import copy
import hashlib
import logging
import os
import re
from pathlib import Path

from apps.orchestrator.requirements import checksum
from apps.orchestrator.specialist_execution import SpecialistExecution
from packages.adapters.model_selection import bind_run_model, model_fingerprint, same_model
from packages.adapters.strategy_compile import (
    apply_decision_patch,
    compile_strategy,
    normalize_decision,
)
from packages.adapters.strategy_harness import REVISION
from packages.adapters.strategy_input import TOPICS, compact_fact, read_strategy_card, role_facts
from packages.adapters.strategy_model import INSTRUCTIONS, strategy_request
from packages.adapters.strategy_store import StrategyStore
from packages.adapters.strategy_validate import (
    change_requests,
    final_checks,
    require_refs,
    validate_analysis,
    validate_capability,
    validate_design,
)
from packages.adapters.validation_repair import REPAIR_EXHAUSTED
from packages.contracts.common import now, uid
from packages.contracts.strategy import (
    StrategyAnalysis,
    StrategyArtifact,
    StrategyAudit,
    StrategyCapability,
    StrategyDecision,
    StrategyDecisionPatch,
    StrategyEvent,
    StrategyInput,
    StrategyResult,
    StrategyRun,
    StrategySource,
    StrategyStep,
    StrategyTask,
    StrategyVersion,
)
from packages.domain.core import DomainError
from packages.workpal import configuration

logger = logging.getLogger(__name__)
ACTIVE = {"queued", "running"}
ACTIVITY = {
    "submitted": "任务已发送",
    "processing": "模型正在分析",
    "receiving": "正在生成分析结果",
    "returned": "结果已返回",
    "validating": "正在核对结果",
    "confirming": "正在确认原请求结果",
}


class StrategyEngine(SpecialistExecution):
    run_type = StrategyRun
    step_type = StrategyStep
    event_type = StrategyEvent
    instructions = INSTRUCTIONS
    request_builder = staticmethod(strategy_request)

    def __init__(self, db, platform, client, requirements):
        self.db, self.platform, self.client, self.requirements = db, platform, client, requirements
        self.store = StrategyStore(db, platform)
        self.wake = asyncio.Event()
        self.active_id = self.active_task = None
        self.timeout = max(30, int(os.getenv("STRATEGY_MODEL_TIMEOUT_SECONDS", "900")))
        for row in self.store.list(kind="run", status="running"):
            if row["status"] == "running":
                self.update(
                    row["id"],
                    status="interrupted",
                    recoverable=True,
                    error_code="SERVICE_INTERRUPTED",
                    error="服务重启；继续执行将查询原请求并复用已完成结果。",
                )

    def task(self, task_id, owner, conn=None):
        row = self.store.get(task_id, owner, "task", conn)
        task = StrategyTask.model_validate(row["data"]["public"])
        task.sources = [
            StrategySource.model_validate(r["data"]["public"])
            for r in self.store.list(owner, task_id, "source", conn)
        ]
        return task

    def run(self, run_id, owner=None):
        public = self.store.public(run_id, owner)
        if public.get("request") and "workflow_version" not in public["request"]:
            public["request"]["workflow_version"] = "legacy-v8"
        return StrategyRun.model_validate(public)

    def update_run_clock(self, run, previous_status):
        run.update_clock(now(), previous_status)

    def create_task(self, body, owner, conn):
        task = StrategyTask(schema_version="1.0", task_id=uid(), project=body.project.strip())
        if not task.project:
            raise DomainError("VALIDATION_ERROR", "请填写项目名称", 422)
        self.store.put(
            task.task_id,
            owner,
            task.task_id,
            "task",
            {"public": task.model_dump(mode="json")},
            conn=conn,
        )
        return task

    def prepare_source(self, content, name):
        import tempfile

        if not content or len(content) > int(os.getenv("OFFICE_MAX_FILE_BYTES", "20971520")):
            raise DomainError("STRATEGY_FILE_BUDGET", "需求为空或超过单文件上限", 422)
        if Path(name).suffix.lower() != ".docx":
            raise DomainError("VALIDATION_ERROR", "请上传第一阶段的 DOCX 测控需求", 422)
        with tempfile.TemporaryDirectory(prefix="strategy-card-") as directory:
            path = Path(directory) / "card.docx"
            path.write_bytes(content)
            try:
                card = read_strategy_card(path, name)
            except DomainError:
                raise
            except Exception:
                raise DomainError(
                    "STRATEGY_CARD_UNREADABLE",
                    "Word 文件损坏、加密或内容无法解析，请重新导出后上传。",
                    422,
                ) from None
        return card

    def register_source(self, task_id, owner, content, name, card, conn):
        self.task(task_id, owner, conn)
        sources = self.store.list(owner, task_id, "source", conn)
        for row in sources:
            if row["data"]["public"]["sha256"] == card.sha256:
                return StrategySource.model_validate(row["data"]["public"])
        if len(sources) >= configuration()["chat"]["attachments"]:
            raise DomainError("STRATEGY_FILE_BUDGET", "该任务的资料数量已达配置上限，请新建任务", 422)
        source_id = uid()
        relative = f"source/{source_id}.docx"
        path = self.store.directory(task_id, owner) / relative
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(content)
        os.chmod(path, 0o400)
        source = StrategySource(
            source_id=source_id,
            name=name,
            sha256=card.sha256,
            size=len(content),
            download_url=f"/api/v1/strategy/tasks/{task_id}/sources/{source_id}/download",
            requirement_count=len(card.requirements),
            scenario_count=len(card.scenarios),
            equipment_count=len(card.equipment),
            source_record_count=len(card.sources),
        )
        self.store.put(
            source_id,
            owner,
            task_id,
            "source",
            {
                "public": source.model_dump(mode="json"),
                "input": card.model_dump(mode="json"),
                "relative": relative,
            },
            conn=conn,
        )
        return source

    def create_run(self, task_id, body, owner, conn):
        task = self.task(task_id, owner, conn)
        if body.expected_version_id != task.current_version_id:
            raise DomainError("BASE_VERSION_CONFLICT", "结果版本已变化，请刷新后重新提交", 409)
        active = [
            r
            for r in self.store.list(owner, task_id, "run", conn)
            if r["status"] in ACTIVE
            or any(
                cp["state"] in {"requested", "unknown"}
                for cp in r["data"].get("checkpoints", {}).values()
            )
        ]
        if active:
            raise DomainError("STRATEGY_BUSY", "该任务已有正在执行的设计", 409)
        if body.source_id:
            source = self.store.get(body.source_id, owner, "source", conn)
            if source["task_id"] != task_id:
                raise DomainError("NOT_FOUND", status=404)
            card = StrategyInput.model_validate(source["data"]["input"])
            path = self.store.file(task_id, owner, source["data"]["relative"])
        else:
            version = self.requirements.store.get(body.card_version_id, owner, "version", conn)
            path = self.requirements.store.file(
                version["task_id"], owner, version["data"]["relative"]
            )
            card = read_strategy_card(path, version["data"]["public"]["artifact"]["name"])
        if hashlib.sha256(path.read_bytes()).hexdigest() != card.sha256:
            raise DomainError(
                "STRATEGY_SOURCE_CHANGED", "原需求文件哈希与已登记内容不符，请重新上传", 409
            )
        protocol = body.workflow_version
        if protocol == "strategy-document-v1" and not card.sources:
            card = read_strategy_card(path, card.name)
        if protocol == "legacy-v8" and not card.requirements:
            raise DomainError(
                "STRATEGY_CARD_UNREADABLE",
                "旧短决策流程只适用于编号卡片，请使用新的方案设计流程",
                422,
            )
        if not self.client.ready:
            raise DomainError("MODEL_NOT_READY", "模型暂未就绪，资料已保存，可稍后开始", 503)
        request = body.model_dump(mode="json")
        fingerprint = checksum(
            [
                "strategy-v8" if protocol == "legacy-v8" else protocol,
                card.model_dump(mode="json"),
                {k: v for k, v in request.items() if k != "expected_version_id"},
                getattr(getattr(self.client, "settings", None), "model", None)
                if protocol != "legacy-v8"
                else None,
                REVISION if protocol != "legacy-v8" else None,
            ]
        )
        fingerprint = model_fingerprint(fingerprint)
        for row in self.store.list(owner, task_id, "run", conn):
            if row["status"] == "completed" and row["data"]["fingerprint"] == fingerprint:
                return StrategyRun.model_validate(row["data"]["public"])
        run = StrategyRun(
            schema_version="1.0",
            run_id=uid(),
            task_id=task_id,
            status="queued",
            request=body,
            events=[StrategyEvent(title="设计任务已创建", detail="原需求版本与完整内容已冻结。")],
        )
        checkpoints = {}
        for previous in reversed(self.store.list(owner, task_id, "run", conn)):
            saved = previous["data"]
            if (
                protocol == "legacy-v8"
                and same_model(conn, previous["id"])
                and saved.get("input") == card.model_dump(mode="json")
                and saved.get("request", {}).get("information") == body.information
            ):
                for key in ("analysis", "capability", "recheck", "design", "design-repair"):
                    checkpoint = saved.get("checkpoints", {}).get(key)
                    if checkpoint and checkpoint["state"] == "completed" and key not in checkpoints:
                        checkpoints[key] = copy.deepcopy(checkpoint)
                        checkpoints[key]["reused_from_run"] = previous["id"]
        data = {
            "public": run.model_dump(mode="json"),
            "input": card.model_dump(mode="json"),
            "request": request,
            "fingerprint": fingerprint,
            "checkpoints": checkpoints,
            "protocol": protocol,
        }
        self.store.put(run.run_id, owner, task_id, "run", data, "queued", conn)
        task.current_run_id, task.updated_at = run.run_id, now()
        self.store.put(
            task_id, owner, task_id, "task", {"public": task.model_dump(mode="json")}, conn=conn
        )
        return run

    def payload(self, project, card, role, information, analysis=None, capability=None):
        facts = role_facts(card, role)
        if role == "strategy-capability":
            facts = role_facts(card, "strategy-design")
        if role in {"strategy-design", "strategy-audit"}:
            compact = [
                {"id": f.id, "kind": f.kind, "name": f.title, "tag": f.fields.get("项目位号", "")}
                if f.kind in {"measurement", "actuator", "interface"}
                else compact_fact(f)
                for f in facts
            ]
            for fact, item in zip(facts, compact):
                if role == "strategy-design" and fact.kind in {"R3", "R4"}:
                    item.pop("text", None)
                    item.pop("links", None)
                    item["definition"] = "完整指标、保护条件与数值由程序从原需求回填"
                if role == "strategy-design" and item.get("kind") == "scenario":
                    item.pop("fields", None)
                    item.pop("text", None)
                    item["conditions"] = "原需求进入/动作/退出/恢复字段按本编号引用，由程序回填"
        else:
            compact = [compact_fact(f) for f in facts]
        payload = {
            "project": project,
            "information": information,
            "facts": compact,
            "scenario_topics": TOPICS,
            "source": {
                "name": card.name,
                "sha256": card.sha256,
                "approval": "not_inferred_from_card",
            },
        }
        if role == "strategy-capability":
            payload.pop("scenario_topics", None)
            payload["required_ids"] = [
                f.id for f in card.requirements if f.kind in {"R3", "R4"}
            ] + [f.id for f in card.equipment if f.kind in {"measurement", "actuator", "interface"}]
        if analysis:
            payload["analysis"] = analysis.model_dump(
                exclude={"schema_version", "reviewed_ids", "coverage"}
            )
        if role == "strategy-design":
            payload["required_control_ids"] = [
                fact.id for fact in card.requirements if fact.kind == "R1"
            ] + [addition.id for addition in analysis.additions if addition.kind == "requirement"]
            payload["required_scenario_ids"] = [fact.id for fact in card.scenarios] + [
                addition.id for addition in analysis.additions if addition.kind == "scenario"
            ]
            payload["regulation_hints"] = [
                {"id": fact.id, "source": fact.text}
                for fact in card.requirements
                if fact.kind == "R1" and re.search(r"积分时间|权重|前馈.*反馈", fact.text)
            ]
        if capability:
            payload["capability"] = capability.model_dump(
                exclude={"schema_version", "reviewed_ids"}
            )
            # Matching evidence remains in the saved capability matrix. The
            # designer receives its decisions and limitations, alongside the
            # original performance/protection facts, rather than repeated prose.
            for check in payload["capability"]["checks"]:
                check.pop("verification", None)
                if check["status"] == "matched":
                    check.pop("basis", None)
        return payload

    @bind_run_model
    async def process(self, run_id):
        try:
            run = self.run(run_id)
            if run.cancel_requested:
                await self.abort_pending(run_id)
                return
            self.update(
                run_id,
                status="running",
                recoverable=False,
                error=None,
                error_code=None,
                stage="prepare",
            )
            row = self.store.get(run_id, kind="run")
            card = StrategyInput.model_validate(row["data"]["input"])
            request = row["data"]["request"]
            project = self.task(run.task_id, row["owner_id"]).project
            if row["data"].get("protocol") == "strategy-document-v1":
                from apps.orchestrator.strategy_document import generate

                result = await generate(self, run_id, card, project, request)
                await self.publish(run_id, result)
                return
            self.update(
                run_id,
                stage="parallel",
                event=("两路专业并行分析", "需求与工况分析、测控能力校核读取同一冻结版本。"),
            )
            tasks = [
                asyncio.create_task(
                    self.call(
                        run_id,
                        "analysis",
                        "strategy-analysis",
                        "需求解析与工况补全",
                        self.payload(project, card, "strategy-analysis", request["information"]),
                        StrategyAnalysis,
                        lambda r: validate_analysis(card, r),
                    )
                ),
                asyncio.create_task(
                    self.call(
                        run_id,
                        "capability",
                        "strategy-capability",
                        "测控能力符合性校核",
                        self.payload(project, card, "strategy-capability", request["information"]),
                        StrategyCapability,
                        lambda r: validate_capability(card, r),
                    )
                ),
            ]
            try:
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            errors = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
            if errors:
                raise next(
                    (
                        error
                        for error in errors
                        if isinstance(error, TimeoutError)
                        or getattr(error, "code", None) in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"}
                    ),
                    errors[0],
                )
            analysis, capability = outcomes
            if analysis.additions:
                self.update(
                    run_id,
                    stage="recheck",
                    event=("新增条目能力补核", "仅补核本次新增工况和需求，原分析结果直接复用。"),
                )
                payload = self.payload(
                    project, card, "strategy-capability", request["information"], analysis
                )
                direct = {ref for addition in analysis.additions for ref in addition.refs}
                linked = set(direct)
                for fact in card.requirements + card.scenarios:
                    if fact.id in direct:
                        linked.update(
                            identifier
                            for identifier in {f.id for f in card.scenarios + card.equipment}
                            if identifier in fact.model_dump_json()
                        )
                selected_facts = [
                    f
                    for f in card.requirements + card.scenarios + card.equipment
                    if f.id in linked or f.kind in {"R3", "R4"}
                ]
                payload["facts"] = [compact_fact(f) for f in selected_facts]
                payload["required_ids"] = [a.id for a in analysis.additions]
                payload["existing_checks"] = capability.model_dump(
                    exclude={"reviewed_ids", "schema_version"}
                )
                extra = await self.call(
                    run_id,
                    "recheck",
                    "strategy-capability",
                    "新增需求与工况定向补核",
                    payload,
                    StrategyCapability,
                    lambda r: validate_capability(card, r, analysis.additions, partial=True),
                )
                # Preserve prior conclusions; the supplementary pass cannot
                # silently overwrite an existing mismatch or unknown.
                original = {c.id: c for c in capability.checks}
                added_ids = {addition.id for addition in analysis.additions}
                appended = []
                for check in extra.checks:
                    old = original.get(check.id)
                    if (
                        old
                        and check.status == old.status
                        and not (set(check.requirement_ids + check.scenario_ids) & added_ids)
                    ):
                        continue
                    if old:
                        check = check.model_copy(
                            update={"id": "RECHECK-" + checksum([card.sha256, check.id])[:16]}
                        )
                    appended.append(check)
                capability.checks += appended
                capability.findings += extra.findings
                capability.reviewed_ids = list(
                    dict.fromkeys(capability.reviewed_ids + extra.reviewed_ids)
                )
            self.update(
                run_id,
                stage="design",
                event=("汇合制定控制策略", "继承需求补充、能力限制与保护边界。"),
            )

            def validate_decision(decision):
                compiled = compile_strategy(card, analysis, capability, decision)
                validate_design(card, analysis, capability, compiled)
                gaps = [
                    issue
                    for issue in final_checks(card, analysis, capability, compiled)
                    if issue.id.startswith(("LOOP-", "STATE-", "DEADEND-", "UNREACHABLE-"))
                ]
                if gaps:
                    raise DomainError(
                        "STRATEGY_COVERAGE_INVALID",
                        "请一次补齐全部映射与出口，保持完整JSON；不能通过删除工况减少输出："
                        + "；".join(issue.id + " " + issue.description for issue in gaps),
                        503,
                    )

            design_payload = self.payload(
                project, card, "strategy-design", request["information"], analysis, capability
            )
            seed = row["data"].get("design_seed")
            if seed:
                decision = StrategyDecision.model_validate(normalize_decision(seed["candidate"]))
                self.update(
                    run_id,
                    step=StrategyStep(
                        key="design-seed",
                        role="strategy-design",
                        title="复用已返回候选",
                        status="completed",
                        activity="复用原候选；仅修正未完成的工程关联",
                        summary=decision.summary,
                    ),
                    event=(
                        "复用原策略候选",
                        "保持已有状态和回路选择，仅对程序定位的问题做定向完善。",
                    ),
                )
            else:
                decision = await self.call(
                    run_id,
                    "design",
                    "strategy-design",
                    "回路架构与系统状态机",
                    design_payload,
                    StrategyDecision,
                )
            try:
                validate_decision(decision)
                errors = []
            except DomainError as error:
                errors = [error.message]
            if errors or seed:
                repair_payload = {
                    **design_payload,
                    "repair_candidate": decision.model_dump(mode="json"),
                    "repair_findings": errors,
                }
                patch = await self.call(
                    run_id,
                    "design-repair",
                    "strategy-design",
                    "策略缺项定向补齐",
                    repair_payload,
                    StrategyDecisionPatch,
                    lambda patch: validate_decision(apply_decision_patch(decision, patch, card)),
                    repair_limit=0,
                )
                decision = apply_decision_patch(decision, patch, card)
            validate_decision(decision)
            latest = self.store.get(run_id, kind="run")
            latest["data"]["decision"] = decision.model_dump(mode="json")
            self.store.put(
                run_id, latest["owner_id"], run.task_id, "run", latest["data"], latest["status"]
            )
            design = compile_strategy(card, analysis, capability, decision)
            audit = None
            if request["review_mode"] == "strict":
                self.update(run_id, stage="audit")
                payload = self.payload(
                    project, card, "strategy-audit", request["information"], analysis, capability
                )
                payload["design"] = design.model_dump(exclude={"schema_version"})
                audit = await self.call(
                    run_id, "audit", "strategy-audit", "独立工程逻辑复审", payload, StrategyAudit
                )
                allowed = (
                    {f.id for f in card.requirements + card.scenarios + card.equipment}
                    | {a.id for a in analysis.additions}
                    | {s.id for s in design.states}
                    | {t.id for t in design.transitions}
                    | {loop.id for loop in design.loops}
                    | {c.id for c in capability.checks}
                )
                for issue in audit.findings:
                    require_refs(issue.refs, allowed, issue.id)
            self.update(
                run_id,
                stage="validate",
                event=("程序一致性核验", "核对覆盖、状态图、回路引用、定量依据与能力限制。"),
            )
            checks = final_checks(card, analysis, capability, design)
            if audit:
                checks += audit.findings
            state = (
                "draft"
                if any(i.severity in {"critical", "major"} for i in checks)
                or audit
                and audit.verdict == "fail"
                or any(loop.status != "proposed" for loop in design.loops)
                else "ready_for_review"
            )
            result = StrategyResult(
                schema_version="1.0",
                project=project,
                input=card,
                analysis=analysis,
                capability=capability,
                design=design,
                audit=audit,
                checks=checks,
                changes=change_requests(card, capability),
                delivery_state=state,
            )
            await self.publish(run_id, result)
        except asyncio.CancelledError:
            if self.run(run_id).cancel_requested:
                await self.abort_pending(run_id)
            else:
                self.update(
                    run_id,
                    status="interrupted",
                    recoverable=True,
                    error_code="SERVICE_INTERRUPTED",
                    error="执行已中断；恢复将查询原会话。",
                )
            raise
        except Exception as error:
            code = getattr(error, "code", "STRATEGY_INTERNAL_ERROR")
            message = getattr(error, "message", "执行发生内部错误，已保存原输入和阶段记录。")
            unknown = code in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"} or isinstance(
                error, TimeoutError
            )
            if unknown:
                code, message = "RESULT_UNKNOWN", "原模型请求结果尚未确认；继续执行只查询原会话。"
            if not isinstance(error, (DomainError, TimeoutError)):
                logger.exception("Strategy execution failed")
            self.update(
                run_id,
                status="interrupted" if unknown or code == REPAIR_EXHAUSTED else "failed",
                error_code=code,
                error=message,
                recoverable=unknown or code == REPAIR_EXHAUSTED
                or code
                in {"SERVICE_INTERRUPTED", "AGENT_PREFLIGHT_UNAVAILABLE", "AGENTS_NOT_READY"},
                event=("执行暂停" if unknown or code == REPAIR_EXHAUSTED else "执行失败", message),
            )

    async def publish(self, run_id, result):
        from packages.adapters.strategy_document import render_strategy
        from packages.adapters.strategy_document_render import render_document_strategy

        row = self.store.get(run_id, kind="run")
        run, owner = self.run(run_id), row["owner_id"]
        if run.cancel_requested:
            raise asyncio.CancelledError()
        self.update(
            run_id,
            stage="export",
            event=("生成控制策略方案", "根据同一份结构化结果生成正文、状态机图与回路框图。"),
        )
        versions = self.store.list(owner, run.task_id, "version")
        number = max((r["data"]["public"]["number"] for r in versions), default=0) + 1
        version_id = uid()
        stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", result.project)
        while len(stem.encode()) > 180:
            stem = stem[:-1]
        name = stem + f"_控制策略方案_v{number}.docx"
        relative = f"output/{version_id}/{name}"
        path = self.store.directory(run.task_id, owner) / relative
        renderer = render_document_strategy if hasattr(result, "document") else render_strategy
        diagrams = await asyncio.to_thread(renderer, result, path)
        artifact = StrategyArtifact(
            name=name,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            size=path.stat().st_size,
            download_url=f"/api/v1/strategy/tasks/{run.task_id}/versions/{version_id}/download",
        )
        version = StrategyVersion(
            schema_version="1.0",
            version_id=version_id,
            task_id=run.task_id,
            run_id=run_id,
            number=number,
            result=result,
            artifact=artifact,
        )
        with self.db.engine.begin() as conn:
            current = self.store.get(run_id, owner, "run", conn)
            if current["data"]["public"]["cancel_requested"]:
                raise asyncio.CancelledError()
            self.store.put(
                version_id,
                owner,
                run.task_id,
                "version",
                {
                    "public": version.model_dump(mode="json"),
                    "relative": relative,
                    "diagrams": diagrams,
                },
                conn=conn,
            )
            task = self.task(run.task_id, owner, conn)
            task.current_version_id, task.updated_at = version_id, now()
            self.store.put(
                task.task_id,
                owner,
                task.task_id,
                "task",
                {"public": task.model_dump(mode="json")},
                conn=conn,
            )
            completed = self.run(run_id, owner)
            self.update_run_clock(completed, completed.status)
            completed.status, completed.version_id = "completed", version_id
            completed.events.append(
                StrategyEvent(
                    title="控制策略方案已生成",
                    detail="存在未决项，已明确标记为待补充草稿。"
                    if result.delivery_state == "draft"
                    else "逻辑设计已整理，可下载并开展工程复核。",
                )
            )
            current["data"]["public"] = completed.model_dump(mode="json")
            self.store.put(run_id, owner, run.task_id, "run", current["data"], "completed", conn)
