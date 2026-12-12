"""Use the existing session executor for document-driven software projects."""

import asyncio

from packages.adapters.software_compile import TOPICS, digest
from packages.adapters.software_project import (
    ARCHITECT,
    AUDIT,
    AUTHOR,
    REPAIR,
    REVISION,
    apply_revision,
    architecture_payload,
    audit_payload,
    module_path,
    module_payload,
    project_st_issues,
    render_unit,
    repair_payload,
    validate_architecture,
    validate_audit,
    validate_repair,
    validate_unit,
)
from packages.contracts.software import SoftwareFinding, SoftwareResult, SoftwareReview
from packages.contracts.software_project import (
    SoftwareProjectArchitecture,
    SoftwareProjectAudit,
    SoftwareProjectRevision,
    SoftwareProjectUnit,
)
from packages.domain.core import DomainError

TRANSIENT = {
    "AGENT_REPAIR_EXHAUSTED",
    "RESULT_UNKNOWN",
    "OPENCODE_TIMEOUT",
    "AGENT_PREFLIGHT_UNAVAILABLE",
    "AGENTS_NOT_READY",
}


async def build_project(engine, run_id, design, request, project):
    """Freeze scope before authoring and publish evidence for each failed unit."""
    planning = architecture_payload(design, project, request.dialect, request.information)
    engine.update(
        run_id, stage="prepare", event=("规划源码项目", "按实际设计职责和用例分配功能块。")
    )
    architecture = await engine.call(
        run_id,
        "project-architecture",
        "software-sequence",
        "规划源码项目",
        planning,
        SoftwareProjectArchitecture,
        lambda value: validate_architecture(value, planning),
        instruction=ARCHITECT,
    )
    units = sorted(architecture.units, key=module_path)
    engine.update(
        run_id,
        stage="parallel",
        event=("并发生成控制功能块", f"已冻结 {len(units)} 个模块，每个模块有明确的工作项和原文。"),
    )
    semaphore = asyncio.Semaphore(5)

    async def dispatch(*args, **kwargs):
        async with semaphore:
            try:
                return await engine.call(run_id, *args, **kwargs)
            except DomainError as error:
                return error

    async def batch(calls):
        results = await asyncio.gather(*calls, return_exceptions=True)
        for result in results:
            if isinstance(result, TimeoutError) or (
                isinstance(result, DomainError) and result.code in TRANSIENT
            ):
                raise result
            if isinstance(result, BaseException) and not isinstance(result, DomainError):
                raise result
        return results

    async def author(unit):
        try:
            payload = module_payload(
                design, unit, architecture, request.dialect, request.information
            )
        except DomainError as error:
            return error
        value = await dispatch(
            f"project-code-{unit.name}",
            "software-control",
            unit.title,
            payload,
            SoftwareProjectUnit,
            lambda output: validate_unit(unit, output, payload),
            instruction=AUTHOR,
        )
        return (
            value if isinstance(value, DomainError) else (payload, value, render_unit(unit, value))
        )

    generated = await batch(author(unit) for unit in units)
    completed = [
        (u, *value) for u, value in zip(units, generated) if not isinstance(value, DomainError)
    ]
    if not completed:
        raise DomainError(
            "SOFTWARE_NO_VALID_SOURCE", "各模块均未通过源码校验，详情见执行记录。", 503
        )
    engine.update(
        run_id,
        stage="integration",
        event=("并发独立审查", f"按实际源码检查 {len(completed)} 个功能块的行为与边界。"),
    )

    async def audit(unit, payload, value, source):
        request_payload = audit_payload(unit, payload, value, source)
        return await dispatch(
            f"project-audit-{unit.name}",
            "software-review",
            f"审查 · {unit.title}",
            request_payload,
            SoftwareProjectAudit,
            lambda output: validate_audit(unit, output, request_payload),
            instruction=AUDIT,
        )

    reviews = await batch(audit(*item) for item in completed)
    audits = dict(zip((item[0].name for item in completed), reviews))
    repair_notes = []
    if request.auto_repair:
        candidates = [item for item in completed if actionable(audits[item[0].name])]
        if candidates:
            engine.update(
                run_id,
                stage="audit",
                event=(
                    "定向修订",
                    f"选择 {len(candidates)} 个有定位证据的模块，采用单轮修订与复审。",
                ),
            )

        async def revise(unit, payload, original, source):
            previous = audits[unit.name]
            patch = repair_payload(payload, original, previous)
            if patch is None:
                return (unit.name, "原文、源码与审查意见超出修订预算", None, None)
            revised = await dispatch(
                f"project-fix-{unit.name}",
                "software-repair",
                f"定向修订 · {unit.title}",
                patch,
                SoftwareProjectRevision,
                lambda output: validate_repair(unit, output, patch, original),
                # A single engineering revision may still need bounded output
                # validation repairs before its independent recheck.
                instruction=REPAIR,
            )
            if isinstance(revised, DomainError):
                return (
                    revised
                    if revised.code in TRANSIENT - {"AGENT_REPAIR_EXHAUSTED"}
                    else (unit.name, revised.message, None, None)
                )
            revised = apply_revision(original, revised)
            updated_source = render_unit(unit, revised)
            request_payload = audit_payload(unit, payload, revised, updated_source)
            recheck = await dispatch(
                f"project-recheck-{unit.name}",
                "software-review",
                f"修订复审 · {unit.title}",
                request_payload,
                SoftwareProjectAudit,
                lambda output: validate_audit(unit, output, request_payload),
                instruction=AUDIT,
            )
            if isinstance(recheck, DomainError):
                return (
                    recheck
                    if recheck.code in TRANSIENT - {"AGENT_REPAIR_EXHAUSTED"}
                    else (unit.name, recheck.message, None, None)
                )
            if recheck.verdict != "pass":
                return (unit.name, "修订版仍有审查意见，保留原候选源码。", None, recheck)
            return (
                unit.name,
                "复审通过，采用修订版。",
                (payload, revised, updated_source),
                recheck,
            )

        revisions = await batch(revise(*item) for item in candidates)
        adopted = {}
        for name, detail, version, recheck in revisions:
            repair_notes.append(
                dict(
                    module=name,
                    adopted=bool(version),
                    detail=detail,
                    initial_audit=audits[name].model_dump(),
                    recheck=recheck.model_dump() if recheck else None,
                )
            )
            if version:
                adopted[name] = version
                audits[name] = recheck
        generated = [adopted.get(unit.name, value) for unit, value in zip(units, generated)]
    files, trace, interfaces = {}, [], []
    findings = [
        SoftwareFinding(
            id="PLATFORM-BINDING",
            severity="major",
            topic="platform",
            description="核对跨模块数据接线、任务周期、逻辑端口与目标平台接口映射。",
            suggestion="依据本系统正式接口数据完成集成、目标平台编译及验收。",
        )
    ]
    review_history = []
    for unit, value in zip(units, generated):
        path = module_path(unit)
        if isinstance(value, DomainError):
            findings.append(
                SoftwareFinding(
                    id="GEN:" + unit.name,
                    severity="major",
                    topic="generation",
                    description=value.message[:1000],
                    refs=unit.work_ids,
                )
            )
            trace.extend(
                dict(design_id=key, paths=[], status="blocked", explanation=value.message[:360])
                for key in unit.work_ids
            )
            continue
        _, module, source = value
        files[path] = source
        review = audits[unit.name]
        audited = not isinstance(review, DomainError)
        outcome = review.verdict if audited else "unavailable"
        interfaces.append(
            dict(
                path=path,
                unit=unit.model_dump(),
                ports=[p.model_dump() for p in module.ports],
                handoff=module.handoff,
                review=outcome,
                source_sha256=digest(source),
            )
        )
        if audited:
            review_history.append(
                dict(path=path, source_sha256=digest(source), **review.model_dump())
            )
            for i, issue in enumerate(review.findings, 1):
                findings.append(
                    SoftwareFinding(
                        id=f"{unit.name}:{i}",
                        severity=issue.severity,
                        topic="module_review",
                        path=path if issue.line else "",
                        line_start=issue.line,
                        line_end=issue.line,
                        refs=issue.work_ids,
                        description=issue.issue,
                        suggestion=issue.correction,
                    )
                )
        else:
            findings.append(
                SoftwareFinding(
                    id="AUDIT:" + unit.name,
                    severity="major",
                    topic="module_review",
                    description=review.message[:1000],
                    refs=unit.work_ids,
                )
            )
        for response in module.responses:
            status = response.status
            location = next(
                (
                    n
                    for n, line in enumerate(source.splitlines(), 1)
                    if response.anchor and line.strip() == response.anchor
                ),
                0,
            )
            if status == "implemented" and audit_disputes(review, response.work_id):
                status = "review_open"
            trace.append(
                dict(
                    design_id=response.work_id,
                    paths=[path] if location else [],
                    line=location,
                    status=status,
                    review=outcome,
                    explanation=response.explanation,
                    stimulus=response.stimulus,
                    expected=response.expected,
                )
            )
    for item in design["project_word"]["index_only"]:
        trace.append(
            dict(
                design_id=item["id"],
                paths=[],
                status="index_only",
                explanation="详细设计仅列出索引，缺少可落实与验证的行为原文。",
            )
        )

    files.update(offline_tasks(interfaces))
    checks = []
    for path, source in files.items():
        issues = project_st_issues(source)
        checks.append(
            dict(
                name="ST结构",
                path=path,
                status="failed" if issues else "passed",
                detail="；".join(issues) if issues else "基础词法与控制块结构",
            )
        )
    checks.append(
        dict(
            name="跨模块接线",
            path="",
            status="pending",
            detail="任务入口提供独立测试接口。生产模块互连、时序、地址和设备发布待工程确认。",
        )
    )
    failed = len(completed) != len(units) or any(
        interface["review"] != "pass" for interface in interfaces
    )
    review = SoftwareReview(
        schema_version="1.0",
        source_sha256=digest(files),
        reviewed_paths=[
            interface["path"] for interface in interfaces if interface["review"] != "unavailable"
        ],
        summary=f"已生成 {len(completed)}/{len(units)} 个功能块，收到 {len(review_history)} 份独立源码审查。",
        findings=[item for item in findings if item.topic == "module_review"][:90],
        verdict="fail" if failed else "pass",
        topics=dict.fromkeys(TOPICS, "open" if failed else "reviewed"),
    )
    baseline = dict(
        source_name=design["source_name"],
        source_sha256=design["source_sha256"],
        extraction="ordered_word",
        generation_method="document_project",
        dialect=request.dialect,
        architecture=architecture.model_dump(),
        interface_catalog=interfaces,
        design=design["project_word"],
        review_history=review_history,
        repair_history=repair_notes,
        harness_revision=REVISION,
    )
    return SoftwareResult(
        schema_version="1.0",
        project=project,
        contract=baseline,
        files=files,
        source_sha256=digest(files),
        review=review,
        checks=checks,
        findings=findings,
        trace=trace,
        delivery_state="draft",
    )


def audit_disputes(review, work_id):
    return (
        isinstance(review, DomainError)
        or any(
            issue.severity in {"critical", "major"}
            and (not issue.work_ids or work_id in issue.work_ids)
            for issue in review.findings
        )
        or (review.verdict == "fail" and not review.findings)
    )


def actionable(review):
    return not isinstance(review, DomainError) and any(
        finding.line and finding.severity in {"critical", "major"} for finding in review.findings
    )


def offline_tasks(interfaces):
    layers = {}
    for entry in interfaces:
        layer = entry["unit"]["layer"].upper()
        layers.setdefault(layer, []).append(entry)
    tasks = {}
    for layer, entries in layers.items():
        declarations, statements = [], []
        for index, entry in enumerate(entries, 1):
            instance = f"Unit{index:03}"
            declarations.append(f"    {instance} : {entry['unit']['name']};")
            parameters = []
            for port_index, port in enumerate(entry["ports"], 1):
                local = f"{instance}_P{port_index:03}"
                declarations.append(f"    {local} : {port['type']}; (* {port['name']} *)")
                if port["direction"] == "input":
                    parameters.append(f"{port['name']} := {local}")
                else:
                    statements.append(f"{local} := {instance}.{port['name']};")
            call = (
                f"{instance}("
                + ("\n    " + ",\n    ".join(parameters) + "\n" if parameters else "")
                + ");"
            )
            statements.insert(
                len(statements) - sum(p["direction"] == "output" for p in entry["ports"]), call
            )
        tasks[f"src/70_Tasks/PRG_{layer}_Offline.st"] = "\n".join(
            [
                f"PROGRAM PRG_{layer}_Offline",
                "(* Offline module exercise. Input snapshots and output captures are separate per instance. *)",
                "VAR",
                *declarations,
                "END_VAR",
                *statements,
                "END_PROGRAM",
                "",
            ]
        )
    return tasks
