"""Read actual Word content once; route complete facts without model summaries."""

import hashlib
import re

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from packages.adapters.office_worker import checked_archive
from packages.contracts.strategy import StrategyFact, StrategyInput
from packages.domain.core import DomainError

TOPICS = {
    "lifecycle": "调试、启动、运行、负荷变化、停机",
    "maintenance": "检修退出、试验、重新投入",
    "transfer": "主备、供给路径、控制权交接与切换失败",
    "manual_auto": "手自动切换、跟踪及失败恢复",
    "measurement_failure": "坏质量、失真、冗余丧失",
    "actuator_failure": "卡涩、拒动、失控及动力丧失",
    "infrastructure_failure": "控制器、通信、I/O、供电异常",
    "external_disturbance": "外部接口、负荷扰动及容量限制",
    "protection_reset": "保护触发、锁存、复归与恢复许可",
    "combined_events": "连续/组合事件与优先级冲突",
}


def read_document_facts(document):
    """Read actual visible content under native block bookmarks, not a sidecar."""
    facts, notes, current, entity = [], [], None, ""
    for index, block in enumerate(document.iter_inner_content(), 1):
        if isinstance(block, Paragraph):
            marker = next(
                (
                    re.fullmatch(r"REQ_(R[1-5])_(C\d+)_(B\d+)_(\w+)", b.get(qn("w:name"), ""))
                    for b in block._p.iter(qn("w:bookmarkStart"))
                    if b.get(qn("w:name"), "").startswith("REQ_")
                ),
                None,
            )
            if marker:
                category, chapter, number, entity = marker.groups()
                current = StrategyFact(
                    id=f"{category}-DOC-{chapter}-{number}",
                    kind=category,
                    title=block.text or chapter,
                    locator=f"{block.text}；正文块 {index}",
                )
                facts.append(current)
            elif block.style and block.style.name == "Heading 1":
                current = None
            elif current and block.text.strip() and not block.text.startswith("依据："):
                current.text += ("\n" if current.text else "") + block.text
            elif not current and block.text.strip():
                notes.append(block.text[:2000])
        elif current:
            rows = [[c.text for c in row.cells] for row in block.rows]
            if not rows:
                continue
            header = rows[0]
            for n, row in enumerate(rows[1:], 1):
                fields = dict(zip(header, row))
                text = "；".join(f"{k}：{v}" for k, v in fields.items())
                title = next(
                    (
                        v
                        for k, v in fields.items()
                        if any(word in k for word in ("名称", "对象", "工况", "测量变量"))
                    ),
                    row[0],
                )[:2000]
                facts.append(
                    StrategyFact(
                        id=current.id + f"-R{n:03}",
                        kind=current.kind,
                        title=title,
                        text=text,
                        fields=fields,
                        locator=current.locator + f"；表格行{n + 1}",
                    )
                )
                if entity in {"scenario", "measurement", "actuator", "equipment", "interface"}:
                    facts.append(
                        StrategyFact(
                            id="OBJ-" + current.id + f"-R{n:03}",
                            kind=entity,
                            title=title,
                            text=text,
                            fields=fields,
                            locator=current.locator + f"；表格行{n + 1}",
                        )
                    )
    return [f for f in facts if f.text or f.fields], notes


def _read_numbered_strategy_card(path, name=None):
    checked_archive(path)
    document = Document(path)
    if any(
        b.get(qn("w:name"), "").startswith("REQ_")
        for b in document.element.iter(qn("w:bookmarkStart"))
    ):
        facts, notes = read_document_facts(document)
        if not facts or not any(f.kind == "R1" for f in facts):
            raise DomainError(
                "STRATEGY_CARD_UNREADABLE", "未识别到有效控制功能正文，请核对输入需求。", 422
            )
        identifiers = [f.id for f in facts]
        if len(identifiers) != len(set(identifiers)):
            raise DomainError("STRATEGY_DUPLICATE_ID", "需求存在重复编号，请先核对原需求。", 422)
        if sum(len(f.model_dump_json()) for f in facts) > 1_000_000:
            raise DomainError(
                "STRATEGY_INPUT_BUDGET", "需求超过分析预算，请按控制子系统拆分。", 422
            )
        return StrategyInput(
            name=name or path.name,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            requirements=[f for f in facts if f.kind.startswith("R")],
            scenarios=[f for f in facts if f.kind == "scenario"],
            equipment=[
                f for f in facts if f.kind in {"measurement", "actuator", "equipment", "interface"}
            ],
            notes=notes,
        )
    facts, notes, current = [], [], None
    for index, block in enumerate(document.iter_inner_content(), 1):
        if isinstance(block, Paragraph):
            value = block.text.strip()
            if not value:
                continue
            match = re.match(r"^(R[1-5]-[^\s·]+)\s*·\s*(.+)$", value)
            extra = re.match(r"^(工况|测点|执行机构|设备|接口)\s+([^\s·]+)\s*·\s*(.+)$", value)
            if match or extra:
                current = StrategyFact(
                    id=match[1] if match else extra[2],
                    title=match[2] if match else extra[3],
                    kind=match[1][:2]
                    if match
                    else {
                        "工况": "scenario",
                        "测点": "measurement",
                        "执行机构": "actuator",
                        "设备": "equipment",
                        "接口": "interface",
                    }[extra[1]],
                    locator=f"{value}；正文块 {index}",
                )
                facts.append(current)
            elif block.style and block.style.name.startswith("Heading"):
                current = None
            elif current:
                current.text += ("\n" if current.text else "") + value
            else:
                notes.append(value)
        elif current:
            for row in block.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if len(cells) >= 2:
                    key, value = cells[0], " | ".join(cells[1:])
                    current.fields[key] = (
                        current.fields.get(key, "")
                        + ("\n" if key in current.fields else "")
                        + value
                    )
    if not facts or not any(f.kind == "R1" for f in facts):
        raise DomainError(
            "STRATEGY_CARD_UNREADABLE",
            "未识别到测控需求的编号条目，请使用第一阶段导出的 Word。",
            422,
        )
    ids = [f.id for f in facts]
    if len(ids) != len(set(ids)):
        raise DomainError("STRATEGY_DUPLICATE_ID", "需求存在重复编号，请先核对原需求。", 422)
    if sum(len(f.model_dump_json()) for f in facts) > 1_000_000:
        raise DomainError("STRATEGY_INPUT_BUDGET", "需求超过分析预算，请按控制子系统拆分。", 422)
    return StrategyInput(
        name=name or path.name,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        requirements=[f for f in facts if f.kind.startswith("R")],
        scenarios=[f for f in facts if f.kind == "scenario"],
        equipment=[
            f for f in facts if f.kind in {"measurement", "actuator", "equipment", "interface"}
        ],
        notes=notes,
    )


def compact_fact(fact):
    """Select actual content, not an LLM digest; every fact stays in the saved input."""
    if fact.kind.startswith("R"):
        # The numbered Word card repeats its statement in the detail table.
        fields = {
            key: value
            for key, value in fact.fields.items()
            if key in {"关联工况", "关联测点", "关联执行机构", "对象 / 变量"}
        }
        obj = fields.get("对象 / 变量", "")
        if obj and all(part in fact.text + fact.title for part in obj.split(" / ")):
            fields.pop("对象 / 变量")
        return {
            "id": fact.id,
            "name": fact.title,
            "text": fact.text or "；".join(f"{k}：{v}" for k, v in fact.fields.items()),
            "links": fields,
        }
    return {
        "id": fact.id,
        "kind": fact.kind,
        "name": fact.title,
        "fields": {
            k: v
            for k, v in fact.fields.items()
            if k not in {"内部ID", "名称", "证据", "证据 / 问题", "证据状态"}
        },
        **({"text": fact.text} if fact.text else {}),
    }


def source_refs(card):
    return {fact.id for fact in card.requirements + card.scenarios + card.equipment}


def requires_recovery(card, scenario_ids):
    """A declared source exit must not become an absorbing state by model choice."""
    empty = {"", "无", "无退出", "无恢复", "无需恢复", "不适用", "终止", "-", "—"}
    return any(
        re.sub(r"[\s。；;]", "", value) not in empty
        for scenario in card.scenarios
        if scenario.id in scenario_ids
        for key, value in scenario.fields.items()
        if key in {"退出条件", "恢复路径", "复归条件", "恢复条件"}
    )


def read_strategy_card(path, name=None):
    """Preserve the edited Word body for the document harness; retain legacy facts."""
    from packages.adapters.requirements_extract import extract_source
    from packages.contracts.strategy_document import StrategySourceRecord

    checked_archive(path)
    name = name or path.name
    records, warnings, status = extract_source(path, "strategy-input", name)
    if status != "readable" or sum(len(row.text) for row in records) < 50:
        raise DomainError(
            "STRATEGY_CARD_UNREADABLE", "需求Word正文无法完整读取，请检查文档后重新上传。", 422
        )
    if sum(len(row.text) for row in records) > 220_000:
        raise DomainError(
            "STRATEGY_INPUT_BUDGET", "需求正文超过22万字符，请按控制子系统拆分。", 422
        )
    try:
        card = _read_numbered_strategy_card(path, name)
    except DomainError as error:
        if error.code != "STRATEGY_CARD_UNREADABLE":
            raise
        card = StrategyInput(
            name=name,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            requirements=[],
            scenarios=[],
            equipment=[],
        )
    card.sources = [
        StrategySourceRecord(
            id=index,
            file=name,
            locator=row.locator,
            text=row.text,
            context="metadata"
            if row.locator.split("；")[0] in {"目录", "附录 A 资料与原文定位"}
            or re.fullmatch(r"依据：[\sS\d、,，–—\-]+", row.text.strip())
            else "engineering",
        )
        for index, row in enumerate(records, 1)
    ]
    return card


def role_facts(card, role):
    if role == "strategy-analysis":
        return [f for f in card.requirements if f.kind in {"R1", "R3", "R4"}] + card.scenarios
    if role == "strategy-capability":
        return [f for f in card.requirements if f.kind in {"R3", "R4"}] + [
            f for f in card.equipment if f.kind in {"measurement", "actuator", "interface"}
        ]
    return (
        [f for f in card.requirements if f.kind in {"R1", "R3", "R4"}]
        + card.scenarios
        + [f for f in card.equipment if f.kind in {"measurement", "actuator", "interface"}]
    )
