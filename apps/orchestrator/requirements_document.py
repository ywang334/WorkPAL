"""Document-first orchestration: map sources, author chapters, review, assemble.

The exemplar is deliberately not read here. Only the user's selected sources
enter model payloads. Old runs continue through their frozen legacy workflow.
"""

import json
import math
import re
import unicodedata
from collections import Counter

from apps.orchestrator.requirements_parallel import ModelSlots, collect, stage, status
from packages.adapters.requirements_validate import CATEGORIES, validate_card
from packages.adapters.validation_repair import (
    match_text_quote,
    quote_candidates,
    resolve_reference,
)
from packages.contracts.requirements import (
    CardAuditStage,
    CardChange,
    CardEquipment,
    CardIssue,
    CardRequirement,
    CardRound,
    CardScenario,
    CardTask,
    RequirementDetail,
)
from packages.contracts.requirements_document import (
    TOPIC_CATEGORIES,
    RequirementDocument,
    RequirementDocumentDraft,
    RequirementDocumentPlan,
    RequirementDocumentReview,
    RequirementDocumentSection,
)
from packages.domain.core import DomainError

PROTOCOL = "requirements-document-v1"
AUTHOR_CHARACTERS = 2800


class ReviewEvidenceError(ValueError):
    def __init__(self, errors):
        positions = "、".join(str(error["finding_index"] + 1) for error in errors)
        message = f"审核意见第{positions}项的定位、关联章节、原文编号或source_quote逐字引文无效。"
        super().__init__(message)
        self.repair_feedback = (
            message
            + "以下finding_index从0开始，一次修正列出的位置和引用，保留原有意见、原因及建议。"
            "主定位必须指向本片正文；关联章节可以引用完整目录。"
            "source_quote从单条所引原文连续复制至少5字，不必引用完整表格行；"
            "不得拼接多段或添加省略号。exact_match_source_ids指逐字引文实际所在原文；"
            "verbatim_candidates仅为复制定位提示，不代表该原文支持整条意见，须核对后选择。"
            + json.dumps(errors, ensure_ascii=False, separators=(",", ":"))
        )


async def document_stage(engine, run_id, key, role, schema, payload, instruction, semaphore):
    """Resume the admitted payload and prompt, independent of later prompt edits."""
    checkpoint = engine.store.get(run_id, kind="run")["data"]["checkpoints"].get(key)
    if checkpoint:
        payload = checkpoint["input_payload"]
        instruction = checkpoint["instruction"]
    return await stage(engine, run_id, key, role, schema, payload, instruction, semaphore)


TOPIC_ROLES = {
    "boundary": "requirements-function",
    "equipment": "requirements-measurement",
    "responsibility": "requirements-function",
    "modes": "requirements-mode",
    "functions": "requirements-function",
    "algorithms": "requirements-function",
    "protection": "requirements-protection",
    "measurement": "requirements-measurement",
    "actuators": "requirements-measurement",
    "performance": "requirements-performance",
    "interfaces": "requirements-measurement",
    "verification": "requirements-performance",
    "terms": "requirements-source",
}

POLICY = """你正在形成核电厂系统的完整测控需求说明书，适用于工艺、机电、辅助、保护或其他控制系统，不得套用任何特定反应堆或给水系统构型。
唯一事实依据是本次sources。保留系统边界、数量、对象、信号、量程、单位/标尺、逻辑公式、判据/延时/滞回、动作对象/先后顺序、权限/优先级、故障处理/锁存/复归和验证范围。把叙述整理为可执行、可检验的需求，不做摘要提纲，不输出PLC代码。
分清被控对象/操纵设备、工作路径/供给源、过程控制/独立保护、允许/自动动作、项目模型/真实机组、参考文献/批准设计、历史试验记录/待执行验证。资料只给出原则时保留原则；不自行给出定值、型号、地址、安全分级、文献结论或已完成试验。原文矛盾不能默默择一，应列清双方与待确认事项。资料中已有约束、负面要求和尚未完成范围必须保留。
语言连续清晰，减少重复说明：同一事实设主章节，其他章节说明关联；正文讲控制逻辑，设备/模式/保护/测点/执行机构/指标/接口/验证适合用表格。具体细节不应被泛泛的‘按相关要求执行’替代。用‘应’表达要求，避免把所有段落写成来源、证据、审核状态的键值卡片。
source_ids使用后端提供的整数原文编号，引用须真实相关。不要把引用编号写进正文/表格单元格。编号不等于完成工程批准。shared_constraints仅用于一致性协调，不可覆盖原文。"""

PLAN = (
    POLICY
    + """
建立全局资料地图并分配章节。读取所有source_groups，按实际系统内容形成连续说明书。
通常覆盖13个主题：系统功能边界与工艺；设备组成数量；控制对象责任；运行模式和全生命周期工况；详细控制功能；算法切换和控制权；保护异常；测量信号；执行机构反馈；性能验收；HMI通信外部接口；验证交付；术语标尺与实施边界。可根据系统实际合并/增加章节；不适用须有原文依据，不能漏掉源文档中的专题。
chapter.key依次C01、C02…，title不带章节数字。每个group_id必须且只能在一个章节承担主编写责任，group_ids保持原文顺序。不要为了五专业而截断内容。instruction说明本章内容组织和应保留的细节。shared_constraints提取跨章节关键定义、供给路径、标尺、控制权、保护/验证边界与容易混淆处，每条简洁但保留原文含义，不能补造事实。
title是最终交付文件的名称，应为对应系统的控制需求说明书，不得包含章节规划、任务分工、目录规划等过程名称。scope仅写系统功能与工程边界，不写各章应如何编写、分工或组织。只返回summary/title/scope/shared_constraints/chapters。"""
)

AUTHOR = (
    POLICY
    + """
独立编写本次chapter的指定资料部分。不要重复封面、文件属性、资料总评、总目录和全局免责声明，直接进入本章主题。完整展开primary_source_ids对应的全部实质内容，可以整理顺序、合并重复，但不得省略任何设备、清单行、工况、保护或验收项目。不需要重写其他章节或本章其他部分。chapter.instruction是整章目标，本部分只负责primary_source_ids，不能据整章目标重复编写其他分片的清单。related_source_ids仅补足关联条件，不单独生成其所属完整清单。禁止自行增加“集中待确认/资料缺项/前章未提供”台账；仅保留原文明示的待定条款，并在其实际所属段落说明。不能为了填满表格列而把其他章节已有内容标成未知；列不适用时调整表格，跨章内容按给定目录关联。
返回summary和blocks。每个block是有自然小标题的完整正文或表格；heading不带章节号，level为2或3。prose.text用自然段（换行分隔），表格columns和rows必须等宽，禁止以省略号/‘同上’省略清单。正文的columns/rows为空，表格text为空。
source_ids逐块列出真正支持内容的原文编号，覆盖全部primary_source_ids（含其标题）。sources还含related_source_ids作为跨章相关原文，可用于补齐关联条件，但不重写其主章节。source_map是全局资料目录。当前分片不等于完整项目：禁止仅因本片未提供某参数/编号就判定全局缺失，不能为每章建立推测性的缺资料台账。只有原文明示未决、矛盾或缺失时才登记待确认，其余按章节关联表述并留给全文审核判断。正文允许引用原资料的设备/需求/工况编号，必须完整保留所有编号及所属关系。不要把编号统一改名。
设备、测点、执行机构、接口、工况表可设置entity_kind为对应英文类型，其余为空。工况表尽量列出编号/工况/进入条件/控制动作与目标/退出条件/恢复要求；缺失内容写‘资料未明确’，不能编造。
表格可有多张，不要硬凑成两列。保护表保留变量/条件/延时/动作/锁存复归，测点表保留用途/量程/精度/质量处理，性能表保留指标/适用工况/计算或判定方式。保留公式、物理关系与负面约束。单部分按style_budget中的目标正文/单元格总字数和最大表格数量组织，不计算JSON、标题与引用元数据。应接近目标而非用满输出窗口；可合并同类表格，不能将正文与表格重复展开同一事实。边界、责任、标尺和待定事项仅在所属主章完整说明，其他章简短关联，避免解释性冗文。不通过删设备、工况、条件、数值或恢复要求缩短。"""
)

REVIEW = (
    POLICY
    + """
独立审核完整草稿，对照全部原文。只返回summary/findings，不重写文档，不输出没有依据的泛泛建议。
focus=accuracy时检查矛盾、数值/单位、逻辑/动作对象、独立保护和工程适用边界；focus=coverage时检查遗漏设备/编号/工况/信号/验证项、重复混乱、章节组织和控制闭环。
只报告有具体原文支持的实质问题，最多12项。每项定位parts的part_key和0起始block_index，source_ids引用能证明问题的原文，reason说清原文与草稿的具体差异，suggestion给出可直接采用的更正内容。source_quote须给出source_ids所引原文中5～500字连续逐字引文，优先从单条原文直接复制20～100字，包括原有空格；不可拼接多段、加省略号或改写，复制后核对其原文id。critical仅用于与原文明显冲突的安全动作/边界，major用于实质遗漏或逻辑错，minor用于局部表达。逐项核对信号的生成方、接收方和反馈方向，区分触发、命令、建立、动作及恢复的计时起点，核对同类设备的专用指标适用范围；不能将某对象的指标无依据扩展到另一个对象。同一事实在多个部分均有错误时，必须分别给出每个错误部分的part_key和block_index，不能只在另一条意见中带过。related_part_keys仅列核对时参考的关联部分，已经正确的部分不得要求重写。原文明示待定/尚未验证不能被误报为提取失败，不能要求自行确定未给出的工程值。没有问题时findings=[]。"""
)


def source_groups(sources):
    """Keep physical rows and headings; group by source heading, never by plant IDs."""
    groups, current = [], None
    for item in sources:
        locator = item["locator"]
        heading = locator.split("；")[0] if item["locator_type"] == "docx_heading" else ""
        if not heading:
            match = re.match(r"^\s*(?:#{1,6}\s+|\d+(?:\.\d+)*[.、\s])(.+)", item["text"])
            heading = match[1][:150] if match else (current or {}).get("heading", item["file"])
        if (
            current is None
            or heading != current["heading"]
            or current["file"] != item["file"]
            or sum(len(s["text"]) for s in current["sources"]) + len(item["text"]) > 2400
        ):
            current = {
                "id": f"G{len(groups) + 1:03}",
                "heading": heading,
                "file": item["file"],
                "sources": [],
            }
            groups.append(current)
        current["sources"].append(item)
    return groups


def check_document_stage(value, payload):
    allowed = {s["id"] for s in payload.get("sources", [])}
    if isinstance(value, RequirementDocumentPlan):
        groups = [g for chapter in value.chapters for g in chapter.group_ids]
        if Counter(groups) != Counter(g["id"] for g in payload["source_groups"]):
            raise ValueError("章节必须完整且不重复地分配每个原文group_id")
        keys = [c.key for c in value.chapters]
        if keys != [f"C{i:02}" for i in range(1, len(keys) + 1)]:
            raise ValueError("章节key须按顺序使用C01、C02…")
    elif isinstance(value, RequirementDocumentDraft):
        # A source heading is a locator, not an omitted engineering requirement.
        # Attach it to the block containing records from that heading, avoiding
        # a full model call just to add a title's citation number.
        cited = {i for block in value.blocks for i in block.source_ids}
        sources = {s["id"]: s for s in payload["sources"]}
        for source in payload["sources"]:
            if source["id"] in cited or source.get("locator_type") != "docx_heading":
                continue
            heading = source.get("locator", "").split("；")[0]
            if source["text"].strip() == heading.strip():
                target = next(
                    (
                        block
                        for block in value.blocks
                        if any(
                            sources.get(i, {}).get("locator", "").startswith(heading + "；")
                            for i in block.source_ids
                        )
                    ),
                    value.blocks[0],
                )
                target.source_ids.append(source["id"])
        used = set()
        for block in value.blocks:
            if set(block.source_ids) - allowed:
                raise ValueError("章节引用了未提供的原文编号")
            used.update(block.source_ids)
        missing = set(payload["primary_source_ids"]) - used
        if missing:
            raise ValueError(
                f"尚未处理这些原文编号：{sorted(missing)}；补入对应实际内容，不能只添加引用"
            )
    elif isinstance(value, RequirementDocumentReview):
        parts = {p["key"]: p for p in payload["parts"]}
        records = {s["id"]: s for s in payload["sources"]}
        texts = {identifier: source["text"] for identifier, source in records.items()}
        related_keys = parts.keys() | {part["key"] for part in payload.get("document_outline", [])}
        errors, resolved = [], []
        for index, item in enumerate(value.findings):
            key = resolve_reference(item.part_key, parts)
            related = [resolve_reference(ref, related_keys) for ref in item.related_part_keys]
            issue = {}
            if key not in parts:
                issue["available_part_keys"] = list(parts)
            elif not 0 <= item.block_index < len(parts[key]["blocks"]):
                issue["block_index"] = item.block_index
                issue["block_count"] = len(parts[key]["blocks"])
            if invalid := sorted(set(related) - related_keys):
                issue["invalid_related_part_keys"] = invalid
            source_ids = item.source_ids
            if invalid := sorted(set(source_ids) - allowed):
                issue["invalid_source_ids"] = invalid
            quote = next((
                match for identifier in dict.fromkeys(source_ids) if identifier in texts
                if (match := match_text_quote(item.source_quote, texts[identifier], minimum=5))
                is not None
            ), None)
            if quote is None and not issue and len(source_ids) == 1:
                block = parts[key]["blocks"][item.block_index]
                replacement = locate_miscited_quote(item.source_quote, source_ids[0], block, records)
                if replacement is not None:
                    source_ids, quote = [replacement], item.source_quote
            if quote is None or "invalid_source_ids" in issue:
                issue.update(source_ids=item.source_ids, source_quote=item.source_quote,
                             **quote_candidates(item.source_quote, item.source_ids, texts))
            if issue:
                errors.append({"finding_index": index, "part_key": item.part_key, **issue})
            else:
                resolved.append((item, key, related, source_ids, quote))
        if errors:
            raise ReviewEvidenceError(errors)
        for item, key, related, source_ids, quote in resolved:
            item.part_key, item.related_part_keys, item.source_quote = key, related, quote
            item.source_ids = source_ids


def locate_miscited_quote(quote, provided_id, block, records):
    """Resolve a single miscitation using the exact quote and the frozen block."""
    if len(quote.strip()) < 5:
        return None
    matches = [identifier for identifier, source in records.items() if quote in source["text"]]
    if len(matches) != 1 or matches[0] not in block.get("source_ids", []):
        return None
    identifier = matches[0]
    original, actual = records[provided_id], records[identifier]
    section = original.get("locator", "").split("；", 1)[0]
    if (original.get("file") and original.get("file") == actual.get("file") and section
            and section == actual.get("locator", "").split("；", 1)[0]):
        return identifier
    return None


def author_jobs(plan, groups):
    by_id = {g["id"]: g for g in groups}
    jobs = []
    for chapter in plan.chapters:
        pages, page, size = [], [], 0
        for gid in chapter.group_ids:
            for source in by_id[gid]["sources"]:
                if page and size + len(source["text"]) > AUTHOR_CHARACTERS:
                    pages.append(page)
                    page, size = [], 0
                page.append(source)
                size += len(source["text"])
        if page:
            pages.append(page)
        for index, sources in enumerate(pages, 1):
            jobs.append(
                {
                    "key": f"{chapter.key}-P{index:02}",
                    "chapter": chapter.model_dump(),
                    "part": index,
                    "parts": len(pages),
                    "sources": sources,
                    "primary_source_ids": [s["id"] for s in sources],
                }
            )
    return jobs


def add_related_sources(jobs, sources):
    """Small, source-grounded cross-chapter context; no plant-specific keywords."""

    def terms(text):
        tokens = []
        for word in re.findall(r"[A-Za-z][A-Za-z0-9_-]+|[\u4e00-\u9fff]{2,}", text):
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1)) if re.fullmatch(
                r"[\u4e00-\u9fff]+", word
            ) else tokens.append(word.lower())
        return Counter(tokens)

    vectors = {s["id"]: terms(s["text"]) for s in sources}
    frequency = Counter(token for v in vectors.values() for token in v)
    weights = {
        token: math.log((len(sources) + 1) / (count + 1)) + 1 for token, count in frequency.items()
    }
    for job in jobs:
        query = terms("\n".join(s["text"] for s in job["sources"]))
        own = set(job["primary_source_ids"])

        def score(source):
            vector = vectors[source["id"]]
            return sum(
                min(count, 3) * min(query.get(token, 0), 3) * weights[token] ** 2
                for token, count in vector.items()
            ) / math.sqrt(max(1, sum(vector.values())))

        related = []
        size = 0
        for source in sorted((s for s in sources if s["id"] not in own), key=score, reverse=True):
            if len(related) >= 12:
                break
            if size + len(source["text"]) <= 2200:
                related.append(source)
                size += len(source["text"])
        job["sources"] = [*job["sources"], *related]
        job["related_source_ids"] = [s["id"] for s in related]
    return jobs


def finding_affects(finding, job):
    mentions = {
        finding.part_key,
        *finding.related_part_keys,
        *re.findall(
            r"(?<![A-Za-z0-9])C\d{2}(?:-P\d{2})?(?![A-Za-z0-9])",
            finding.reason + "\n" + finding.suggestion,
        ),
    }
    return job["key"] in mentions or job["chapter"]["key"] in mentions


def style_budget(job):
    primary = set(job["primary_source_ids"])
    characters = sum(len(s["text"]) for s in job["sources"] if s["id"] in primary)
    tables = {
        "boundary": 0,
        "equipment": 3,
        "responsibility": 1,
        "modes": 2,
        "functions": 1,
        "algorithms": 2,
        "protection": 2,
        "measurement": 2,
        "actuators": 2,
        "performance": 1,
        "interfaces": 2,
        "verification": 2,
        "terms": 1,
    }
    return {
        "target_body_characters": max(1000, round(characters * 1.6) + 200),
        "maximum_body_characters": max(1500, characters * 2 + 400),
        "maximum_tables": tables[job["chapter"]["topic"]],
    }


def correction_jobs(jobs, findings):
    # Related parts supply context. Rewrite a part only when the reviewer
    # explicitly locates a substantive error there.
    return [
        job
        for job in jobs
        if any(f.part_key == job["key"] and f.severity in {"critical", "major"} for f in findings)
    ]


def needs_editing(draft, budget):
    characters = sum(len(b.text) + sum(len(c) for row in b.rows for c in row) for b in draft.blocks)
    return (
        characters > budget["maximum_body_characters"]
        or sum(b.kind == "table" for b in draft.blocks) > budget["maximum_tables"]
    )


def retain_named_source_constraints(jobs, drafts, sources):
    """Keep source prohibitions when paraphrasing loses a named object/alias."""
    from packages.contracts.requirements_document import RequirementDocumentBlock

    def normalize(text):
        return unicodedata.normalize("NFKC", text).translate(
            str.maketrans({"‑": "-", "–": "-", "—": "-", "−": "-"})
        )

    body = normalize("\n".join(block_text(b) for draft in drafts.values() for b in draft.blocks))
    owners = {i: j["key"] for j in jobs for i in j["primary_source_ids"]}
    count = 0
    for source in sources:
        if not re.search(r"不得|禁止|不应|不允许", source["text"]):
            continue
        tokens = set(
            re.findall(r"(?<![A-Za-z0-9])[A-Z]{2,8}(?:-[A-Z0-9]+)+", normalize(source["text"]))
        )
        if not any(token not in body for token in tokens):
            continue
        drafts[owners[source["id"]]].blocks.append(
            RequirementDocumentBlock(
                kind="prose", heading="原文明确约束", text=source["text"], source_ids=[source["id"]]
            )
        )
        body += "\n" + normalize(source["text"])
        count += 1
    return count


def make_sources(result):
    return [
        {
            "id": n,
            "evidence_id": e.evidence_id,
            "file": e.source_file,
            "locator": e.locator,
            "locator_type": e.locator_type,
            "status": e.evidence_status,
            "text": e.excerpt,
        }
        for n, e in enumerate(result.evidence_records, 1)
    ]


def block_text(block):
    return (
        block.text
        if block.kind == "prose"
        else block.text
        + "\n"
        + "\n".join(
            "；".join(f"{k}：{v}" for k, v in zip(block.columns, row)) for row in block.rows
        )
    )


def review_jobs(common, sources, parts):
    """Review complete parts once; shard only when the selected context needs it."""
    from packages.adapters.requirements_json import document_context_budget, json_request

    budget = document_context_budget() - 4000
    parts = [
        {**p, "blocks": [{**b, "block_index": i} for i, b in enumerate(p["blocks"])]} for p in parts
    ]
    by_id = {s["id"]: s for s in sources}
    outline = [{"key": p["key"], "chapter": p["chapter"]} for p in parts]

    def build(selected, focus):
        identifiers = {
            i for part in selected for block in part["blocks"] for i in block["source_ids"]
        }
        return {
            **common,
            "focus": focus,
            "sources": [by_id[i] for i in sorted(identifiers)],
            "parts": selected,
            "document_outline": outline,
            "scope_note": "只审核本片提供的完整章节；其他章节只在目录中出现不能当作全局缺失。",
            "job_title": "原文一致性审核" if focus == "accuracy" else "覆盖与组织审核",
        }

    pages, page = [], []
    for part in parts:
        candidate = [*page, part]
        size = len(
            json.dumps(
                json_request(build(candidate, "coverage"), RequirementDocumentReview, REVIEW),
                ensure_ascii=False,
            ).encode()
        )
        if size > budget and page:
            pages.append(page)
            page = []
        page.append(part)
        if (
            len(
                json.dumps(
                    json_request(build(page, "coverage"), RequirementDocumentReview, REVIEW),
                    ensure_ascii=False,
                ).encode()
            )
            > budget
        ):
            raise DomainError(
                "REQUIREMENTS_CONTEXT_BUDGET",
                "单个完整章节超过审核上下文预算；未截断原文或草稿",
                422,
            )
    if page:
        pages.append(page)
    return [
        (focus + f"/{n}", build(page, focus))
        for focus in ("accuracy", "coverage")
        for n, page in enumerate(pages, 1)
    ]


async def review_parts(engine, run_id, common, sources, parts, semaphore):
    jobs = review_jobs(common, sources, parts)
    current = engine.run(run_id)
    current.total_stages += len(jobs) - 2
    engine.save_run(engine.store.get(run_id, kind="run"), current)
    return await collect(
        document_stage(
            engine,
            run_id,
            "document/review/" + key,
            "requirements-auditor",
            RequirementDocumentReview,
            payload,
            REVIEW,
            semaphore,
        )
        for key, payload in jobs
    )


async def audit_existing(engine, run_id, result):
    sources = make_sources(result)
    parts = [
        {"key": s.key, "chapter": s.title, "blocks": [b.model_dump() for b in s.blocks]}
        for s in result.document.sections
    ]
    status(engine, run_id, "audit", "核对完整测控需求", "对照已保存原文，检查内容一致性和覆盖。")
    reviews = await review_parts(
        engine,
        run_id,
        {"document_protocol": PROTOCOL, "project": result.module.module_name},
        sources,
        parts,
        ModelSlots(),
    )
    issues = []
    from apps.orchestrator.requirements import checksum

    for review in reviews:
        for f in review.findings:
            issues.append(
                CardIssue(
                    id="ISS-DOC-AUDIT-" + checksum(f.model_dump())[:12],
                    severity=f.severity,
                    category="document_review",
                    description=f.reason,
                    owner_role="requirements-auditor",
                    requirement_ids=[],
                    evidence_ids=[sources[i - 1]["evidence_id"] for i in f.source_ids],
                    required_material="核对原文与相应章节",
                    impact="影响相应章节的需求一致性",
                    next_action=f.suggestion,
                    status="unresolved",
                )
            )
    return CardAuditStage(
        schema_version="1.0",
        summary="；".join(r.summary for r in reviews)[:2000],
        verdict="fail"
        if any(i.severity == "critical" for i in issues)
        else "pass_with_open_items"
        if issues
        else "pass",
        issues=issues,
        checks=[
            RequirementDetail(name=name, text="已对照原文完成本项内容核对；意见按实际结果保留。")
            for name in ["系统边界", "控制逻辑", "信号与设备", "参数与适用范围", "验证与覆盖"]
        ],
    )


def project_document(result, document, sources):
    """Preserve every paragraph/row in downstream DTOs; no invented numeric approval.

    The document is the primary output. The legacy lists are a searchable lossless
    text projection, not a second model extraction that can disagree with it.
    """
    evidence = {s["id"]: s["evidence_id"] for s in sources}
    for field in CATEGORIES.values():
        setattr(result, field, [])
    (
        result.scenarios,
        result.equipment,
        result.measurement_points,
        result.actuators,
        result.interfaces,
    ) = [], [], [], [], []
    for section in document.sections:
        category = TOPIC_CATEGORIES[section.topic]
        for bi, block in enumerate(section.blocks, 1):
            rows = (
                [block.text]
                if block.kind == "prose"
                else ([block.text] if block.text else [])
                + ["；".join(f"{k}：{v}" for k, v in zip(block.columns, row)) for row in block.rows]
            )
            refs = [evidence[i] for i in dict.fromkeys(block.source_ids)]
            for ri, text in enumerate(rows, 1):
                for offset in range(0, len(text), 1900):
                    identity = f"DOC-{section.key}-{bi:03}-{ri:03}-{offset // 1900 + 1}"
                    getattr(result, CATEGORIES[category]).append(
                        CardRequirement(
                            id=identity,
                            title=(block.heading or section.title)[:2000],
                            statement=text[offset : offset + 1900],
                            controlled_object=result.module.module_name,
                            variable=section.title,
                            control_kind="unspecified",
                            scenario_ids=[],
                            measurement_ids=[],
                            actuator_ids=[],
                            evidence_ids=refs,
                            evidence_status="direct"
                            if all(
                                s["status"] == "direct"
                                for s in sources
                                if s["id"] in block.source_ids
                            )
                            else "reference_only",
                            issue_ids=[],
                            values=[],
                            details=[RequirementDetail(name="所在章节", text=section.title)],
                        )
                    )
            if block.entity_kind and block.kind == "table":
                for ri, row in enumerate(block.rows, 1):
                    identifier = f"OBJ-{section.key}-{bi:03}-{ri:03}"
                    content = "；".join(f"{k}：{v}" for k, v in zip(block.columns, row))[:2000]

                    def cell(words):
                        return next(
                            (
                                str(v)
                                for k, v in zip(block.columns, row)
                                if any(w in k for w in words)
                            ),
                            "",
                        )

                    if block.entity_kind == "scenario":
                        result.scenarios.append(
                            CardScenario(
                                id=identifier,
                                name=cell(["工况", "名称"])[:2000] or row[0][:2000],
                                lifecycle=section.title,
                                entry_conditions=cell(["进入"]),
                                objectives=cell(["目标"]),
                                response=cell(["动作", "响应"]),
                                exit_conditions=cell(["退出"]),
                                recovery=cell(["恢复", "复归"]),
                                actuator_ids=[],
                                evidence_ids=refs,
                                issue_ids=[],
                            )
                        )
                    else:
                        item = CardEquipment(
                            id=identifier,
                            name=(cell(["名称", "对象", "测量变量"]) or row[0])[:2000],
                            tag=cell(["项目位号", "设备位号"]),
                            kind=block.entity_kind,
                            purpose=content,
                            evidence_ids=refs,
                            values=[],
                        )
                        field = {
                            "measurement": "measurement_points",
                            "actuator": "actuators",
                            "interface": "interfaces",
                            "equipment": "equipment",
                        }[block.entity_kind]
                        getattr(result, field).append(item)
    result.document = document


async def analyze(engine, run_id, context):
    from apps.orchestrator.requirements import checksum

    run = engine.run(run_id)
    result = engine.initial_result(run, CardTask.model_validate(context["task"]), context)
    sources = make_sources(result)
    groups = source_groups(sources)
    semaphore = ModelSlots()
    common = {
        "document_protocol": PROTOCOL,
        "project": result.module.module_name,
        "request": context["information"],
    }
    status(engine, run_id, "plan", "建立系统资料地图", "梳理对象、章节与跨章节约束。")
    plan = await document_stage(
        engine,
        run_id,
        "document/plan",
        "requirements-control",
        RequirementDocumentPlan,
        {**common, "source_groups": groups, "job_title": "规划说明书结构"},
        PLAN,
        semaphore,
    )
    saved = engine.store.get(run_id, kind="run")["data"]
    jobs = saved.get("document_author_jobs")
    if not jobs:
        old = [
            cp["input_payload"]
            for key, cp in saved["checkpoints"].items()
            if key.startswith("analysis/")
        ]
        if old:
            # Migration of the isolated first calibration: all author parts had
            # completed before the unsent review-budget failure. Reuse exactly.
            if {i for job in old for i in job["primary_source_ids"]} != {s["id"] for s in sources}:
                raise DomainError(
                    "CHECKPOINT_CONFLICT", "缺少冻结的完整章节计划，不能改变原任务分片", 409
                )
            jobs = sorted(old, key=lambda job: job["key"])
        else:
            jobs = add_related_sources(author_jobs(plan, groups), sources)
    counts = Counter(TOPIC_ROLES[j["chapter"]["topic"]] for j in jobs)
    row = engine.store.get(run_id, kind="run")
    current = engine.run(run_id)
    current.stage_totals = dict(counts)
    current.total_stages = len(jobs) + 4
    row["data"]["document_plan"] = plan.model_dump(mode="json")
    row["data"]["document_author_jobs"] = jobs
    engine.save_run(row, current)
    status(
        engine,
        run_id,
        "analysis",
        "并行编写需求章节",
        f"按实际资料分配{len(plan.chapters)}章，逐项保留工程细节。",
    )

    def payload(job):
        return {
            **common,
            **job,
            "shared_constraints": plan.shared_constraints,
            "outline": [{"key": c.key, "title": c.title} for c in plan.chapters],
            "source_map": [
                {
                    "heading": g["heading"],
                    "source_range": [g["sources"][0]["id"], g["sources"][-1]["id"]],
                }
                for g in groups
            ],
            "job_title": job["chapter"]["title"]
            + (f" · 第{job['part']}/{job['parts']}部分" if job["parts"] > 1 else ""),
            "goal": job["chapter"]["instruction"],
            "style_budget": style_budget(job),
        }

    # Restore uncertain original sessions before admitting new remote requests.
    checkpoints = engine.store.get(run_id, kind="run")["data"]["checkpoints"]
    dispatch = sorted(
        jobs,
        key=lambda j: (
            checkpoints.get("analysis/" + j["key"], {}).get("state") not in {"requested", "unknown"}
        ),
    )
    drafts = await collect(
        document_stage(
            engine,
            run_id,
            "analysis/" + j["key"],
            TOPIC_ROLES[j["chapter"]["topic"]],
            RequirementDocumentDraft,
            payload(j),
            AUTHOR,
            semaphore,
        )
        for j in dispatch
    )
    drafts = dict(zip([j["key"] for j in dispatch], drafts))
    editing = [j for j in jobs if needs_editing(drafts[j["key"]], style_budget(j))]
    if editing:
        status(
            engine,
            run_id,
            "editing",
            "整理需求正文与表格",
            "合并重复解释与零散表格，保留完整需求内容。",
        )
        current = engine.run(run_id)
        current.total_stages += len(editing)
        engine.save_run(engine.store.get(run_id, kind="run"), current)
        edited = await collect(
            document_stage(
                engine,
                run_id,
                "editing/" + j["key"],
                TOPIC_ROLES[j["chapter"]["topic"]],
                RequirementDocumentDraft,
                {**payload(j), "existing_draft": drafts[j["key"]].model_dump()},
                AUTHOR
                + "\n你现在负责定稿精简。现有草稿过度展开；应压缩到style_budget目标字数附近，并遵守表格数量预算。仅对同一事实说明一次，合并同类清单，删除泛泛的解释、重复免责声明、反复列出的责任/标尺/缺项，以及引用其他章节时再次重复的完整条款。系统边界用简洁正文；设备/测点/保护/工况清单保留完整各行。不得删除独有条件、数值、单位、对象、动作、恢复或未执行验证范围，也不能只加引用而省略内容。返回精简后的本部分完整blocks。",
                semaphore,
            )
            for j in editing
        )
        drafts.update(zip([j["key"] for j in editing], edited))
    retained_constraints = retain_named_source_constraints(jobs, drafts, sources)
    status(
        engine, run_id, "audit", "并行核对原文与全文", "核对逻辑、参数、对象、覆盖及章节间一致性。"
    )
    parts = [
        {
            "key": j["key"],
            "chapter": j["chapter"]["title"],
            "blocks": [b.model_dump() for b in drafts[j["key"]].blocks],
        }
        for j in jobs
    ]
    reviews = await review_parts(engine, run_id, common, sources, parts, semaphore)
    findings = []
    seen = set()
    for review in reviews:
        for finding in review.findings:
            key = (finding.part_key, finding.block_index, finding.reason)
            if key not in seen:
                findings.append(finding)
                seen.add(key)
    corrections = correction_jobs(jobs, findings)
    if corrections:
        status(
            engine,
            run_id,
            "revision",
            "修订审核发现的问题",
            "仅修订有明确原文依据的章节，保留其他已完成内容。",
        )
        current = engine.run(run_id)
        current.total_stages += len(corrections)
        engine.save_run(engine.store.get(run_id, kind="run"), current)
        revised = await collect(
            document_stage(
                engine,
                run_id,
                "revision/" + j["key"],
                TOPIC_ROLES[j["chapter"]["topic"]],
                RequirementDocumentDraft,
                {
                    **payload(j),
                    "sources": [
                        s
                        for s in sources
                        if s["id"]
                        in {source["id"] for source in j["sources"]}
                        | {i for block in drafts[j["key"]].blocks for i in block.source_ids}
                        | {i for f in findings if finding_affects(f, j) for i in f.source_ids}
                    ],
                    "previous_draft": drafts[j["key"]].model_dump(),
                    "review_findings": [f.model_dump() for f in findings if finding_affects(f, j)],
                },
                AUTHOR
                + "\n修订review_findings定位的问题及被点名关联部分的不一致；已正确的本部分条款保持原义。逐项依据原文纠正，返回本部分完整blocks；保留未涉及内容、所有编号、数值和原文覆盖。不能用删除问题段落/改成笼统语句规避问题。",
                semaphore,
            )
            for j in corrections
        )
        drafts.update(zip([j["key"] for j in corrections], revised))
    retained_constraints += retain_named_source_constraints(jobs, drafts, sources)
    sections = [
        RequirementDocumentSection(
            key=c.key,
            title=c.title,
            topic=c.topic,
            blocks=[
                b for j in jobs if j["chapter"]["key"] == c.key for b in drafts[j["key"]].blocks
            ],
        )
        for c in plan.chapters
    ]
    used = {i for section in sections for b in section.blocks for i in b.source_ids}
    from packages.adapters.requirements_document_names import document_scope, document_title

    document = RequirementDocument(
        title=document_title(plan.title, result.module.module_name),
        scope=document_scope(plan.scope),
        sections=sections,
        source_index={str(s["id"]): s["evidence_id"] for s in sources},
        coverage={
            "source_records": len(sources),
            "referenced_records": len(used),
            "chapters": len(sections),
            "author_parts": len(jobs),
            "reviewers": 2,
            "revised_parts": len(corrections),
            "edited_parts": len(editing),
            "retained_source_constraints": retained_constraints,
        },
        review_summary="；".join(r.summary for r in reviews),
        findings=findings,
    )
    result.system_boundary = document.scope
    project_document(result, document, sources)
    for n, f in enumerate(findings, 1):
        # Retain the independent finding even after revision; do not assert that
        # a model's own edit constitutes independent engineering approval.
        engine.merge_issues(
            result,
            [
                CardIssue(
                    id=f"ISS-DOC-{n:03}",
                    severity=f.severity,
                    category="document_review",
                    description=f.reason,
                    owner_role="requirements-auditor",
                    requirement_ids=[],
                    evidence_ids=[sources[i - 1]["evidence_id"] for i in f.source_ids],
                    required_material="核对修订后的章节与原文"
                    if any(j["key"] == f.part_key for j in corrections)
                    else "核对本项审核意见",
                    impact="影响相应章节的需求一致性",
                    next_action=f.suggestion,
                    status="unresolved",
                )
            ],
        )
    audit = CardAuditStage(
        schema_version="1.0",
        summary=document.review_summary[:2000],
        verdict="fail"
        if any(f.severity == "critical" for f in findings)
        else "pass_with_open_items"
        if findings or result.issues
        else "pass",
        checks=[
            RequirementDetail(name=name, text=text)
            for name, text in [
                (
                    "原文覆盖",
                    f"{len(used)}/{len(sources)}条原文已关联正文或表格；编号覆盖不等于语义审核通过。",
                ),
                ("内容核对", "已并发完成原文一致性与覆盖组织审核。"),
                ("定向修订", f"{len(corrections)}个章节部分已依据审核意见修订，原始意见保留。"),
                ("工程适用性", "模型项目参数、参考值与批准工程参数分别表达；不宣称现场验收完成。"),
                ("引用与结构", "由代码核对来源编号、段落结构及完整正文。"),
            ]
        ],
        issues=[],
    )
    result.audit = audit
    engine.enforce_verdict(result, audit)
    result.version.delivery_state = "draft" if audit.verdict == "fail" else "candidate_baseline"
    result.round_records = [
        CardRound(
            round=1,
            goal="形成完整系统测控需求说明书并核对原文",
            completed_roles=["requirements-control", *counts, "requirements-auditor"],
            audit=audit,
        )
    ]
    result.change_log = [
        CardChange(
            kind="modified" if context.get("base_result") else "added",
            entity_id=s.key,
            reason="按原文组织完整需求章节并进行内容核对",
        )
        for s in sections
    ]
    errors = validate_card(result)
    if errors:
        raise DomainError("REQUIREMENTS_INVALID", "；".join(errors[:6]), 503)
    row = engine.store.get(run_id, kind="run")
    row["data"]["document_snapshot"] = {
        "result": result.model_dump(mode="json"),
        "sha256": checksum(result.model_dump(mode="json")),
    }
    engine.save_run(row, engine.run(run_id))
    return result
