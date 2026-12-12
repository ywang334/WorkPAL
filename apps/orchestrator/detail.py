"""Two parallel specialists, one system integration, deterministic publication."""

import asyncio
import copy
import hashlib
import json
import logging
import os
from collections import Counter
from pathlib import Path

from pydantic import ValidationError

from apps.orchestrator.requirements import checksum
from apps.orchestrator.specialist_execution import SpecialistExecution
from packages.adapters.detail_compile import (
    allowed_refs,
    apply_patches,
    assessments,
    compile_integration,
    expand_applicability,
    integration_payload,
    logical_checks,
    merge_cases,
    trace_matrix,
    validate_cases,
    validate_refs,
    validate_safety,
)
from packages.adapters.detail_document import render_detail
from packages.adapters.detail_harness import REVISION, budget, case_target_repair
from packages.adapters.detail_input import (
    REQUIRED_KINDS,
    build_input,
    finding,
    parse_source,
    unified_workbook,
)
from packages.adapters.detail_model import INSTRUCTIONS, base_payloads, detail_request, unpack
from packages.adapters.detail_store import DetailStore
from packages.adapters.model_selection import bind_run_model, model_fingerprint, same_model
from packages.adapters.validation_repair import AUTO_REPAIR_LIMIT, REPAIR_EXHAUSTED
from packages.contracts.common import now, uid
from packages.contracts.detail import (
    DetailArtifact,
    DetailAudit,
    DetailCases,
    DetailDesignCaseBatch,
    DetailEvent,
    DetailInput,
    DetailIntegration,
    DetailResult,
    DetailRun,
    DetailSafety,
    DetailSource,
    DetailStep,
    DetailTask,
    DetailVersion,
)
from packages.domain.core import DomainError

logger = logging.getLogger(__name__)


class DetailEngine(SpecialistExecution):
    run_type, step_type, event_type = DetailRun, DetailStep, DetailEvent
    instructions = INSTRUCTIONS
    request_builder = staticmethod(detail_request)
    execution_prefix, execution_protocol = "detail", "detail-v1"

    def allow_repair(self, run_id):
        if self.store.get(run_id, kind="run")["data"].get("workflow") == REVISION:
            return True  # Each batch has its own bounded repair budget.
        return (
            sum(
                cp.get("attempt", 0)
                for cp in self.store.get(run_id, kind="run")["data"]["checkpoints"].values()
            )
            < 1
        )

    def context_limit_bytes(self, schema):
        return (
            budget()
            if schema.__name__.startswith("DetailDesign")
            else super().context_limit_bytes(schema)
        )

    def checkpoint_repair_request(self, cp, schema, payload, instruction, returned_output, error):
        if schema is DetailDesignCaseBatch:
            for source in (returned_output, cp.get("case_repair_source")):
                repair = case_target_repair(payload, source)
                if repair is None:
                    continue
                cp["case_repair_source"] = copy.deepcopy(source)
                return repair, instruction + (
                    "\n只返回repair_case_ids中的完整用例，其他用例由程序保留。"
                    "根据target_validation_errors更正previous_invalid_cases。"
                    "targets仅填allowed_target_ids中的对应输出。条件性、备选及独立保护通道可作依据，"
                    "须在许可、步骤、输出及验证中说明实际边界，未冻结的通道不发实体命令。"
                    "保留原文的动作条件、计时起点和反馈语义，未具备的功能登记待补，不虚构替代输出。"
                )
        return super().checkpoint_repair_request(cp, schema, payload, instruction, returned_output, error)

    def assemble_checkpoint_result(self, cp, result):
        repair_ids = cp["payload"].get("repair_case_ids")
        if not isinstance(result, DetailDesignCaseBatch) or not repair_ids:
            return result
        if Counter(case.id for case in result.cases) != Counter(repair_ids):
            raise DomainError("STRATEGY_COVERAGE_INVALID", "定向修订只返回指定用例：" + "、".join(repair_ids), 503)
        before = DetailDesignCaseBatch.model_validate(cp["case_repair_source"])
        patches = {case.id: case for case in result.cases}
        before.cases = [patches.get(case.id, case) for case in before.cases]
        return before

    async def call(
        self,
        run_id,
        key,
        role,
        title,
        payload,
        schema,
        validator=None,
        repair_limit=AUTO_REPAIR_LIMIT,
        *,
        instruction=None,
    ):
        cp = self.store.get(run_id, kind="run")["data"]["checkpoints"].get(key)
        if cp and cp["state"] == "completed" and unpack(cp["payload"]) == unpack(payload):
            payload = cp["payload"]
        result = await super().call(
            run_id,
            key,
            role,
            title,
            payload,
            schema,
            validator,
            repair_limit,
            instruction=instruction,
        )
        evidence = getattr(result, "_normalization_evidence", None)
        if evidence:
            checkpoint = self.store.get(run_id, kind="run")["data"]["checkpoints"][key]
            checkpoint["format_normalization"] = evidence
            self.update(run_id, checkpoint=(key, checkpoint))
        return result

    def __init__(self, db, platform, client):
        self.db, self.platform, self.client = db, platform, client
        self.store = DetailStore(db, platform)
        self.wake = asyncio.Event()
        self.active_id = self.active_task = None
        self.timeout = max(30, int(os.getenv("DETAIL_MODEL_TIMEOUT_SECONDS", "900")))
        for row in self.store.list(kind="run", status="running"):
            if row["status"] == "running":
                self.update(
                    row["id"],
                    status="interrupted",
                    recoverable=True,
                    error_code="SERVICE_INTERRUPTED",
                    error="服务重启，继续时查询原会话并复用已完成结果。",
                )

    def task(self, task_id, owner, conn=None):
        task = DetailTask.model_validate(
            self.store.get(task_id, owner, "task", conn)["data"]["public"]
        )
        task.sources = [
            DetailSource.model_validate(r["data"]["public"])
            for r in self.store.list(owner, task_id, "source", conn)
        ]
        return task

    def create_task(self, body, owner, conn):
        if not body.project.strip():
            raise DomainError("VALIDATION_ERROR", "请填写项目名称。", 422)
        task = DetailTask(schema_version="1.0", task_id=uid(), project=body.project.strip())
        self.store.put(
            task.task_id,
            owner,
            task.task_id,
            "task",
            {"public": task.model_dump(mode="json")},
            conn=conn,
        )
        return task

    def prepare_source(self, content, name, kind="card"):
        try:
            return parse_source(content, name, kind)
        except DomainError:
            raise
        except Exception:
            raise DomainError(
                "DETAIL_SOURCE_UNREADABLE", "资料损坏、加密、格式不符或内容无法安全读取。", 422
            ) from None

    def register_source(self, task_id, owner, content, name, parsed, conn, kind="card"):
        self.task(task_id, owner, conn)
        sha = hashlib.sha256(content).hexdigest()
        rows = self.store.list(owner, task_id, "source", conn)
        for row in rows:
            if row["data"]["public"]["sha256"] == sha and row["data"]["public"]["kind"] == kind:
                return DetailSource.model_validate(row["data"]["public"])
        if len(rows) >= 32:
            raise DomainError("DETAIL_FILE_BUDGET", "单任务资料数量已达上限。", 422)
        key = uid()
        relative = f"source/{key}{Path(name).suffix.lower()}"
        path = self.store.directory(task_id, owner) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.chmod(path, 0o400)
        count = len(parsed.get("requirements", parsed.get("signals", parsed.get("pages", []))))
        if kind == "io":
            count = sum(
                len(rows)
                for rows in parsed["tables"].values()
                if rows and "Tag" in rows[0] and "方向" in rows[0]
            )
        source = DetailSource(
            source_id=key,
            kind=kind,
            name=name,
            sha256=sha,
            size=len(content),
            count=count,
            download_url=f"/api/v1/detail/tasks/{task_id}/sources/{key}/download",
        )
        self.store.put(
            key,
            owner,
            task_id,
            "source",
            {"public": source.model_dump(mode="json"), "relative": relative, "input": parsed},
            conn=conn,
        )
        return source

    def create_run(self, task_id, body, owner, conn):
        task = self.task(task_id, owner, conn)
        if body.expected_version_id != task.current_version_id:
            raise DomainError("BASE_VERSION_CONFLICT", "版本已变化，请刷新后提交。", 409)
        runs = self.store.list(owner, task_id, "run", conn)
        if any(
            r["status"] in {"queued", "running"}
            or any(
                cp["state"] in {"requested", "unknown"}
                for cp in r["data"].get("checkpoints", {}).values()
            )
            for r in runs
        ):
            raise DomainError("DETAIL_BUSY", "已有执行或未确认请求，请先恢复或取消。", 409)
        sources, parsed = [], {}
        for key in body.source_ids:
            row = self.store.get(key, owner, "source", conn)
            if row["task_id"] != task_id:
                raise DomainError("NOT_FOUND", status=404)
            source = DetailSource.model_validate(row["data"]["public"])
            if source.kind in parsed:
                raise DomainError(
                    "DETAIL_SOURCE_CONFLICT", "同类资料只能选择一份，避免版本混用。", 422
                )
            path = self.store.file(task_id, owner, row["data"]["relative"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != source.sha256:
                raise DomainError(
                    "DETAIL_SOURCE_CHANGED", "原始资料SHA256不一致，请重新上传。", 409
                )
            sources.append(source)
            parsed[source.kind] = row["data"]["input"]
        if REQUIRED_KINDS - set(parsed):
            raise DomainError("DETAIL_SOURCES_MISSING", "请提供测控需求、控制策略和硬件资料。", 422)
        unified = unified_workbook(parsed["io"])
        if not unified and "diagram" not in parsed:
            raise DomainError(
                "DETAIL_SOURCES_MISSING", "分开提供硬件资料时还需上传硬件配置图。", 422
            )
        try:
            card = build_input(sources, parsed)
        except ValidationError as error:
            fields = [
                f"{'.'.join(map(str, item['loc']))} {item['msg']}"
                for item in error.errors(include_url=False, include_context=False, include_input=False)[:4]
            ]
            raise DomainError(
                "DETAIL_INPUT_INVALID", "详细设计输入字段校验失败。" + "；".join(fields)[:500], 422
            ) from None
        document_workflow = unified or any(r.id.startswith("R1-DOC-") for r in card.requirements)
        legacy_payloads = (
            () if document_workflow else base_payloads(task.project, card, body.information)
        )
        for role, payload, schema in zip(
            ("detail-safety", "detail-cases"),
            legacy_payloads,
            (DetailSafety, DetailCases),
        ):
            size = len(
                json.dumps(
                    detail_request(payload, schema, INSTRUCTIONS[role]),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            )
            if size > 63000:
                raise DomainError(
                    "DETAIL_CONTEXT_BUDGET",
                    f"{role}完整请求为{size}字节，超过上下文预算；请明确子系统范围，不截断原文。",
                    422,
                )
        if not self.client.ready:
            raise DomainError("MODEL_NOT_READY", "模型暂未就绪，资料已保存。", 503)
        request, frozen = body.model_dump(mode="json"), card.model_dump(mode="json")
        fingerprint = checksum(
            [
                REVISION if document_workflow else self.execution_protocol,
                frozen,
                {k: v for k, v in request.items() if k != "expected_version_id"},
            ]
        )
        fingerprint = model_fingerprint(fingerprint)
        for old in runs:
            if old["status"] == "completed" and old["data"]["fingerprint"] == fingerprint:
                return DetailRun.model_validate(old["data"]["public"])
        checkpoints = {}
        for old in reversed(runs):
            if not same_model(conn, old["id"]):
                continue
            # The shared executor verifies each role's exact payload, schema,
            # instructions and protocol before accepting any reusable checkpoint.
            if old["data"]["request"].get("information") == body.information:
                for key, cp in old["data"].get("checkpoints", {}).items():
                    if cp["state"] == "completed" and key not in checkpoints and key != "audit":
                        checkpoints[key] = {**copy.deepcopy(cp), "reused_from_run": old["id"]}
        run = DetailRun(
            schema_version="1.0",
            run_id=uid(),
            task_id=task_id,
            status="queued",
            request=body,
            events=[
                DetailEvent(
                    title="四阶段设计输入已冻结",
                    detail=f"{len(card.requirements)}条需求、{len(card.scenarios)}项工况、{len(card.signals)}个逻辑接口；保留原文、假设及来源差异。",
                )
            ],
        )
        input_id = uid()
        self.store.put(input_id, owner, task_id, "input", {"input": frozen}, conn=conn)
        data = {
            "public": run.model_dump(mode="json"),
            "input_id": input_id,
            "request": request,
            "fingerprint": fingerprint,
            "checkpoints": checkpoints,
            "workflow": REVISION if document_workflow else self.execution_protocol,
        }
        self.store.put(run.run_id, owner, task_id, "run", data, "queued", conn)
        task.current_run_id, task.updated_at = run.run_id, now()
        self.store.put(
            task_id, owner, task_id, "task", {"public": task.model_dump(mode="json")}, conn=conn
        )
        return run

    def frozen_input(self, data, owner=None, conn=None):
        # Immutable input has its own record. Streaming progress only rewrites the
        # small run/checkpoint record, avoiding repeated multi-megabyte commits.
        if "input" in data:
            return data["input"]
        return self.store.get(data["input_id"], owner, "input", conn)["data"]["input"]

    @bind_run_model
    async def process(self, run_id):
        try:
            if self.run(run_id).status in {"completed", "cancelled"}:
                return
            if self.run(run_id).cancel_requested:
                await self.abort_pending(run_id)
                return
            self.update(
                run_id,
                status="running",
                stage="prepare",
                error=None,
                error_code=None,
                recoverable=False,
            )
            row = self.store.get(run_id, kind="run")
            card = DetailInput.model_validate(self.frozen_input(row["data"], row["owner_id"]))
            request = self.run(run_id).request
            project = self.task(row["task_id"], row["owner_id"]).project
            if row["data"].get("workflow") == REVISION:
                from apps.orchestrator.detail_design import run_design

                await run_design(self, run_id, project, card, request)
                return
            a, b = base_payloads(project, card, request.information)
            saved_cases = row["data"]["checkpoints"].get("cases")
            if saved_cases and not saved_cases.get("reused_from_run"):
                # Protocol tightening applies to new requests. A prepared or
                # uncertain legacy request keeps its original scope and session.
                b = saved_cases["payload"]
            self.update(
                run_id,
                stage="parallel",
                event=("两路专业并发设计", "故障安全与操控用例读取同一基线，分别补充专业决策。"),
            )
            tasks = [
                asyncio.create_task(
                    self.call(
                        run_id,
                        "safety",
                        "detail-safety",
                        "故障安全设计",
                        a,
                        DetailSafety,
                        lambda r: validate_safety(card, a, r),
                    )
                ),
                asyncio.create_task(
                    self.call(
                        run_id,
                        "cases",
                        "detail-cases",
                        "操控功能与控制用例",
                        b,
                        DetailCases,
                        lambda r: validate_cases(card, b, r),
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
            errors = [r for r in outcomes if isinstance(r, BaseException)]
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
            safety, design = outcomes
            self.update(
                run_id,
                stage="merge",
                event=(
                    "汇合用例并计算预算",
                    "程序展开保护适用矩阵、共享输出关系及有依据的误差和时延预算。",
                ),
            )
            cases = merge_cases(card, safety, design)
            evaluation = assessments(card)
            payload = integration_payload(
                project, card, safety, cases, evaluation, request.information, case_design=design
            )
            saved_integration = self.store.get(run_id, kind="run")["data"]["checkpoints"].get(
                "integration"
            )
            if saved_integration and not saved_integration.get("reused_from_run"):
                payload = saved_integration["payload"]
            self.update(
                run_id,
                stage="integration",
                event=(
                    "系统集成与全局逻辑审查",
                    "审查全部用例、硬件边界、追溯索引及候选冲突；不重写长文档。",
                ),
            )
            integration = await self.call(
                run_id,
                "integration",
                "detail-integration",
                "系统集成与全局逻辑审查",
                payload,
                DetailIntegration,
                lambda r: compile_integration(card, cases, safety, design, payload, r),
            )
            integration = compile_integration(card, cases, safety, design, payload, integration)
            apply_patches(
                card,
                cases,
                integration.patches,
                {f.id for f in [*safety.findings, *design.findings]},
            )
            self.update(
                run_id,
                stage="validate",
                event=(
                    "程序复核与需求闭环",
                    "检查字段、引用、适用关系、优先关系、共享输出及数值依据。",
                ),
            )
            checks, unresolved = logical_checks(card, cases, integration)
            checks = [
                *card.findings,
                *safety.findings,
                *design.findings,
                *integration.findings,
                *checks,
            ]
            applicability = expand_applicability(card, design.applicability)
            unknown = sum(a.status == "unknown" for a in applicability)
            if unknown:
                checks.append(
                    finding(
                        "APPLICABILITY-UNKNOWN",
                        f"{unknown}项工况与保护适用关系待确认。",
                        ["SOURCE:card", "SOURCE:strategy"],
                    )
                )
            trace = trace_matrix(card, cases, integration)
            missing = [t.requirement_id for t in trace if t.status == "unresponded"]
            if missing:
                checks.append(
                    finding(
                        "REQUIREMENTS-UNRESPONDED",
                        f"{len(missing)}条需求尚缺可核对的设计响应。",
                        missing[:256],
                    )
                )
            for assessment in evaluation:
                if assessment.conclusion in {"fails", "insufficient"}:
                    checks.append(
                        finding(
                            "EFFECT:" + assessment.id,
                            assessment.metric + "：" + assessment.limitation,
                            assessment.refs,
                            "补齐评估依据并按验证计划核定。",
                        )
                    )
            for rule in safety.rules:
                if rule.status in {"conditional", "blocked"}:
                    checks.append(
                        finding(
                            "SAFETY-CONDITION:" + rule.id,
                            "故障安全规则仍附条件或受阻：" + rule.switching,
                            [rule.id, *rule.refs],
                            "核定诊断、动作路径、冗余及恢复条件。",
                        )
                    )
            audit = None
            if request.review_mode == "strict":
                self.update(
                    run_id,
                    stage="audit",
                    event=("独立工程复审", "增加一次独立审查，原三路设计结果继续复用。"),
                )
                audit_payload = {
                    **payload,
                    "integration_result": integration.model_dump(mode="json"),
                }
                audit = await self.call(
                    run_id,
                    "audit",
                    "detail-audit",
                    "独立工程复审",
                    audit_payload,
                    DetailAudit,
                    lambda r: validate_refs(r.findings, allowed_refs(card, cases, safety)),
                )
                checks += audit.findings
            state = (
                "draft"
                if any(f.severity in {"critical", "major"} for f in checks)
                or (audit and audit.verdict == "fail")
                else "ready_for_review"
            )
            result = DetailResult(
                schema_version="1.0",
                project=project,
                input=card,
                safety=safety,
                case_design=design,
                integration=integration,
                cases=cases,
                applicability=applicability,
                trace=trace,
                assessments=evaluation,
                checks=checks,
                audit=audit,
                delivery_state=state,
                metrics={
                    "原始需求": len(card.requirements),
                    "硬件需求": len(card.hardware_requirements),
                    "工况": len(card.scenarios),
                    "逻辑接口": len(card.signals),
                    "控制用例": len(cases),
                    "保护适用关系": len(applicability),
                    "未响应需求": len(missing),
                    "附条件响应": sum(t.status == "conditional" for t in trace),
                    "未决共享输出关系": unresolved,
                    "待确认适用关系": unknown,
                    "已执行动态验证": 0,
                },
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
                    error="执行中断，恢复时查询原会话。",
                )
            raise
        except Exception as error:
            code = getattr(error, "code", "DETAIL_INTERNAL_ERROR")
            unknown = code in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"} or isinstance(
                error, TimeoutError
            )
            if not isinstance(error, (DomainError, TimeoutError)):
                logger.exception("Detailed design failed")
            message = (
                "原请求结果未确认，继续时只查询原会话。"
                if unknown
                else getattr(error, "message", "执行出错，输入及阶段记录已保留。")
            )
            self.update(
                run_id,
                status="interrupted" if unknown or code == REPAIR_EXHAUSTED else "failed",
                error_code="RESULT_UNKNOWN" if unknown else code,
                error=message,
                recoverable=unknown or code == REPAIR_EXHAUSTED
                or code
                in {
                    "SERVICE_INTERRUPTED",
                    "AGENT_PREFLIGHT_UNAVAILABLE",
                    "AGENTS_NOT_READY",
                    "STRATEGY_CONTEXT_BUDGET",
                },
                event=("执行暂停" if unknown or code == REPAIR_EXHAUSTED else "执行失败", message),
            )

    async def publish(self, run_id, result):
        row = self.store.get(run_id, kind="run")
        run, owner = self.run(run_id), row["owner_id"]
        if run.cancel_requested:
            raise asyncio.CancelledError()
        self.update(
            run_id,
            stage="export",
            event=("生成详细设计交付物", "同一版本生成Word、需求追溯Excel及完整结构化JSON。"),
        )
        number = (
            max(
                (
                    r["data"]["public"]["number"]
                    for r in self.store.list(owner, run.task_id, "version")
                ),
                default=0,
            )
            + 1
        )
        key = uid()
        relative = f"output/{key}"
        directory = self.store.directory(run.task_id, owner) / relative
        files = await asyncio.to_thread(render_detail, result, directory)
        artifacts = [
            DetailArtifact(
                key=k,
                name=name,
                sha256=hashlib.sha256((directory / name).read_bytes()).hexdigest(),
                size=(directory / name).stat().st_size,
                download_url=f"/api/v1/detail/tasks/{run.task_id}/versions/{key}/artifacts/{k}",
            )
            for k, name in files.items()
        ]
        version = DetailVersion(
            schema_version="1.0",
            version_id=key,
            task_id=run.task_id,
            run_id=run_id,
            number=number,
            result=result,
            artifacts=artifacts,
        )
        with self.db.engine.begin() as conn:
            current = self.store.get(run_id, owner, "run", conn)
            if current["data"]["public"]["cancel_requested"]:
                raise asyncio.CancelledError()
            self.store.put(
                key,
                owner,
                run.task_id,
                "version",
                {"public": version.model_dump(mode="json"), "relative": relative, "files": files},
                conn=conn,
            )
            task = self.task(run.task_id, owner, conn)
            task.current_version_id, task.updated_at = key, now()
            self.store.put(
                task.task_id,
                owner,
                task.task_id,
                "task",
                {"public": task.model_dump(mode="json")},
                conn=conn,
            )
            completed = DetailRun.model_validate(current["data"]["public"])
            completed.status, completed.version_id, completed.updated_at = "completed", key, now()
            completed.events.append(
                DetailEvent(
                    title="详细设计方案已生成",
                    detail="存在未决项，已标记草稿。"
                    if result.delivery_state == "draft"
                    else "设计资料检查完成，待工程复核。",
                )
            )
            current["data"]["public"] = completed.model_dump(mode="json")
            self.store.put(run_id, owner, run.task_id, "run", current["data"], "completed", conn)
