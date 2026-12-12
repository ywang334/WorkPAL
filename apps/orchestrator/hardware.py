"""Two parallel checks, one short design choice, deterministic physical allocation."""

import asyncio
import copy
import hashlib
import logging
import os
import tempfile
from pathlib import Path

from apps.orchestrator.requirements import checksum
from apps.orchestrator.specialist_execution import SpecialistExecution
from packages.adapters.hardware_compile import (
    compile_hardware,
    compile_review,
    groups_for,
    issue,
    reference_ids,
    validate_capability,
    validate_decision,
    validate_findings,
    validate_review,
)
from packages.adapters.hardware_document import render_hardware
from packages.adapters.hardware_input import (
    compact_context,
    parse_supplement,
    read_hardware_strategy,
    role_context,
)
from packages.adapters.hardware_model import INSTRUCTIONS, hardware_request
from packages.adapters.hardware_store import HardwareStore
from packages.adapters.model_selection import bind_run_model, model_fingerprint, same_model
from packages.adapters.validation_repair import REPAIR_EXHAUSTED
from packages.contracts.common import now, uid
from packages.contracts.hardware import (
    HardwareArtifact,
    HardwareAudit,
    HardwareCabinetChoice,
    HardwareCapability,
    HardwareCatalogItem,
    HardwareDecision,
    HardwareEvent,
    HardwareGroupChoice,
    HardwareInput,
    HardwareInterfaceDecision,
    HardwareInterfaceReview,
    HardwareResult,
    HardwareRun,
    HardwareSource,
    HardwareStart,
    HardwareStep,
    HardwareTask,
    HardwareVersion,
    PhysicalInterface,
)
from packages.domain.core import DomainError
from packages.workpal import configuration

logger = logging.getLogger(__name__)


class HardwareEngine(SpecialistExecution):
    run_type, step_type, event_type = HardwareRun, HardwareStep, HardwareEvent
    instructions = INSTRUCTIONS
    request_builder = staticmethod(hardware_request)
    execution_prefix, execution_protocol = "hardware", "hardware-v1"

    def __init__(self, db, platform, client, strategy):
        self.db, self.platform, self.client, self.strategy = db, platform, client, strategy
        self.store = HardwareStore(db, platform)
        self.wake = asyncio.Event()
        self.active_id = self.active_task = None
        self.timeout = max(30, int(os.getenv("HARDWARE_MODEL_TIMEOUT_SECONDS", "900")))
        for row in self.store.list(kind="run", status="running"):
            if row["status"] == "running":
                self.update(
                    row["id"],
                    status="interrupted",
                    recoverable=True,
                    error_code="SERVICE_INTERRUPTED",
                    error="服务重启；继续执行将查询原请求并复用已完成结果。",
                )

    def allow_repair(self, run_id):
        return (
            sum(
                cp.get("attempt", 0)
                for cp in self.store.get(run_id, kind="run")["data"]["checkpoints"].values()
            )
            < 1
        )

    @staticmethod
    def can_resume_export(data):
        checkpoints = data.get("checkpoints", {})
        return (
            data.get("execution_protocol") == "hardware-workbook-v2"
            and data.get("public", {}).get("stage") in {"validate", "export"}
            and bool(checkpoints)
            and all(cp.get("state") == "completed" for cp in checkpoints.values())
        )

    @staticmethod
    def can_repair_failure(data):
        return SpecialistExecution.can_repair_failure(data) or (
            data.get("public", {}).get("error_code") == "HARDWARE_INTERNAL_ERROR"
            and HardwareEngine.can_resume_export(data)
        )

    def task(self, task_id, owner, conn=None):
        row = self.store.get(task_id, owner, "task", conn)
        task = HardwareTask.model_validate(row["data"]["public"])
        task.sources = [
            HardwareSource.model_validate(r["data"]["public"])
            for r in self.store.list(owner, task_id, "source", conn)
        ]
        return task

    def create_task(self, body, owner, conn):
        if not body.project.strip():
            raise DomainError("VALIDATION_ERROR", "请填写项目名称。", 422)
        task = HardwareTask(schema_version="1.0", task_id=uid(), project=body.project.strip())
        self.store.put(
            task.task_id,
            owner,
            task.task_id,
            "task",
            {"public": task.model_dump(mode="json")},
            conn=conn,
        )
        return task

    def prepare_source(self, content, name, kind="strategy"):
        if (
            not content
            or len(content) > configuration()["chat"]["file_bytes"]
            or kind not in {"strategy", "interfaces", "catalog"}
        ):
            raise DomainError("HARDWARE_FILE_BUDGET", "文件为空、超过配置大小或资料类型无效。", 422)
        if kind != "strategy":
            return parse_supplement(content, name, kind)
        if Path(name).suffix.lower() != ".docx":
            raise DomainError("VALIDATION_ERROR", "请上传第二阶段控制策略Word。", 422)
        try:
            with tempfile.TemporaryDirectory(prefix="hardware-input-") as directory:
                path = Path(directory) / "strategy.docx"
                path.write_bytes(content)
                return read_hardware_strategy(path, name)
        except DomainError:
            raise
        except Exception:
            raise DomainError(
                "HARDWARE_STRATEGY_UNREADABLE", "Word损坏、加密或内容无法解析。", 422
            ) from None

    def register_source(self, task_id, owner, content, name, parsed, conn, kind="strategy"):
        self.task(task_id, owner, conn)
        sha = hashlib.sha256(content).hexdigest()
        for row in self.store.list(owner, task_id, "source", conn):
            if row["data"]["public"]["sha256"] == sha and row["data"]["public"]["kind"] == kind:
                return HardwareSource.model_validate(row["data"]["public"])
        if len(self.store.list(owner, task_id, "source", conn)) >= configuration()["chat"]["attachments"]:
            raise DomainError("HARDWARE_FILE_BUDGET", "单任务资料数量已达上限，请新建任务。", 422)
        key = uid()
        relative = f"source/{key}{Path(name).suffix.lower()}"
        path = self.store.directory(task_id, owner) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.chmod(path, 0o400)
        source = HardwareSource(
            source_id=key,
            kind=kind,
            name=name,
            sha256=sha,
            size=len(content),
            count=len(parsed.signals) if kind == "strategy" else len(parsed),
            download_url=f"/api/v1/hardware/tasks/{task_id}/sources/{key}/download",
        )
        self.store.put(
            key,
            owner,
            task_id,
            "source",
            {
                "public": source.model_dump(mode="json"),
                "relative": relative,
                "input": parsed.model_dump(mode="json") if kind == "strategy" else parsed,
            },
            conn=conn,
        )
        return source

    def create_run(self, task_id, body, owner, conn):
        task = self.task(task_id, owner, conn)
        if body.expected_version_id != task.current_version_id:
            raise DomainError("BASE_VERSION_CONFLICT", "结果版本已变化，请刷新后提交。", 409)
        runs = self.store.list(owner, task_id, "run", conn)
        if any(
            r["status"] in {"queued", "running"}
            or any(
                cp["state"] in {"requested", "unknown"}
                for cp in r["data"].get("checkpoints", {}).values()
            )
            for r in runs
        ):
            raise DomainError("HARDWARE_BUSY", "已有执行或尚未确认的原请求，请先恢复或取消。", 409)
        if body.source_id:
            row = self.store.get(body.source_id, owner, "source", conn)
            if row["task_id"] != task_id or row["data"]["public"]["kind"] != "strategy":
                raise DomainError("NOT_FOUND", status=404)
            path = self.store.file(task_id, owner, row["data"]["relative"])
            card = HardwareInput.model_validate(row["data"]["input"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != card.sha256:
                raise DomainError("HARDWARE_SOURCE_CHANGED", "原Word哈希不一致，请重新上传。", 409)
        else:
            row = self.strategy.store.get(body.strategy_version_id, owner, "version", conn)
            path = self.strategy.store.file(row["task_id"], owner, row["data"]["relative"])
            if (
                hashlib.sha256(path.read_bytes()).hexdigest()
                != row["data"]["public"]["artifact"]["sha256"]
            ):
                raise DomainError("HARDWARE_SOURCE_CHANGED", "上游Word哈希不一致。", 409)
            card = read_hardware_strategy(path, row["data"]["public"]["artifact"]["name"])
        interface_rows = list(body.interfaces)
        catalog = list(body.catalog)
        for key in body.supplement_ids:
            row = self.store.get(key, owner, "source", conn)
            if row["task_id"] != task_id or row["data"]["public"]["kind"] == "strategy":
                raise DomainError("NOT_FOUND", status=404)
            path = self.store.file(task_id, owner, row["data"]["relative"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != row["data"]["public"]["sha256"]:
                raise DomainError("HARDWARE_SOURCE_CHANGED", "补充资料哈希不一致。", 409)
            if row["data"]["public"]["kind"] == "interfaces":
                interface_rows += [
                    PhysicalInterface.model_validate(r) for r in row["data"]["input"]
                ]
            else:
                catalog += [HardwareCatalogItem.model_validate(r) for r in row["data"]["input"]]
        tags = {s.tag for s in card.signals}
        if len({i.tag for i in interface_rows}) != len(interface_rows) or (
            body.workflow == "hardware-v1" and any(i.tag not in tags for i in interface_rows)
        ):
            raise DomainError(
                "HARDWARE_INTERFACE_CONFLICT", "物理接口位号重复或未出现在上游信号台账中。", 422
            )
        if len({c.id for c in catalog}) != len(catalog):
            raise DomainError("HARDWARE_CATALOG_CONFLICT", "硬件目录编号重复。", 422)
        physical = {i.tag: i for i in interface_rows}
        for signal in card.signals:
            signal.interface = physical.get(signal.tag)
        if not self.client.ready:
            raise DomainError("MODEL_NOT_READY", "模型暂未就绪，资料已保存。", 503)
        if body.workflow == "hardware-workbook-v2":
            body = body.model_copy(update={"interfaces": interface_rows})
        request = body.model_dump(mode="json")
        frozen = card.model_dump(mode="json")
        catalog_data = [c.model_dump(mode="json") for c in catalog]
        fingerprint = checksum(
            [
                body.workflow,
                frozen,
                catalog_data,
                {k: v for k, v in request.items() if k != "expected_version_id"},
            ]
        )
        fingerprint = model_fingerprint(fingerprint)
        for old in runs:
            if old["status"] == "completed" and old["data"]["fingerprint"] == fingerprint:
                return HardwareRun.model_validate(old["data"]["public"])
        run = HardwareRun(
            schema_version="1.0",
            run_id=uid(),
            task_id=task_id,
            status="queued",
            request=body,
            events=[
                HardwareEvent(
                    title="设计输入已冻结",
                    detail=f"已登记{len(card.signals)}个逻辑信号，按实际提资识别物理通道。"
                    if card.signals
                    else "已冻结完整控制策略原文，接口由本轮逐对象展开。",
                )
            ],
        )
        checkpoints = {}
        for old in reversed(runs):
            if not same_model(conn, old["id"]):
                continue
            if body.workflow == "hardware-workbook-v2":
                saved = old["data"]
                plan = saved["checkpoints"].get("workbook/plan")
                if (
                    old["status"] == "failed"
                    and saved["fingerprint"] == fingerprint
                    and saved["public"].get("error") == "接口展开存在重复Tag。"
                    and plan
                    and plan["state"] == "completed"
                    and plan["payload"]["project"] == task.project
                ):
                    keys = ["workbook/plan"] + [
                        "workbook/author/" + job["id"] for job in plan["result"]["jobs"]
                    ]
                    if all(
                        saved["checkpoints"].get(key, {}).get("state") == "completed" for key in keys
                    ):
                        checkpoints = {
                            key: {
                                **copy.deepcopy(saved["checkpoints"][key]),
                                "reused_from_run": old["id"],
                            }
                            for key in keys
                        }
                        break
                continue
            if (
                old["data"].get("execution_protocol", "hardware-v1") == body.workflow
                and old["data"].get("input") == frozen
                and old["data"].get("catalog") == catalog_data
                and old["data"]["request"].get("information") == body.information
            ):
                for key, cp in old["data"].get("checkpoints", {}).items():
                    if (
                        key in {"interface", "capability", "design"}
                        and cp["state"] == "completed"
                        and key not in checkpoints
                    ):
                        checkpoints[key] = copy.deepcopy(cp)
                        checkpoints[key]["reused_from_run"] = old["id"]
        data = {
            "execution_protocol": body.workflow,
            "public": run.model_dump(mode="json"),
            "input": frozen,
            "catalog": catalog_data,
            "request": request,
            "fingerprint": fingerprint,
            "checkpoints": checkpoints,
        }
        self.store.put(run.run_id, owner, task_id, "run", data, "queued", conn)
        task.current_run_id, task.updated_at = run.run_id, now()
        self.store.put(
            task_id, owner, task_id, "task", {"public": task.model_dump(mode="json")}, conn=conn
        )
        return run

    def program_stage(self, run_id, key, role, title, payload, result, activity):
        """Record deterministic missing-input handling without inventing inference."""
        current = self.run(run_id)
        if current.cancel_requested:
            raise asyncio.CancelledError()
        old = next((s for s in current.steps if s.key == key), None)
        checkpoint = {
            "mode": "program",
            "state": "completed",
            "schema": type(result).__name__,
            "fingerprint": checksum(
                [payload, result.model_dump(mode="json"), "hardware-program-v1"]
            ),
            "result": result.model_dump(mode="json"),
        }
        self.update(
            run_id,
            checkpoint=(key + "-program-v1", checkpoint),
            step=HardwareStep(
                key=key,
                role=role,
                title=title,
                status="completed",
                started_at=old.started_at if old else now(),
                finished_at=now(),
                activity=activity,
                summary=result.summary,
            ),
            event=(title + "完成", activity),
        )
        return result

    async def interface_review(self, run_id, card, context, payload):
        saved = self.store.get(run_id, kind="run")["data"]["checkpoints"].get("interface")
        if saved and saved.get("schema") == "HardwareInterfaceReview":
            return await self.call(
                run_id,
                "interface",
                "hardware-interface",
                "工艺接口核查",
                saved["payload"],
                HardwareInterfaceReview,
                lambda r: validate_review(card, context, r),
            )
        scope_id = payload["review_scope"]["id"]
        result = await self.call(
            run_id,
            "interface",
            "hardware-interface",
            "工艺接口核查",
            payload,
            HardwareInterfaceDecision,
            lambda r: compile_review(card, context, scope_id, r),
        )
        return compile_review(card, context, scope_id, result)

    async def capability_review(self, run_id, card, catalog, payload):
        saved = self.store.get(run_id, kind="run")["data"]["checkpoints"].get("capability")
        pending = saved and saved.get("state") in {"requested", "unknown"}
        if not catalog and not pending:
            result = HardwareCapability(
                schema_version="1.0",
                summary="未提供硬件目录，具体型号及能力匹配待确认。",
                candidates=[],
                findings=[
                    issue(
                        "NO-HARDWARE-CATALOG",
                        "未提供硬件目录，无法验证具体型号的能力与兼容关系。",
                        [card.signals[0].id],
                        "请补充实际硬件目录及厂家参数依据。",
                    )
                ],
            )
            return self.program_stage(
                run_id,
                "capability",
                "hardware-capability",
                "硬件能力预审",
                {"catalog": [], "input_sha256": card.sha256},
                result,
                "目录为空，程序登记待选型事项；本次不新增模型请求。",
            )
        selected_payload = (
            saved["payload"]
            if saved and not saved.get("payload", {}).get("reference_protocol")
            else payload
        )
        return await self.call(
            run_id,
            "capability",
            "hardware-capability",
            "硬件能力预审",
            selected_payload,
            HardwareCapability,
            lambda r: validate_capability(catalog, card, r),
        )

    def payloads(self, project, card, catalog, request):
        context = role_context(card)
        definitions = list(dict.fromkeys(s.definition for s in card.signals))
        signal_rows = {
            "columns": ["id", "tag", "direction", "definition_index", "interface"],
            "definitions": definitions,
            "rows": [
                [
                    s.id,
                    s.tag,
                    s.direction,
                    definitions.index(s.definition),
                    s.interface.model_dump(exclude={"tag"}, exclude_none=True)
                    if s.interface
                    else None,
                ]
                for s in card.signals
            ],
        }
        common = {
            "project": project,
            "information": request.information,
            "source": {"name": card.name, "sha256": card.sha256},
        }
        scope_id = "scope_" + checksum([common, signal_rows, compact_context(context)])
        interface = {
            **common,
            "signals": signal_rows,
            "context": compact_context(context),
            "review_scope": {
                "id": scope_id,
                "signal_count": len(card.signals),
                "fact_count": len(context),
            },
            "reference_protocol": "listed-v2",
        }
        capability = {
            **common,
            "signals": signal_rows,
            "physical_requirements": compact_context(
                [f for f in context if f.get("section", "").startswith(("2.", "一、"))]
            ),
            "catalog": [c.model_dump(exclude_none=True) for c in catalog],
            "reference_protocol": "listed-v2",
            "constraints": {
                "spare_percent": request.spare_percent,
                "cabinet_width_mm": request.cabinet_width_mm,
            },
        }
        return context, interface, capability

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
                recoverable=False,
                error=None,
                error_code=None,
                stage="prepare",
            )
            row = self.store.get(run_id, kind="run")
            card = HardwareInput.model_validate(row["data"]["input"])
            catalog = [HardwareCatalogItem.model_validate(c) for c in row["data"]["catalog"]]
            request = HardwareStart.model_validate(row["data"]["request"])
            project = self.task(row["task_id"], row["owner_id"]).project
            if row["data"].get("execution_protocol") == "hardware-workbook-v2":
                from apps.orchestrator.hardware_workbook import run_workbook

                await run_workbook(self, run_id, card, catalog, request, project)
                return
            context, a, b = self.payloads(project, card, catalog, request)
            self.update(
                run_id,
                stage="parallel",
                event=("两路专业并发核查", "工艺接口核查与硬件能力预审读取同一版本，互不等待。"),
            )
            tasks = [
                asyncio.create_task(self.interface_review(run_id, card, context, a)),
                asyncio.create_task(self.capability_review(run_id, card, catalog, b)),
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
            interface, capability = outcomes
            groups = groups_for(card)
            payload = {
                "project": project,
                "information": request.information,
                "groups": groups,
                "required_group_ids": [g["id"] for g in groups],
                "catalog": [c.model_dump(exclude_none=True) for c in catalog],
                "interface_review": interface.model_dump(
                    exclude={"reviewed_ids", "schema_version"}
                ),
                "capability": capability.model_dump(exclude={"schema_version"}),
                "constraints": b["constraints"],
            }
            self.update(
                run_id,
                stage="design",
                event=("汇合并选择硬件配置", "模型只决定设备组合与隔离分组，程序完成逐点分配。"),
            )
            saved_design = self.store.get(run_id, kind="run")["data"]["checkpoints"].get("design")
            pending_design = saved_design and saved_design.get("state") in {"requested", "unknown"}
            if not catalog and not pending_design:
                domains = list(dict.fromkeys(g["spec"]["domain"] for g in groups))
                cabinets = [
                    HardwareCabinetChoice(id=f"CAB{i + 1:02}", name="待选型分区", domain=domain)
                    for i, domain in enumerate(domains)
                ]
                domain_map = {c.domain: c.id for c in cabinets}
                decision = HardwareDecision(
                    schema_version="1.0",
                    summary="缺少硬件目录，保留待选型配置及未决事项，不生成具体型号和地址。",
                    cabinets=cabinets,
                    groups=[
                        HardwareGroupChoice(
                            group_id=g["id"], cabinet_id=domain_map[g["spec"]["domain"]]
                        )
                        for g in groups
                    ],
                )
                validate_decision(card, catalog, capability, decision)
                self.program_stage(
                    run_id,
                    "design",
                    "hardware-design",
                    "硬件配置设计",
                    payload,
                    decision,
                    "目录为空，程序保留待定配置；本次不新增模型请求。",
                )
            else:
                decision = await self.call(
                    run_id,
                    "design",
                    "hardware-design",
                    "硬件配置设计",
                    saved_design["payload"] if pending_design else payload,
                    HardwareDecision,
                    lambda r: validate_decision(card, catalog, capability, r),
                )
            self.update(
                run_id,
                stage="allocate",
                event=("分配物理地址与端子", "按隔离域、卡件容量和备用规则确定模块与通道。"),
            )
            modules, allocations, checks = compile_hardware(
                card, catalog, capability, decision, request
            )
            self.update(
                run_id,
                stage="validate",
                event=("一致性校验", "核对覆盖、兼容、容量、隔离和物理地址唯一性。"),
            )
            checks = [*interface.findings, *capability.findings, *checks]
            if interface.proposed_signals:
                checks.append(
                    issue(
                        "PROPOSED-SIGNALS",
                        "存在待工艺确认的新增接口：" + "；".join(interface.proposed_signals),
                    )
                )
            audit = None
            if request.review_mode == "strict":
                self.update(
                    run_id,
                    stage="audit",
                    event=("独立工程复审", "增加一次独立模型复审，保留程序校验与未决事项。"),
                )
                allowed = (
                    reference_ids(card)
                    | {c.id for c in catalog}
                    | {c.id for c in decision.cabinets}
                    | {g["id"] for g in groups}
                )
                audit = await self.call(
                    run_id,
                    "audit",
                    "hardware-audit",
                    "独立工程复审",
                    {
                        **b,
                        "decision": decision.model_dump(),
                        "allocations": {
                            "columns": [
                                "signal_id",
                                "status",
                                "physical_address",
                                "cabinet_terminal",
                            ],
                            "rows": [
                                [r.signal_id, r.status, r.physical_address, r.cabinet_terminal]
                                for r in allocations
                            ],
                        },
                        "checks": [f.model_dump() for f in checks],
                    },
                    HardwareAudit,
                    lambda r: validate_findings(r.findings, allowed),
                )
                checks += audit.findings
            state = (
                "draft"
                if any(f.severity in {"major", "critical"} for f in checks)
                or audit
                and audit.verdict == "fail"
                else "ready_for_review"
            )
            result = HardwareResult(
                schema_version="1.0",
                project=project,
                input=card,
                catalog=catalog,
                interface_review=interface,
                capability=capability,
                decision=decision,
                modules=modules,
                allocations=allocations,
                audit=audit,
                checks=checks,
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
                    error="执行中断，恢复将查询原会话。",
                )
            raise
        except Exception as error:
            code = getattr(error, "code", "HARDWARE_INTERNAL_ERROR")
            unknown = code in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"} or isinstance(
                error, TimeoutError
            )
            message = (
                "原请求结果尚未确认，继续执行只查询原会话。"
                if unknown
                else getattr(error, "message", "执行出错，已保留输入及阶段记录。")
            )
            if not isinstance(error, (DomainError, TimeoutError)):
                logger.exception("Hardware design failed")
            review_budget = False
            if code == "STRATEGY_CONTEXT_BUDGET" and self.run(run_id).stage == "audit":
                data = self.store.get(run_id, kind="run")["data"]
                review_budget = data.get("execution_protocol") == "hardware-workbook-v2" and all(
                    cp["state"] == "completed" for cp in data["checkpoints"].values()
                )
            export_failure = code == "HARDWARE_INTERNAL_ERROR" and self.can_resume_export(
                self.store.get(run_id, kind="run")["data"]
            )
            self.update(
                run_id,
                status="interrupted" if unknown or code == REPAIR_EXHAUSTED or export_failure else "failed",
                error_code="RESULT_UNKNOWN" if unknown else code,
                error=message,
                recoverable=unknown or code == REPAIR_EXHAUSTED or review_budget or export_failure
                or code
                in {"SERVICE_INTERRUPTED", "AGENT_PREFLIGHT_UNAVAILABLE", "AGENTS_NOT_READY"},
                event=("执行暂停" if unknown or code == REPAIR_EXHAUSTED or export_failure else "执行失败", message),
            )

    async def publish(self, run_id, result):
        row = self.store.get(run_id, kind="run")
        run, owner = self.run(run_id), row["owner_id"]
        if run.cancel_requested:
            raise asyncio.CancelledError()
        self.update(
            run_id,
            stage="export",
            event=("生成统一设计工作簿", "分配表、模块柜位、端子、场景统计及BOM由同一台账派生。")
            if result.workbook
            else ("生成分配表与硬件配置图", "Excel、SVG和PDF使用同一份结构化配置。"),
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
        if result.workbook:
            from packages.adapters.hardware_workbook import render_workbook

            files = await asyncio.to_thread(render_workbook, result, directory)
        else:
            files = await asyncio.to_thread(render_hardware, result, directory)
        artifacts = [
            HardwareArtifact(
                key=k,
                name=name,
                sha256=hashlib.sha256((directory / name).read_bytes()).hexdigest(),
                size=(directory / name).stat().st_size,
                download_url=f"/api/v1/hardware/tasks/{run.task_id}/versions/{key}/artifacts/{k}",
            )
            for k, name in files.items()
        ]
        version = HardwareVersion(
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
            completed = HardwareRun.model_validate(current["data"]["public"])
            completed.status, completed.version_id, completed.updated_at = "completed", key, now()
            completed.events.append(
                HardwareEvent(
                    title="分配表与硬件配置图已生成",
                    detail="有未决事项，已标记为草稿。"
                    if result.delivery_state == "draft"
                    else "物理设计已整理，待工程复核。",
                )
            )
            current["data"]["public"] = completed.model_dump(mode="json")
            self.store.put(run_id, owner, run.task_id, "run", current["data"], "completed", conn)
