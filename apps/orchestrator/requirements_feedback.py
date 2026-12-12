"""Account-scoped advice, user decisions and a new reviewed card version."""

import re
from types import SimpleNamespace

from packages.adapters.requirements_catalog import source_tables
from packages.adapters.requirements_validate import CATEGORIES, ROLES, all_requirements
from packages.contracts.common import now
from packages.contracts.requirements import (
    CardAdvice,
    CardAdviceOption,
    CardBaseline,
    CardFeedback,
    CardGenerate,
    CardIssueAdvice,
    CardSourcePatch,
    RequirementDetail,
)
from packages.domain.core import DomainError

SYSTEM_CATEGORIES = {"coverage", "extraction_incomplete", "reference_gap"}


def design_evidence(engine, version, owner, conn=None):
    try:
        row = engine.store.get(version.result.version.run_id, owner, "run", conn)
    except DomainError as error:
        if error.code != "NOT_FOUND":
            raise
        return version.result.evidence_records
    context = row["data"].get("context", {})
    if row["data"]["public"]["request"].get("rebuild_from_sources") and context.get(
        "feedback", {}
    ).get("confirm_design_inputs"):
        current = {record["record_id"] for record in context.get("records", [])}
        return [item for item in version.result.evidence_records if item.record_id in current]
    return version.result.evidence_records


def feedback_key(version_id):
    return "feedback-" + version_id


def get_advice(engine, task_id, version_id, owner, conn=None):
    version = engine.version(task_id, version_id, owner, conn)
    result = version.result
    active_evidence = design_evidence(engine, version, owner, conn)
    requirements = {item.id: item for item in all_requirements(result)}
    try:
        tables = {
            row["evidence"].evidence_id: row["fields"]
            for row in source_tables(active_evidence).values()
        }
    except ValueError:
        tables = {}
    items = []
    for issue in result.issues:
        if issue.status not in {"open", "unresolved"}:
            continue
        system = issue.category in SYSTEM_CATEGORIES or issue.id.startswith(
            ("ISS-NO-CONTENT-", "ISS-EXTRACTION-", "ISS-COVERAGE-")
        )
        options = []
        if system:
            options.append(
                CardAdviceOption(
                    id="rebuild",
                    label="按已有资料重新整理",
                    content="依据本项目资料重新登记工况、测点和执行机构，统一对象编号与需求关联；重新检查本项覆盖和引用，并保留旧版记录。",
                    evidence_ids=[],
                )
            )
        terms = issue.description + " " + issue.required_material
        for key in issue.requirement_ids:
            req = requirements.get(key)
            if req:
                terms += " " + req.title + " " + req.variable
        tokens = set(
            re.findall(
                r"(?:MS|AC|CF|PF|PT|OP)-\d{2}|MFCV|MFIV|SFCV|SFIV|水位|流量|量程|精度|阀位|死区|再循环|保护|隔离|切换|复归|恢复|压力|温度|工况|执行机构",
                terms,
            )
        )

        def rank(ev):
            return sum(4 if "-" in token else 1 for token in tokens if token in ev.excerpt) + (
                2 if ev.evidence_id in issue.evidence_ids else 0
            )

        candidates = sorted(active_evidence, key=rank, reverse=True)
        for ev in candidates:
            if len(options) >= 3:
                break
            if (
                rank(ev) <= 0
                or not ev.excerpt.startswith("|")
                or re.match(
                    r"^\|\s*(?:---|设备编号|功能编号|工况编号|指标编号|保护编号|测点编号|执行机构编号)",
                    ev.excerpt,
                )
            ):
                continue
            options.append(
                CardAdviceOption(
                    id=ev.evidence_id,
                    label="采用资料中的明确内容",
                    content="\n".join(
                        field + "：" + value for field, value in tables[ev.evidence_id].items()
                    )
                    if ev.evidence_id in tables
                    else ev.excerpt,
                    evidence_ids=[ev.evidence_id],
                    source_file=ev.source_file,
                    locator=ev.locator,
                    excerpt=ev.excerpt,
                )
            )
        if not options:
            options = [
                CardAdviceOption(
                    id="write",
                    label="填写项目确定内容",
                    content="项目适用对象：\n确定的要求或参数（含单位）：\n适用工况与条件：\n动作、退出和恢复条件：\n依据文件或确认记录：",
                    evidence_ids=[],
                )
            ]
        items.append(
            CardIssueAdvice(
                issue_id=issue.id,
                title=issue.description,
                kind="system"
                if system
                else "source"
                if any(option.evidence_ids for option in options)
                else "input",
                options=options,
            )
        )
    drafts = engine.store.list(owner, task_id, "feedback", conn)
    stored = next((row for row in drafts if row["id"] == feedback_key(version_id)), None)
    draft = (
        CardFeedback.model_validate(stored["data"]["public"])
        if stored
        else CardFeedback(schema_version="1.0", version_id=version_id)
    )
    return CardAdvice(schema_version="1.0", version_id=version_id, items=items, draft=draft)


def validate_feedback(engine, task_id, version_id, owner, body, conn):
    version = engine.version(task_id, version_id, owner, conn)
    if body.version_id != version_id:
        raise DomainError("BASE_VERSION_CONFLICT", "补充内容与需求版本不一致", 409)
    issues = {item.id for item in version.result.issues if item.status in {"open", "unresolved"}}
    evidence = {item.evidence_id for item in version.result.evidence_records}
    if any(
        entry.issue_id not in issues or set(entry.evidence_ids) - evidence for entry in body.entries
    ):
        raise DomainError("VALIDATION_ERROR", "问题或依据不属于本版需求", 422)
    for source_id in body.approved_source_ids:
        source = engine.store.get(source_id, owner, "source", conn)
        if (
            source["task_id"] != task_id
            or source["data"]["info"]["role"] != "design_source"
            or source["data"]["info"]["detached"]
        ):
            raise DomainError("NOT_FOUND", status=404)
    return version


def save_feedback(engine, task_id, version_id, owner, body, conn):
    validate_feedback(engine, task_id, version_id, owner, body, conn)
    engine.store.put(
        feedback_key(version_id),
        owner,
        task_id,
        "feedback",
        {"public": body.model_dump(mode="json"), "updated_at": now()},
        conn=conn,
    )
    return body


def refine(engine, task_id, version_id, owner, body, conn):
    version = validate_feedback(engine, task_id, version_id, owner, body, conn)
    task = engine.task(task_id, owner, conn)
    if task.current_version_id != version_id:
        raise DomainError("BASE_VERSION_CONFLICT", "需求已有新版，请在新版确认补充内容", 409)
    if not any(entry.text.strip() for entry in body.entries) and not body.approved_source_ids:
        raise DomainError("VALIDATION_ERROR", "请采纳建议、填写内容或选择项目资料", 422)
    if (
        not body.approved_source_ids
        and body.entries
        and all(
            all(
                line.rstrip().endswith(("：", ":"))
                for line in entry.text.splitlines()
                if line.strip()
            )
            for entry in body.entries
            if entry.text.strip()
        )
    ):
        raise DomainError("VALIDATION_ERROR", "请填写项目确定内容，不能只提交空白模板", 422)
    if body.approved_source_ids and not body.confirm_design_inputs:
        raise DomainError("VALIDATION_ERROR", "确认资料前请明确其适用于本项目", 422)
    records = []
    candidates = design_evidence(engine, version, owner, conn)
    if body.approved_source_ids:
        candidates = [
            SimpleNamespace(
                source_file=record["source_file"], excerpt=record["text"],
                source_type="approved_design",
                evidence_id="EV-" + record["record_id"][4:],
            )
            for source_id in body.approved_source_ids
            for record in engine.store.get(source_id, owner, "source", conn)["data"]["records"]
        ]
    try:
        tables = source_tables(candidates)
    except ValueError as error:
        raise DomainError("SOURCE_CONFLICT", str(error) + "，请只选择适用资料或统一该条目", 422) from error
    overrides = {}
    for entry in body.entries:
        fields = {}
        for line in entry.text.splitlines():
            label, separator, value = line.partition("：")
            if separator:
                fields[label.strip()] = value.strip()
        identifier = next(
            (
                value
                for label, value in fields.items()
                if label
                in {
                    "功能编号",
                    "工况编号",
                    "指标编号",
                    "保护编号",
                    "测点编号",
                    "执行机构编号",
                    "设备编号",
                }
            ),
            None,
        )
        if identifier in tables and set(fields) == set(tables[identifier]["fields"]):
            ordered = {label: fields[label] for label in tables[identifier]["fields"]}
            if identifier in overrides and overrides[identifier] != ordered:
                raise DomainError(
                    "SOURCE_CONFLICT", "同一条目采纳了不同内容，请统一：" + identifier, 422
                )
            overrides[identifier] = ordered
    # Copy selected source bytes only after explicit confirmation. Original
    # referenced uploads remain immutable; the new record states who confirmed
    # what, for which project/version. It does not rewrite previous approval.
    from apps.orchestrator.requirements import checksum

    for source_id in body.approved_source_ids:
        source = engine.store.get(source_id, owner, "source", conn)
        records.extend(
            record["text"]
            for record in source["data"]["records"]
            if not any(
                re.match(r"^\|\s*" + re.escape(key) + r"\s*\|", record["text"]) for key in overrides
            )
        )
    evidence = {item.evidence_id: item for item in version.result.evidence_records}
    notes = [
        "# 用户确认的项目补充内容",
        "项目：" + task.module_name,
        "基于需求版本：" + version_id,
        "确认人账号：" + owner,
    ]
    if records:
        notes += ["\n## 本项目确认采用的资料", *records]
    for identifier, fields in overrides.items():
        notes += [
            "## 用户确认条目 " + identifier,
            "| " + " | ".join(fields) + " |",
            "| " + " | ".join("---" for _ in fields) + " |",
            "| " + " | ".join(fields.values()) + " |",
        ]
    notes += ["\n## 问题处理意见"]
    for entry in body.entries:
        if not entry.text.strip():
            continue
        notes += ["### " + entry.issue_id, entry.text]
        # Citation text is preserved for explanation; the original source's
        # approval is never changed by selecting an option alone.
        notes += [
            "依据：" + evidence[key].source_file + " · " + evidence[key].locator
            for key in entry.evidence_ids
        ]
    content = "\n\n".join(notes).encode()
    patch = CardSourcePatch(
        schema_version="1.0",
        revision="用户确认-" + checksum(body.model_dump())[:12],
        approval="approved_design" if body.confirm_design_inputs else "unknown",
    )
    prepared = engine.prepare_source("项目设计输入确认.md", ".md", content, "design_source", patch)
    upload = engine.register_sources(task_id, owner, "design_source", patch, [prepared], [], conn)
    request = CardGenerate(
        schema_version="1.0",
        review_mode="strict" if version.result.document else body.review_mode,
        workflow_version="document-v3" if version.result.document else "parallel-v2",
        baseline=CardBaseline(kind="generated_card", task_id=task_id, version_id=version_id),
        expected_version_id=version_id,
        source_ids=[item.source_id for item in upload.items],
        current_information="根据用户逐项确认的补充内容重新整理完整测控需求，核对全部原文、对象关联、数值和条件，再执行独立审核。",
        issue_ids=[entry.issue_id for entry in body.entries if entry.text.strip()],
        rebuild_from_sources=True,
    )
    run = engine.create_run(task_id, request, owner, conn)
    row = engine.store.get(run.run_id, owner, "run", conn)
    row["data"]["context"]["feedback"] = body.model_dump(mode="json")
    engine.store.put(run.run_id, owner, task_id, "run", row["data"], run.status, conn)
    save_feedback(engine, task_id, version_id, owner, body, conn)
    return run


def close_confirmed_issues(result, context):
    """Record user-confirmed resolution after an explicit source recompilation.

    Independent review still runs; unresolved/user-omitted and new findings
    continue to block a clean pass. No verdict is assigned here.
    """
    feedback = context.get("feedback", {})
    selected = {
        entry["issue_id"]: entry for entry in feedback.get("entries", []) if entry["text"].strip()
    }
    valid = {item.id for item in all_requirements(result)}
    approved = {
        item.evidence_id
        for item in result.evidence_records
        if item.source_type == "approved_design" and item.evidence_status == "direct"
    }
    rows = source_tables([item for item in result.evidence_records if item.evidence_id in approved])
    evidence = {item.evidence_id: item for item in result.evidence_records}
    for issue in result.issues:
        issue.requirement_ids = [key for key in issue.requirement_ids if key in valid]
        decision = selected.get(issue.id)
        if not decision or not approved or not feedback.get("confirm_design_inputs"):
            continue
        category = next((key for key, role in ROLES.items() if role == issue.owner_role), None)
        related = getattr(result, CATEGORIES[category]) if category else all_requirements(result)
        manual = decision["text"].startswith("依据本项目资料重新登记") is False and not re.match(
            r"^(?:功能|工况|指标|保护|测点|执行机构|设备)编号：", decision["text"]
        )
        if manual:
            related[0].details.append(
                RequirementDetail(name="用户确认补充", text=decision["text"])
            )
        # Cite the actual confirmation and the exact adopted rows. Attaching
        # every row of a whole discipline to each old finding creates an
        # unbounded audit object and obscures the basis for its resolution.
        refs = {
            item.evidence_id
            for item in result.evidence_records
            if item.evidence_id in approved and item.excerpt.strip() == "### " + issue.id
        }
        for index, item in enumerate(result.evidence_records):
            if item.evidence_id not in refs:
                continue
            for following in result.evidence_records[index + 1 :]:
                if following.source_file != item.source_file or following.excerpt.startswith("#"):
                    break
                if following.evidence_id in approved:
                    refs.add(following.evidence_id)
        if manual and refs:
            related[0].evidence_ids = list(dict.fromkeys([*related[0].evidence_ids, *sorted(refs)]))
        adopted = "\n".join(
            evidence[key].excerpt for key in decision.get("evidence_ids", []) if key in evidence
        ) + "\n" + decision["text"]
        terms = issue.description + "\n" + issue.required_material + "\n" + adopted
        identifiers = set(re.findall(r"\b(?:CF|OP|PF|PT|MS|AC|EQ)-\d{2}\b", terms))
        for prefix, first in re.findall(r"\b(MS|AC)-(\d{2})\+", terms):
            identifiers.update(key for key in rows if key.startswith(prefix + "-") and int(key[-2:]) >= int(first))
        words = set(re.findall(
            r"主/启动|启动|主路径|切换|负荷|水位|流量|量程|精度|阀位|再循环|保护|隔离|复归|恢复|压力|温度|质量|测点|执行机构",
            terms,
        ))
        quantities = set(re.findall(r"(?<![A-Za-z0-9-])(\d+(?:\.\d+)?)\s*(%FS|%|s)", terms))

        def relevance(row):
            text = "；".join(row["fields"].values())
            values = set(re.findall(r"(?<![A-Za-z0-9-])(\d+(?:\.\d+)?)\s*(%FS|%|s)", text))
            return 4 * len(values & quantities) + sum(word in text for word in words)

        ranked = sorted(rows.values(), key=relevance, reverse=True)
        refs.update(row["evidence"].evidence_id for row in ranked[:4] if relevance(row))
        for identifier, row in rows.items():
            if identifier in identifiers:
                refs.add(row["evidence"].evidence_id)
        if not refs:
            continue
        issue.status = "resolved"
        issue.closure_reason = (
            "用户确认补充内容，已依据本次明确的项目输入重新登记条目和对象引用。处理内容：" + decision["text"][:1200]
        )
        issue.closure_evidence_ids = sorted(refs)
        issue.requirement_ids = [item.id for item in related]


def reconcile_catalog_findings(result, context):
    """Resolve only mechanically provable catalogue/scope lookup mistakes.

    Keep original findings and proof. Engineering claims, numbers, delays,
    independence and other substantive review issues are never suppressed.
    """
    requirements = all_requirements(result)
    aliases = {
        item.id.split("-", 1)[1]: item
        for item in requirements
        if re.fullmatch(r"R[1-5]-(?:CF|OP|PF|PT|MS|AC|EQ)-\d{2}", item.id)
    }
    evidence = {item.evidence_id: item for item in result.evidence_records}
    decisions = context.get("feedback", {}).get("entries", [])
    historical = {entry["issue_id"] for entry in decisions}
    stored = {item.id for item in result.issues}
    for issue in result.issues:
        if issue.status not in {"open", "unresolved"}:
            continue
        proof = []
        reason = ""
        if (
            issue.category in {"ref_mismatch", "reference_gap", "invalid_reference"}
            and re.search(
                r"(?:该ID|该编号|引用编号|引用ID|目录中).*(?:缺失|不存在|未找到)", issue.description
            )
            and not any(
                word in issue.description
                for word in ("阈值", "复归条件", "退出条件", "独立性", "响应时间")
            )
        ):
            identifiers = set(re.findall(r"\b(?:CF|OP|PF|PT|MS|AC|EQ)-\d{2}\b", issue.description))
            if identifiers and all(key in aliases for key in identifiers):
                targets = [aliases[key] for key in sorted(identifiers)]
                proof = sorted({key for item in targets for key in item.evidence_ids})
                reason = (
                    "编号映射检查已确认："
                    + "；".join(key + " → " + aliases[key].id for key in sorted(identifiers))
                    + "。原始资料编号和内部需求ID均已存在，原始意见保留。"
                )
        if "focused_issue_ids" in issue.description and historical and historical <= stored:
            proof = [
                item.evidence_id
                for item in result.evidence_records
                if item.excerpt.startswith("### ISS-")
            ]
            reason = "所选旧问题的完整记录与用户补充确认均已保存，将随本次统一审核核对；专业分片只复核当前原文，不重复携带已处理旧记录。"
        if (
            not proof
            or issue.severity == "critical"
            and not all(
                evidence[key].source_type == "approved_design"
                and evidence[key].evidence_status == "direct"
                for key in proof
            )
        ):
            continue
        issue.status = "resolved"
        issue.closure_reason = reason
        issue.closure_evidence_ids = proof
