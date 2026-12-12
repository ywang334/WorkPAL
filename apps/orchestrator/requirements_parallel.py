"""Independent professional jobs followed by one concurrent final audit pass."""

import asyncio
import copy
import re
from datetime import datetime
from itertools import zip_longest

import httpx

from packages.adapters.opencode import PREFLIGHT_RETRY_DELAYS, OpenCodePreflightError
from packages.adapters.pipeline_output import observe_output
from packages.adapters.requirements_batches import evidence_rows
from packages.adapters.requirements_harness import (
    audit_page,
    audit_units,
    current_design_payload,
    result_counts,
)
from packages.adapters.requirements_json import json_request
from packages.adapters.requirements_transport import validate_delta
from packages.adapters.requirements_validate import (
    CATEGORIES,
    LABELS,
    ROLES,
    all_requirements,
    missing_issue_closure_basis,
    validate_card,
)
from packages.adapters.validation_repair import AUTO_REPAIR_LIMIT, exhausted
from packages.contracts.common import now, uid
from packages.contracts.requirements import (
    CardActiveStep,
    CardAnalysisStage,
    CardAuditStage,
    CardChange,
    CardIssue,
    CardRequirement,
    CardRound,
    CardRun,
    CardRunEvent,
    CardTask,
    CardWorkPlan,
    EngineeringValue,
    RequirementDetail,
)
from packages.contracts.requirements_document import RequirementDocumentReview
from packages.domain.core import DomainError

VERSION = "parallel-v2"
CONTEXT_TARGET = 28000
CONCURRENCY = 5
TOPICS = {
    "R1": ("功能", "控制需求", "控制系统", "边界", "接口"),
    "R2": ("工况", "模式", "切换", "生命周期", "恢复", "启停"),
    "R3": ("指标", "性能", "精度", "动态", "验收", "计算"),
    "R4": ("保护", "定值", "安全", "隔离", "表决"),
    "R5": ("设备", "配置", "测点", "量程", "执行机构", "仪表"),
}


class ModelSlots(asyncio.Semaphore):
    def __init__(self):
        super().__init__(CONCURRENCY)
        self.uncertain = False


def register_declared_gaps(stage, category):
    """Trace an already-declared unknown; never invent or change a number."""
    from apps.orchestrator.requirements import checksum

    existing = {item.id for item in stage.issues}
    for item in stage.requirements:
        unknown = [value.name for value in item.values if value.value is None]
        if not unknown and item.evidence_status not in {"source_gap", "conflict"}:
            continue
        key = "ISS-DECLARED-GAP-" + checksum(item.id)[:16]
        if key not in existing:
            stage.issues.append(
                CardIssue(
                    id=key,
                    severity="critical" if category == "R4" else "major",
                    category="source_gap",
                    owner_role=ROLES[category],
                    description=item.id
                    + "已声明资料缺口或未知参数"
                    + ("：" + "、".join(unknown) if unknown else ""),
                    requirement_ids=[item.id],
                    evidence_ids=item.evidence_ids,
                    required_material="补充本项适用的项目依据与缺失参数",
                    impact="当前不能作为完整或批准设计结论",
                    next_action="由责任专业根据正式依据复核，未知值保持未知",
                    status="unresolved",
                )
            )
            existing.add(key)
        item.issue_ids = list(dict.fromkeys([*item.issue_ids, key]))
    return stage


def partition_evidence(groups, *, structured=False):
    """Keep whole original rows; route sections, with every row assigned."""
    assignments = {category: [] for category in ROLES}
    topic = ""
    previous_source = None
    for metadata, row in evidence_rows({"evidence_records": groups}):
        source = metadata.get("source_id")
        if source != previous_source:
            topic, previous_source = "", source
        text = str(row[metadata["columns"].index("excerpt")])
        headings = [line for line in text.splitlines() if re.match(r"^\s*#{1,4}\s", line)]
        if headings:
            topic = headings[-1]
        matched = [
            category for category, words in TOPICS.items() if any(word in topic for word in words)
        ]
        row_type = re.match(r"^\|\s*(CF|OP|PF|PT|MS|AC|EQ)-\d{2}\s*\|", text)
        if structured and row_type:
            matched = [
                {
                    "CF": "R1",
                    "OP": "R2",
                    "PF": "R3",
                    "PT": "R4",
                    "MS": "R5",
                    "AC": "R5",
                    "EQ": "R5",
                }[row_type[1]]
            ]
        if not matched:
            # Untitled/common sections are not silently lost or summarized.
            matched = list(ROLES) if not topic or "原则" in topic else ["R1"]
        for category in matched:
            assignments[category].append((metadata, row))
    return assignments


def groups_from_rows(rows):
    groups = []
    for metadata, row in rows:
        if not groups or {k: v for k, v in groups[-1].items() if k != "rows"} != metadata:
            groups.append({**metadata, "rows": []})
        groups[-1]["rows"].append(copy.deepcopy(row))
    return groups


def status(engine, run_id, phase, title, summary=""):
    row = engine.store.get(run_id, kind="run")
    run = CardRun.model_validate(row["data"]["public"])
    run.stage, run.round = phase, None
    engine.emit(row, run, "started", title, summary)


def update_activity(engine, run_id, key, session, activity):
    row = engine.store.get(run_id, kind="run")
    run = CardRun.model_validate(row["data"]["public"])
    cp = row["data"]["checkpoints"].get(key, {})
    if (
        run.status != "running"
        or run.cancel_requested
        or cp.get("session_id") != session
        or cp.get("state") != "requested"
    ):
        return
    step = next((item for item in run.active_stages if item.stage == key), None)
    if not step:
        return
    titles = {
        "submitted": "任务已发送",
        "processing": "模型正在处理",
        "receiving": "正在生成分析结果",
        "returned": "模型已返回结果",
        "validating": "核对分析结果与依据",
        "confirming": "查询原请求状态",
    }
    title = titles.get(activity.get("state"))
    if not title:
        return
    summary = str(activity.get("summary") or "")[:2000]
    changed = title != step.activity
    new_summary = bool(summary and summary != step.detail)
    step.activity = title
    step.updated_at = now()
    step.output_characters = max(step.output_characters, int(activity.get("characters") or 0))
    if summary:
        step.detail = summary
    if changed or new_summary:
        run.events.append(
            CardRunEvent(
                event_id=uid(),
                at=now(),
                stage=key,
                role=step.role,
                kind="progress",
                title="分析摘要已返回" if new_summary else title,
                summary=summary if new_summary else "",
                input_records=step.input_records,
                attempt=step.attempt,
            )
        )
    engine.save_run(row, run)


def persist(engine, run_id, key, cp, role, kind, title, summary="", *, increment=False):
    """Read current state before each write; parallel jobs never save stale maps."""
    row = engine.store.get(run_id, kind="run")
    run = CardRun.model_validate(row["data"]["public"])
    row["data"]["checkpoints"][key] = copy.deepcopy(cp)
    run.active_stages = [step for step in run.active_stages if step.stage != key]
    attempt = cp.get("format_repair_count", 0) + 1
    source_payload = cp.get("input_payload", {})
    count = (
        len(source_payload.get("sources", []))
        if source_payload.get("document_protocol")
        else len(evidence_rows(source_payload))
    )
    if source_payload.get("document_protocol") and not count:
        count = sum(len(g["sources"]) for g in source_payload.get("source_groups", []))
    if kind in {"started", "recovered", "progress"}:
        run.active_stages.append(
            CardActiveStep(
                stage=key,
                role=role,
                title=title,
                started_at=cp["started_at"],
                input_records=count,
                attempt=attempt,
                activity=title,
                detail=summary[:2000],
                updated_at=now(),
            )
        )
    if increment:
        run.completed_stages += 1
        if source_payload.get("document_protocol"):
            saved = {
                k.removeprefix("analysis/"): v["result"]
                for k, v in row["data"]["checkpoints"].items()
                if k.startswith("analysis/") and v["state"] == "completed"
            }
            for k, v in row["data"]["checkpoints"].items():
                if k.startswith("editing/") and v["state"] == "completed":
                    saved[k.removeprefix("editing/")] = v["result"]
            for k, v in row["data"]["checkpoints"].items():
                if k.startswith("revision/") and v["state"] == "completed":
                    saved[k.removeprefix("revision/")] = v["result"]
            run.draft_counts.update(
                document_parts=len(saved),
                document_blocks=sum(len(v["blocks"]) for v in saved.values()),
            )
    if cp["state"] == "blocked" and key not in run.incomplete_stages:
        run.incomplete_stages.append(key)
    duration = None
    if kind in {"completed", "warning", "retry", "failed"}:
        duration = max(
            0,
            (
                datetime.fromisoformat(now()) - datetime.fromisoformat(cp["started_at"])
            ).total_seconds(),
        )
    run.events.append(
        CardRunEvent(
            event_id=uid(),
            at=now(),
            stage=key,
            role=role,
            kind=kind,
            title=title,
            summary=summary[:2000],
            attempt=attempt,
            input_records=count,
            duration_seconds=duration,
        )
    )
    engine.save_run(row, run)


def check_stage(stage, payload, schema):
    if payload.get("document_protocol"):
        from apps.orchestrator.requirements_document import check_document_stage

        check_document_stage(stage, payload)
        return
    if schema is CardAnalysisStage:
        if payload.get("review_only") and (
            stage.requirements or stage.scenarios or stage.equipment
        ):
            raise ValueError("已登记的原文条目只作复核，不能重新命名或改写对象")
        if payload.get("review_only"):
            own = {item["id"] for item in payload.get("existing_requirements", [])}
            if any(
                not item.requirement_ids or set(item.requirement_ids) - own for item in stage.issues
            ):
                raise ValueError("复核意见必须定位本批已登记条目，不能把其他分片不在本片当作缺口")
        register_declared_gaps(stage, payload["category"])
        validate_delta(stage, payload)
        if payload["category"] != "R2" and stage.scenarios:
            raise ValueError("只有控制模式专业可以定义工况")
        if payload["category"] != "R5" and stage.equipment:
            raise ValueError("只有测控配置专业可以定义设备")
        for issue in stage.issues:
            if issue.owner_role != ROLES[payload["category"]]:
                raise ValueError("专业不能修改其他责任角色的问题")
    if schema is CardAuditStage:
        data = payload.get("result", payload)
        valid_requirements = {
            item["id"] for field in CATEGORIES.values() for item in data.get(field, [])
        }
        valid_evidence = {
            row[metadata["columns"].index("evidence_id")]
            for metadata, row in evidence_rows(payload)
        }
        for issue in stage.issues:
            if (
                set(issue.requirement_ids) - valid_requirements
                or set(issue.evidence_ids) - valid_evidence
            ):
                raise ValueError("审核问题只能引用本片完整条目与已有原文")
            if issue.status not in {"open", "unresolved"}:
                raise ValueError("最终审核只报告待处理问题，不自动关闭专业遗留")
            if payload.get("grounded_audit"):
                quote = re.search(r"【原文：([\s\S]{8,500}?)】", issue.description)
                texts = {
                    row[metadata["columns"].index("evidence_id")]: row[
                        metadata["columns"].index("excerpt")
                    ]
                    for metadata, row in evidence_rows(payload)
                }
                source_match = quote and any(
                    quote[1] in texts.get(key, "") for key in issue.evidence_ids
                )
                issue_field_match = quote and any(
                    original["id"] in issue.description
                    and any(
                        quote[1] in str(original.get(field, ""))
                        for field in ("closure_reason", "description", "status")
                    )
                    for original in [*data.get("issues", []), *data.get("issue_resolutions", [])]
                )
                if not source_match and not issue_field_match:
                    raise ValueError(
                        "新增审核问题须在description中包含【原文：至少8字的逐字引文】，且引文存在于其evidence_ids对应原文，或明确点名的本片问题字段。不得推测未给出的事实或把其他分片不在本片当作缺失。"
                    )
                if len(re.sub(r"【原文：[\s\S]*?】", "", issue.description).strip()) < 8:
                    raise ValueError(
                        "只有原文引文不构成审核问题；请说明本片具体字段与原文的矛盾或实际缺项"
                    )
                if payload.get("audit_scope", {}).get("source_only"):
                    quotes = re.findall(r"【原文：([\s\S]{8,500}?)】", issue.description)
                    supported = {
                        text
                        for text in quotes
                        if any(text in texts.get(key, "") for key in issue.evidence_ids)
                    }
                    explicit_gap = any(
                        word in text
                        for text in supported
                        for word in ("未提供", "待确认", "尚未确定", "待补充", "资料缺失")
                    )
                    if not explicit_gap and len(supported) < 2:
                        raise ValueError(
                            "本片仅含来源记录，不能推断其他片业务条目缺失；只报告原文明示未决内容，或附两段逐字原文说明实际冲突"
                        )


async def stage(engine, run_id, key, role, schema, payload, instruction, semaphore):
    from apps.orchestrator.requirements import checksum

    payload = {**payload, "response_protocol": "json-message-v1"}
    row = engine.store.get(run_id, kind="run")
    cp = copy.deepcopy(row["data"]["checkpoints"].get(key))
    fingerprint = checksum([payload, instruction, schema.model_json_schema()])
    if cp and cp["fingerprint"] != fingerprint:
        raise DomainError("CHECKPOINT_CONFLICT", "并行任务的冻结输入不一致：" + key, 409)

    def retain_unproven_findings(result):
        if schema is not CardAnalysisStage:
            return result
        source = {
            row[metadata["columns"].index("evidence_id")]: metadata
            for metadata, row in evidence_rows(payload)
        }
        unsupported = [
            item
            for item in result.issues
            if missing_issue_closure_basis(item)
            or (
                item.severity == "critical"
                and item.status in {"resolved", "not_applicable"}
                and any(
                    source.get(key, {}).get("source_type") != "approved_design"
                    or source.get(key, {}).get("evidence_status") != "direct"
                    for key in item.closure_evidence_ids
                )
            )
        ]
        if unsupported:
            cp.setdefault("closure_adjustments", []).append(
                {
                    "at": now(),
                    "reason": "关闭缺少有效原因或依据，保留为未闭环；关键问题须有直接批准来源。原始意见和已有事实完整保存。",
                    "original_issues": [item.model_dump(mode="json") for item in unsupported],
                }
            )
            for item in unsupported:
                item.status = "unresolved"
                item.closure_reason = ""
                item.closure_evidence_ids = []
            cp["result"] = result.model_dump(mode="json")
            persist(
                engine,
                run_id,
                key,
                cp,
                role,
                "warning",
                "保留待复核问题",
                "、".join(item.id for item in unsupported)
                + "缺少关闭依据，已保留为未闭环；继续使用已保存分析结果。",
            )
        return result

    if cp and cp["state"] in {"completed", "blocked"}:
        return retain_unproven_findings(schema.model_validate(cp["result"]))

    def complete(result, title):
        cp.update(state="completed", result=result.model_dump(mode="json"), completed_at=now())
        persist(engine, run_id, key, cp, role, "completed", title, result.summary, increment=True)
        return result

    if (
        cp and schema is RequirementDocumentReview
        and cp["state"] in {"creating", "failed", "repair_pending"}
        and cp.get("error_code") in {None, "AGENT_OUTPUT_INVALID"}
        and isinstance(cp.get("invalid_output"), dict)
        and cp.get("invalid_digest") == checksum(cp["invalid_output"])
    ):
        try:
            previous = schema.model_validate(cp["invalid_output"])
            check_stage(previous, payload, schema)
        except ValueError:
            pass
        else:
            if engine.run(run_id).cancel_requested:
                raise asyncio.CancelledError()
            if cp.get("invalid_session_id"):
                cp["session_id"] = cp["invalid_session_id"]
            cp["revalidation"] = {"at": now(), "previous_error_code": cp.pop("error_code", None)}
            return complete(previous, "原审核回复重新校验通过 · 未新增模型请求")
    if not cp:
        cp = dict(
            fingerprint=fingerprint,
            input_payload=payload,
            instruction=instruction,
            role=role,
            schema=schema.__name__,
            session_id=None,
            state="creating",
            started_at=now(),
        )
    preflight_delays = iter(PREFLIGHT_RETRY_DELAYS)
    while True:
        if engine.run(run_id).cancel_requested:
            raise asyncio.CancelledError()
        try:
            async with semaphore:
                if engine.run(run_id).cancel_requested:
                    raise asyncio.CancelledError()
                if semaphore.uncertain and cp["state"] not in {"requested", "unknown"}:
                    persist(
                        engine,
                        run_id,
                        key,
                        cp,
                        role,
                        "warning",
                        "等待原请求确认",
                        "仍有在途请求未确认，暂不发送新任务。",
                    )
                    raise DomainError(
                        "REQUIREMENTS_DISPATCH_PAUSED", "先查询原请求，再发送后续任务", 503
                    )
                if cp["state"] in {"requested", "unknown"}:
                    persist(
                        engine,
                        run_id,
                        key,
                        cp,
                        role,
                        "recovered",
                        "查询原任务",
                        "只查询原会话，不重复提交。",
                    )
                    if hasattr(engine.client, "recover_requirements_json"):
                        operation = engine.client.recover_requirements_json(
                            cp["session_id"], schema, role, budget=engine.timeout
                        )
                    else:
                        operation = engine.client.recover(
                            cp["session_id"], schema, role, budget=engine.timeout,
                            abort_on_timeout=False,
                        )
                    result = await observe_output(
                        engine.client, run_id, f"{key}|{role}", cp["session_id"], role, operation,
                    )
                else:
                    if not cp["session_id"]:
                        try:
                            cp["session_id"] = await engine.client.create_session(
                                "requirements/" + run_id + "/" + key
                            )
                        except httpx.HTTPError as error:
                            raise OpenCodePreflightError(
                                "执行服务连接中断，会话尚未确认；本次尚未发送模型分析请求。",
                                error,
                                code="AGENT_SESSION_UNAVAILABLE",
                            ) from error
                    if engine.run(run_id).cancel_requested:
                        raise asyncio.CancelledError()
                    cp["state"], cp["started_at"] = "requested", now()
                    if cp.get("format_repair_count"):
                        start_title = "修复完整任务结果"
                    elif payload.get("document_protocol") and key.startswith(
                        ("analysis/", "revision/", "editing/")
                    ):
                        action = (
                            "编写正文"
                            if key.startswith("analysis/")
                            else "按审核意见修订"
                            if key.startswith("revision/")
                            else "精简正文"
                        )
                        start_title = action + " · " + str(payload.get("job_title", "需求正文"))
                    else:
                        start_title = "开始" + (
                            "最终审核"
                            if schema is CardAuditStage
                            else "主控分工"
                            if schema is CardWorkPlan
                            else payload.get("job_title")
                            or LABELS.get(payload.get("category"), "文档任务")
                        )
                    persist(
                        engine,
                        run_id,
                        key,
                        cp,
                        role,
                        "started",
                        start_title,
                        str(payload.get("goal") or "核对资料依据、工况覆盖与子任务间的一致性。")[
                            :2000
                        ],
                    )
                    request = copy.deepcopy(payload)
                    if cp.get("repair_feedback"):
                        request["format_feedback"] = cp["repair_feedback"]
                        request["previous_invalid_output"] = cp.get("invalid_output")
                    if cp.get("output_limits"):
                        request["output_limits"] = cp["output_limits"]
                    if hasattr(engine.client, "set_requirements_progress"):
                        engine.client.set_requirements_progress(
                            cp["session_id"],
                            lambda activity: update_activity(
                                engine, run_id, key, cp["session_id"], activity
                            ),
                        )
                    try:
                        async with asyncio.timeout(engine.timeout):
                            result = await observe_output(
                                engine.client, run_id, f"{key}|{role}", cp["session_id"], role,
                                engine.client.requirements_prompt(
                                    cp["session_id"], role, request, schema, instruction
                                ),
                            )
                    finally:
                        if hasattr(engine.client, "set_requirements_progress"):
                            engine.client.set_requirements_progress(cp["session_id"], None)
            update_activity(
                engine,
                run_id,
                key,
                cp["session_id"],
                {"state": "validating", "summary": result.summary},
            )
            try:
                result = retain_unproven_findings(result)
                original_review = result.model_dump(mode="json") if schema is RequirementDocumentReview else None
                check_stage(result, payload, schema)
            except ValueError as error:
                exc = DomainError("AGENT_OUTPUT_INVALID", str(error), 503)
                exc.invalid_output = result.model_dump(mode="json")
                exc.repair_feedback = getattr(error, "repair_feedback", str(error))
                raise exc from None
            if original_review is not None and original_review != result.model_dump(mode="json"):
                cp["returned_output"] = original_review
            return complete(result, "已保存" + ("审核结果" if schema is CardAuditStage else "任务结果"))
        except (DomainError, TimeoutError, httpx.HTTPError) as error:
            if getattr(error, "request_not_sent", False):
                cp["state"] = "creating"
                if isinstance(error, OpenCodePreflightError) and error.retryable:
                    delay = next(preflight_delays, None)
                    if delay is not None:
                        cp["preflight_retries"] = cp.get("preflight_retries", 0) + 1
                        persist(
                            engine, run_id, key, cp, role, "progress",
                            f"{delay} 秒后自动重试", error.message,
                        )
                        await asyncio.sleep(delay)
                        continue
                persist(engine, run_id, key, cp, role, "failed", "模型请求尚未发送", error.message)
                raise
            if isinstance(error, DomainError) and error.code == "REQUIREMENTS_DISPATCH_PAUSED":
                raise DomainError("REQUIREMENTS_RESULT_UNKNOWN", error.message, 503) from None
            unknown = isinstance(error, (TimeoutError, httpx.HTTPError)) or getattr(
                error, "code", ""
            ) in {
                "RESULT_UNKNOWN",
                "REQUIREMENTS_RESULT_UNKNOWN",
            }
            if unknown:
                semaphore.uncertain = True
                cp["state"] = "unknown"
                persist(
                    engine,
                    run_id,
                    key,
                    cp,
                    role,
                    "warning",
                    "原任务结果待确认",
                    "已保存会话与其他成果，查询时不重复提交。",
                )
                raise DomainError(
                    "REQUIREMENTS_RESULT_UNKNOWN", "并行任务结果待确认：" + key, 503
                ) from None
            cp["state"] = "failed"
            raw = getattr(error, "invalid_output", None)
            truncated = getattr(error, "output_truncated", False)
            if truncated:
                cp["output_limits"] = {
                    "requirements": 1,
                    "scenarios": 1,
                    "equipment": 1,
                    "issues": 0,
                }
            digest = checksum(raw) if raw is not None else None
            if error.code == "AGENT_OUTPUT_INVALID":
                # Also retain the final rejected response, after repairs are exhausted.
                cp.update(
                    invalid_output=raw,
                    invalid_digest=digest,
                    invalid_session_id=cp["session_id"],
                    error_code=error.code,
                    last_response_truncated=truncated,
                    repair_feedback="一次修复所有错误，返回完整对象，保留已有事实、数值和ID。"
                    + getattr(error, "repair_feedback", error.message),
                )
            if (
                error.code == "AGENT_OUTPUT_INVALID"
                and cp.get("format_repair_count", 0) - cp.get("format_repair_cycle_start", 0)
                < AUTO_REPAIR_LIMIT
            ):
                cp.setdefault("prior_attempts", []).append(cp["session_id"])
                cp.update(
                    format_repair_count=cp.get("format_repair_count", 0) + 1,
                    state="creating",
                    session_id=None,
                )
                persist(engine, run_id, key, cp, role, "retry", "修复完整结构", error.message)
                continue
            if error.code == "AGENT_OUTPUT_INVALID" and schema is CardAnalysisStage:
                issue = CardIssue(
                    id="ISS-EXTRACTION-" + checksum(key)[:16],
                    severity="critical",
                    category="extraction_incomplete",
                    owner_role=role,
                    description=key + " 未形成有效结果，该片原文仍待复核。",
                    requirement_ids=[],
                    evidence_ids=[],
                    required_material="核对本任务原文与返回结果",
                    impact="仅可交付待补充草稿",
                    next_action="补充并复核本任务，保留其他成果",
                    status="unresolved",
                )
                result = CardAnalysisStage(
                    schema_version="1.0",
                    merge_mode="delta",
                    summary="任务未完成，已登记关键遗留。",
                    requirements=[],
                    scenarios=[],
                    equipment=[],
                    issues=[issue],
                )
                cp.update(state="blocked", result=result.model_dump(mode="json"))
                persist(
                    engine,
                    run_id,
                    key,
                    cp,
                    role,
                    "warning",
                    "任务仍待复核",
                    error.message,
                    increment=True,
                )
                return result
            if error.code == "AGENT_OUTPUT_INVALID":
                cp["state"] = "repair_pending"
                persist(engine, run_id, key, cp, role, "failed", "保留成果等待继续修复", error.message)
                raise exhausted(
                    error, cp.get("format_repair_count", 0) - cp.get("format_repair_cycle_start", 0)
                ) from None
            persist(engine, run_id, key, cp, role, "failed", "任务已停止", error.message)
            raise


def professional_payload(engine, base, context, category, rows, job, index):
    # All jobs see the same initial snapshot, never another job's partial work.
    p = engine.view_payload(base, context)
    p.update(
        category=category,
        round=1,
        analysis_transport="flat-analysis-v7",
        evidence_records=groups_from_rows(rows),
        goal=job,
        existing_requirements=[
            item.model_dump(mode="json") for item in getattr(base, CATEGORIES[category])
        ],
        issues=[
            item.model_dump(mode="json")
            for item in base.issues
            if item.owner_role == ROLES[category]
        ],
        evidence_batch={"index": index},
        runtime_variant="requirements_card",
    )
    p.pop("existing_issue_ids", None)
    p["existing_issue_ids"] = [item["id"] for item in p["issues"]]
    if context.get("feedback"):
        own_ids = {issue.id for issue in base.issues if issue.owner_role == ROLES[category]}
        p["confirmed_feedback"] = [
            entry
            for entry in context["feedback"].get("entries", [])
            if entry["issue_id"] in own_ids
        ]
    if context.get("compiled_catalog"):
        p["goal"] = (
            f"复核{LABELS[category]}已登记的{len(getattr(base, CATEGORIES[category]))}项需求。本任务只判断本批明确原文是否存在事实错误，其他分片的内容由各自任务复核；全量索引仅用于确认对象与编号存在。"
        )
        evidence = {row[metadata["columns"].index("evidence_id")] for metadata, row in rows}
        p["review_only"] = True
        p["analysis_transport"] = "registered-source-review-v1"
        p.pop("impact_scope", None)
        if context.get("feedback"):
            p["confirmed_feedback"] = True
        p["issues"] = [item for item in p["issues"] if item["status"] in {"open", "unresolved"}]
        p["existing_issue_ids"] = [item["id"] for item in p["issues"]]
        p["existing_requirements"] = [
            item for item in p["existing_requirements"] if set(item["evidence_ids"]) & evidence
        ]
        p["existing_requirement_ids"] = [item.id for item in getattr(base, CATEGORIES[category])]
        equipment_refs = {
            key
            for item in p["existing_requirements"]
            for field in ("measurement_ids", "actuator_ids")
            for key in item[field]
        }
        scenario_refs = {key for item in p["existing_requirements"] for key in item["scenario_ids"]}
        p["registered_objects"] = {
            "measurements": [item.id for item in base.measurement_points],
            "actuators": [item.id for item in base.actuators],
            "scenarios": [item.id for item in base.scenarios],
        }
        p["source_requirement_aliases"] = {
            item.id.split("-", 1)[1]: item.id
            for item in all_requirements(base)
            if re.fullmatch(r"R[1-4]-(?:CF|OP|PF|PT)-\d{2}", item.id)
        }
        p["known_equipment"] = [
            {k: v for k, v in item.items() if k in {"id", "name", "kind", "tag"}}
            for item in p["known_equipment"]
            if item["id"] in equipment_refs
        ]
        p["known_scenarios"] = [
            {k: v for k, v in item.items() if k in {"id", "name", "lifecycle"}}
            for item in p["known_scenarios"]
            if item["id"] in scenario_refs
        ]
        p["registered_catalog"] = {
            field: [item.id for item in getattr(base, field)] for field in CATEGORIES.values()
        }
    if category != "R5":
        p["known_equipment"] = [
            {k: v for k, v in item.items() if k in {"id", "name", "tag", "kind"}}
            for item in p["known_equipment"]
        ]
    if category != "R2":
        p["known_scenarios"] = [
            {k: v for k, v in item.items() if k in {"id", "name", "lifecycle"}}
            for item in p["known_scenarios"]
        ]
    return p


def partition_jobs(build, rows, schema, instruction, *, target=CONTEXT_TARGET):
    from packages.adapters.opencode import requirements_context_bytes

    pages, start = [], 0
    while start < len(rows):
        low, high = start, len(rows)
        while low < high:
            middle = (low + high + 1) // 2
            if (
                requirements_context_bytes(
                    json_request(build(rows[start:middle], len(pages) + 1), schema, instruction)
                )
                <= target
            ):
                low = middle
            else:
                high = middle - 1
        if low == start:
            # A complete audited object and its cited sources may exceed the
            # normal short-page target. Keep it whole within the hard request
            # budget, reserving 8 KB for repair; never split or truncate facts.
            single = build(rows[start : start + 1], len(pages) + 1)
            size = requirements_context_bytes(json_request(single, schema, instruction))
            if schema is CardAuditStage and size <= 56000:
                low = start + 1
            else:
                raise DomainError(
                    "REQUIREMENTS_CONTEXT_BUDGET", "单个完整条目超过独立任务预算，原文未截断。", 422
                )
        pages.append(build(rows[start:low], len(pages) + 1))
        start = low
    return pages


async def collect(coroutines):
    values = await asyncio.gather(*coroutines, return_exceptions=True)
    for value in values:
        if isinstance(value, BaseException):
            raise value
    return values


async def analyze(engine, run_id, context):
    from apps.orchestrator.requirements import COMMON, checksum, merge_items

    run = engine.run(run_id)
    task = CardTask.model_validate(context["task"])
    result = engine.initial_result(run, task, context)
    if context.get("catalog_version") == "source-tables-v1":
        from packages.adapters.requirements_catalog import compile_catalog

        current_records = {record["record_id"] for record in context["records"]}
        source_evidence = [
            item for item in result.evidence_records if item.record_id in current_records
        ]
        if compile_catalog(result, source_evidence):
            context["compiled_catalog"] = True
            compiled_row = engine.store.get(run_id, kind="run")
            compiled_row["data"]["context"]["compiled_catalog"] = True
            engine.save_run(compiled_row, engine.run(run_id))
            if run.request.rebuild_from_sources:
                from apps.orchestrator.requirements_feedback import close_confirmed_issues

                close_confirmed_issues(result, context)
    semaphore = ModelSlots()
    groups = engine.evidence_context(result, context)
    if context.get("compiled_catalog") and run.request.rebuild_from_sources:
        current_sources = {record["source_id"] for record in context["records"]}
        groups = [group for group in groups if group["source_id"] in current_sources]
    assignments = partition_evidence(groups, structured=bool(context.get("compiled_catalog")))
    status(
        engine,
        run_id,
        "plan",
        "整理资料并分配任务",
        "各专业获得独立任务与相关原文，完成后统一审核。",
    )
    catalog = []
    for metadata, row in evidence_rows({"evidence_records": groups}):
        excerpt = str(row[metadata["columns"].index("excerpt")])
        if re.match(r"^\s*#{1,4}\s", excerpt):
            catalog.append(excerpt.splitlines()[0][:180])
    frozen_plan = engine.store.get(run_id, kind="run")["data"]["checkpoints"].get("plan")
    plan_payload = (
        frozen_plan["input_payload"]
        if frozen_plan
        else {
            "project": task.module_name,
            "request": context["information"],
            "sections": catalog,
            "professional_scope": {
                category: {"name": LABELS[category], "records": len(rows)}
                for category, rows in assignments.items()
            },
        }
    )
    plan = await stage(
        engine,
        run_id,
        "plan",
        "requirements-control",
        CardWorkPlan,
        plan_payload,
        "为R1到R5各分配一个覆盖该专业全部资料的简洁独立任务，每项不超过100字，不重复资料；不得限定为单个工况或自造编号。各任务同时运行，不依赖其他任务的新增对象，资料引用由后台分配。只返回summary和jobs，每个job包含category和instruction。",
        semaphore,
    )
    instructions = {job.category: job.instruction for job in plan.jobs}
    status(
        engine, run_id, "analysis", "子智能体并行分析", "各子智能体独立读取分配的原文并整理需求。"
    )
    saved_plan = engine.store.get(run_id, kind="run")["data"].get("parallel_plan")
    professional_jobs = []
    for category in [] if saved_plan else ROLES:
        instruction = (
            COMMON
            + "\n"
            + instructions[category]
            + f"\n只处理{category}，最多2项关键需求、1项工况、2项设备、1项问题；每项需求最多1个参数和1条细节。新需求ID用{category}-B批次号-序号，工况ID用SC-{category}-前缀，设备ID用HW-{category}-前缀。"
        )
        instruction += "主控说明是关注方向，仍须覆盖本批全部本专业需求；本批没有指定案例时处理本批实际内容，其他批未出现不能当作全局缺失。参数和细节不适用时填空数组，未知参数为null；不得创造其他专业的新对象关联。仅R2定义工况，仅R5定义设备。所有问题归属当前责任角色。"
        if context.get("compiled_catalog"):
            instruction = "复核本批已从明确原文逐字段登记的需求。不得重写原文、猜测缺口或重新命名ID。requirements、scenarios、equipment固定为空数组，仅给summary和有本批证据支持的实质问题；无实质问题则issues=[]。registered_catalog是全量索引，不在当前批不代表缺失；数值和项目位号已按原文登记，类型编号与位号分开。任何缺失判断先核对本批原文和全量索引。"
        pages = partition_jobs(
            lambda rows, index, category=category: professional_payload(
                engine, result, context, category, rows, instructions[category], index
            ),
            assignments[category],
            CardAnalysisStage,
            instruction,
        )
        professional_jobs.append(
            [
                (category, f"analysis/{category}/batch-{index}", payload, instruction)
                for index, payload in enumerate(pages, 1)
            ]
        )
    jobs = saved_plan or [job for group in zip_longest(*professional_jobs) for job in group if job]
    row = engine.store.get(run_id, kind="run")
    row["data"]["parallel_plan"] = jobs
    progress = engine.run(run_id)
    progress.stage_totals = {
        ROLES[category]: sum(job[0] == category for job in jobs) for category in ROLES
    }
    progress.total_stages = 2 + len(jobs)
    engine.save_run(row, progress)
    checkpoints = engine.store.get(run_id, kind="run")["data"]["checkpoints"]
    dispatch_order = sorted(
        range(len(jobs)),
        key=lambda index: (
            checkpoints.get(jobs[index][1], {}).get("state") not in {"requested", "unknown"}
        ),
    )
    ordered_reports = await collect(
        stage(
            engine, run_id, key, ROLES[category], CardAnalysisStage, payload, instruction, semaphore
        )
        for category, key, payload, instruction in (jobs[index] for index in dispatch_order)
    )
    by_index = dict(zip(dispatch_order, ordered_reports))
    reports = [by_index[index] for index in range(len(jobs))]
    for (category, _, _, _), report in zip(jobs, reports):
        register_declared_gaps(report, category)
        existing = getattr(result, CATEGORIES[category])
        if report.merge_mode == "delta":
            engine.preserve_delta_fields(result, existing, report)
        setattr(result, CATEGORIES[category], merge_items(existing, report.requirements))
        result.scenarios = merge_items(result.scenarios, report.scenarios)
        engine.merge_equipment(result, report.equipment)
        engine.merge_issues(result, report.issues)
    for category in ROLES:
        if not getattr(result, CATEGORIES[category]):
            issue = CardIssue(
                id="ISS-NO-CONTENT-" + category,
                severity="critical",
                category="source_gap",
                owner_role=ROLES[category],
                description=LABELS[category] + "尚未形成有效条目",
                requirement_ids=[category + "-GAP"],
                evidence_ids=[],
                required_material="复核本专业原文及提取结果",
                impact="不能作为设计结论",
                next_action="补充并复核后完善",
                status="unresolved",
            )
            engine.merge_issues(result, [issue])
            setattr(
                result,
                CATEGORIES[category],
                [
                    CardRequirement(
                        id=category + "-GAP",
                        title=LABELS[category] + "待补充",
                        statement="本专业尚未形成可验证需求，保留为资料缺口，待补充与复核。",
                        controlled_object=task.module_name,
                        variable="待确认",
                        scenario_ids=[],
                        measurement_ids=[],
                        actuator_ids=[],
                        evidence_ids=[],
                        evidence_status="source_gap",
                        issue_ids=[issue.id],
                        values=[
                            EngineeringValue(
                                name=LABELS[category],
                                value=None,
                                unit=None,
                                evidence_status="source_gap",
                                evidence_ids=[],
                            )
                        ]
                        if category in {"R3", "R4"}
                        else [],
                    )
                ],
            )
    engine.register_declared_reference_gaps(result, include_audit=True)
    if context.get("compiled_catalog"):
        from apps.orchestrator.requirements_feedback import reconcile_catalog_findings

        reconcile_catalog_findings(result, context)
    engine.add_coverage_issues(result)
    errors = validate_card(result)
    if errors:
        raise DomainError("REQUIREMENTS_INVALID", "；".join(errors[:6]), 503)
    row = engine.store.get(run_id, kind="run")
    progress = engine.run(run_id)
    progress.draft_counts = result_counts(result)
    engine.save_run(row, progress)
    audit = await audit_once(engine, run_id, result, context, semaphore)
    for piece in engine.run(run_id).audit_pieces:
        engine.merge_issues(result, piece.issues)
    engine.merge_issues(result, audit.issues)
    engine.register_declared_reference_gaps(result, include_audit=True)
    engine.enforce_verdict(result, audit)
    result.audit = audit
    result.round_records = [
        CardRound(
            round=1,
            goal="子智能体协同分析与结果审核",
            completed_roles=["requirements-control", *ROLES.values()]
            + ([] if run.request.review_mode == "basic" else ["requirements-auditor"]),
            audit=audit,
            audit_pieces=engine.run(run_id).audit_pieces,
        )
    ]
    errors = validate_card(result)
    if errors:
        raise DomainError("REQUIREMENTS_INVALID", "；".join(errors[:6]), 503)
    result.version.delivery_state = "draft" if audit.verdict == "fail" else "candidate_baseline"
    result.change_log = [
        CardChange(
            kind="modified" if context.get("base_result") else "added",
            entity_id=item.id,
            reason="依据本次资料和要求分析，并完成一次统一审核",
        )
        for item in all_requirements(result)
    ]
    row = engine.store.get(run_id, kind="run")
    row["data"]["parallel_snapshot"] = {
        "result": result.model_dump(mode="json"),
        "sha256": checksum(result.model_dump(mode="json")),
    }
    engine.save_run(row, engine.run(run_id))
    return result


def basic_audit(engine, run_id, result):
    """Fast structural review; noncritical opinions remain visible advisories."""
    from packages.adapters.requirements_validate import coverage_checks

    status(engine, run_id, "audit", "基础审核", "核对结构、引用、数值来源及覆盖。")
    errors, coverage = validate_card(result), coverage_checks(result)
    critical = [
        item
        for item in result.issues
        if item.status in {"open", "unresolved"} and item.severity == "critical"
    ]
    protection = [
        item.id
        for item in result.protection_requirements
        if not item.not_applicable_reason
        and (
            item.evidence_status in {"source_gap", "conflict"}
            or any(value.value is None for value in item.values)
        )
    ]
    findings = [item for item in result.issues if item.status in {"open", "unresolved"}]
    incomplete = engine.run(run_id).incomplete_stages
    audit = CardAuditStage(
        schema_version="1.0",
        verdict="pass",
        summary=f"基础审核完成；保留 {len(findings)} 项专业建议，不阻断生成。"
        if findings and not (errors or coverage or critical or protection)
        else "基础审核完成。",
        checks=[
            RequirementDetail(
                name="结构与引用",
                text="；".join(errors[:4]) if errors else "结构、对象编号和引用校验通过。",
            ),
            RequirementDetail(
                name="内容与工况覆盖",
                text="；".join(message for _, message in coverage[:4])
                if coverage
                else "五项内容、工况和控制链覆盖校验通过。",
            ),
            RequirementDetail(
                name="数值与来源", text="数值类型、单位和所引用原文已按契约核验；不补造未知值。"
            ),
            RequirementDetail(
                name="关键保护依据",
                text="仍待确认：" + "、".join(protection)
                if protection
                else "关键保护参数未发现未知值或来源缺口。",
            ),
            RequirementDetail(
                name="阻断项与建议",
                text=f"关键未闭环 {len(critical)} 项，其他建议 {len(findings) - len(critical)} 项。",
            ),
        ],
        issues=[],
    )
    if incomplete:
        audit.verdict = "fail"
        audit.summary = f"仍有 {len(incomplete)} 个未完成步骤，基础审核未通过。"
    engine.enforce_verdict(result, audit)
    row = engine.store.get(run_id, kind="run")
    progress = engine.run(run_id)
    if "audit/basic" not in row["data"]["checkpoints"]:
        progress.completed_stages += 1
    row["data"]["checkpoints"]["audit/basic"] = {
        "state": "completed",
        "schema": "CardAuditStage",
        "result": audit.model_dump(mode="json"),
    }
    progress.total_stages = progress.completed_stages + (
        0 if progress.request.operation == "audit" else 1
    )
    progress.audit_pieces = [audit]
    engine.save_run(row, progress)
    return audit


async def audit_once(engine, run_id, result, context, semaphore=None):
    if context.get("review_mode") == "basic":
        return basic_audit(engine, run_id, result)
    semaphore = semaphore or ModelSlots()
    status(
        engine,
        run_id,
        "audit",
        "统一审核，分片并行执行",
        "核对资料依据、需求完整性及子任务间的关联。",
    )
    payload = {"result": engine.audit_payload(result, context)}
    if context.get("compiled_catalog"):
        if context.get("records"):
            payload = current_design_payload(
                payload, {item["record_id"] for item in context["records"]}
            )
        payload["grounded_audit"] = "source-object-review-v2"
        current = {item["record_id"] for item in context.get("records", [])}
        payload["project_scope"] = [
            item.excerpt
            for item in result.evidence_records
            if item.record_id in current
            and item.source_type == "approved_design"
            and (
                re.search(r"(?:^|\n)(?:项目名称|项目基线|文件性质|文件编号)：", item.excerpt)
                or re.match(r"\|\s*SIM-REV-[A-Za-z0-9-]+\s*\|", item.excerpt)
            )
        ]
        payload["structural_validation"] = validate_card(result)
        payload["review_basis"] = (
            "明确原文表格已逐字段登记，所有原文和业务对象均会分片进入本次审核。全量对象索引用于跨片核对，不在当前片不代表全局缺失。"
        )
        payload["source_requirement_aliases"] = {
            item.id.split("-", 1)[1]: item.id
            for item in all_requirements(result)
            if re.fullmatch(r"R[1-5]-(?:CF|OP|PF|PT|MS|AC|EQ)-\d{2}", item.id)
        }
        if context.get("feedback"):
            payload["design_input_scope"] = (
                "design_source是用户本次确认的项目输入；stored_evidence保留旧版依据用于追溯。旧版缺口须结合本次已确认内容判断，仍须检查当前输入本身的一致性和完整性。"
            )
    units = audit_units(payload)
    instruction = "最终独立审核，各片同时运行。review_catalog为全局索引，不在当前片不代表全局缺失。检查五专业、跨专业关联、故障恢复、数值和依据。每类一个简短check，共五项。issues最多两项新增待处理问题，只引用本片定义的需求与原文，不修改或关闭专业遗留；缺批准依据不能通过。"
    if payload.get("grounded_audit"):
        instruction = (
            "独立校核本片测控需求与项目设计输入，只判断audit_scope.collections内完整对象是否忠实于所引原文。"
            "返回五项简短check：原文内容一致性、编号及对象引用、数值及单位、动作退出恢复条件、来源及问题关闭依据；每项只判断本片。"
            "review_catalog是全局编号索引；其他条目和原文由其他分片审核，不在本片不是缺失。"
            "来源正文分片只检查本片明确内容有无实际矛盾，不要求其重复整张需求。"
            "已明确提供并经用户确认的项目内容属于设计输入，不因需要再次确认或另取计算/实测材料就新建问题；已有批准门禁仍须检查。"
            "真实冲突需指出本片具体字段和相矛盾的原文，真实缺口需指出必需字段实际缺失或原文明示尚未确定的内容。"
            "新增问题必须定位具体字段和矛盾/遗漏，description包含【原文：8到500字的逐字引文】，evidence_ids指向该引文。"
            "说明实际问题，不能只输出一段引文。issues最多两项，只报告待处理问题，不修改或关闭专业遗留。"
            "保留真实缺口；不报告无原文依据的猜测，不把历史资料的旧缺口当成本次已确认输入的缺口。"
        )
    # Use full object/evidence slices from the outset, not only on overflow.
    positions = {id(unit): index for index, unit in enumerate(units)}
    row = engine.store.get(run_id, kind="run")
    frozen = row["data"].get("parallel_audit_plan")
    if frozen:
        pages, instruction = frozen["pages"], frozen["instruction"]
    else:
        pages = partition_jobs(
            lambda rows, index: audit_page(
                payload, units, positions[id(rows[0])], positions[id(rows[-1])] + 1, index
            ),
            units,
            CardAuditStage,
            instruction,
            target=40000 if payload.get("grounded_audit") else CONTEXT_TARGET,
        )
        row["data"]["parallel_audit_plan"] = {"pages": pages, "instruction": instruction}
        engine.save_run(row, engine.run(run_id))
    row = engine.store.get(run_id, kind="run")
    progress = engine.run(run_id)
    saved = row["data"]["checkpoints"]
    completed_audits = sum(
        saved.get(f"audit/batch-{index}", {}).get("state") == "completed"
        for index in range(1, len(pages) + 1)
    )
    progress.total_stages = (
        progress.completed_stages
        - completed_audits
        + len(pages)
        + (0 if progress.request.operation == "audit" else 1)
    )
    engine.save_run(row, progress)
    audits = await collect(
        stage(
            engine,
            run_id,
            f"audit/batch-{index}",
            "requirements-auditor",
            CardAuditStage,
            page,
            instruction,
            semaphore,
        )
        for index, page in enumerate(pages, 1)
    )
    row = engine.store.get(run_id, kind="run")
    progress = engine.run(run_id)
    progress.audit_pieces = audits
    engine.save_run(row, progress)
    return summarize_audits(audits)


def summarize_audits(audits):
    """Bound the overview; preserve every original check/finding in pieces."""
    rank = {"pass": 0, "pass_with_open_items": 1, "fail": 2}
    checks = [(index, check) for index, piece in enumerate(audits, 1) for check in piece.checks]
    themes = (
        ("五专业内容覆盖", ("内容", "完整", "覆盖", "五专业", "五项", "五专项")),
        ("工况及全生命周期", ("工况", "模式", "生命周期", "life")),
        ("故障与恢复", ("故障", "恢复", "反向", "降级", "逆向")),
        ("跨专业一致性", ("跨专业", "跨专属", "跨区", "一致", "追踪")),
        ("数值、单位与批准依据", ("数值", "单位", "证据", "依据", "批准", "参数")),
    )
    overview = []
    for label, words in themes:
        matching = [
            (index, check)
            for index, check in checks
            if any(word in check.name.casefold() for word in words)
        ]
        text = f"相关原始检查 {len(matching)} 条，完整意见见本轮审核分片记录。"
        if matching and len(matching[0][1].text) < 1600:
            index, first = matching[0]
            text += f"分片 {index} · {first.name}：{first.text}"
        overview.append(RequirementDetail(name=label, text=text))
    return CardAuditStage(
        schema_version="1.0",
        summary=f"统一审核完成，已核对 {len(checks)} 项；新增问题均已汇入遗留清单，完整意见已保留。",
        verdict=max((piece.verdict for piece in audits), key=rank.get),
        checks=overview,
        issues=[],
    )
