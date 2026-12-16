"""Parse the four actual deliverables; never substitute hidden JSON sidecars."""

import hashlib
import io
import json
import math
import re
from pathlib import Path

from docx import Document
from openpyxl import load_workbook
from pypdf import PdfReader

from packages.adapters.hardware_input import REF, TAG, read_hardware_strategy
from packages.adapters.office_worker import checked_archive
from packages.adapters.strategy_input import read_strategy_card
from packages.contracts.detail import (
    DetailCase,
    DetailFact,
    DetailFinding,
    DetailInput,
    DetailSignal,
)
from packages.domain.core import DomainError
from packages.workpal import configuration

REQUIRED_KINDS = {"card", "strategy", "io"}


def unified_workbook(workbook):
    return any(
        rows and {"模块号", "通道容量"} <= rows[0].keys() for rows in workbook["tables"].values()
    ) and any(
        rows and {"Tag", "方向", "接入方式"} <= rows[0].keys()
        for rows in workbook["tables"].values()
    )


def finding(key, text, refs, action="补充依据并重新设计。", severity="major"):
    return DetailFinding(id=key, severity=severity, description=text, refs=refs, next_action=action)


def references(value):
    return list(
        dict.fromkeys([*REF.findall(value), *re.findall(r"SC-[A-Z0-9]+(?:-[A-Z0-9]+)*", value)])
    )


def finite_number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (ValueError, TypeError):
        return None


def parse_source(content, name, kind):
    suffix = Path(name).suffix.lower()
    if not content or len(content) > configuration()["uploads"]["file_bytes"]:
        raise DomainError("DETAIL_FILE_BUDGET", "资料为空或超过配置大小。", 422)
    if kind in {"card", "strategy"}:
        if suffix != ".docx":
            raise DomainError("VALIDATION_ERROR", "需求卡和控制策略须使用Word文件。", 422)
        import tempfile

        with tempfile.TemporaryDirectory(prefix="detail-input-") as folder:
            path = Path(folder) / "input.docx"
            path.write_bytes(content)
            parsed = (
                read_strategy_card(path, name)
                if kind == "card"
                else read_hardware_strategy(path, name)
            )
        return parsed.model_dump(mode="json")
    if kind == "io":
        if suffix != ".xlsx":
            raise DomainError("VALIDATION_ERROR", "请上传第三阶段I/O分配表Excel。", 422)
        checked_archive(io.BytesIO(content))
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        tables = {}
        cells = 0
        try:
            for sheet in book:
                if sheet.max_row > 10000 or sheet.max_column > 100:
                    raise DomainError("DETAIL_INPUT_BUDGET", "表格超过读取范围。", 422)
                rows = sheet.iter_rows(values_only=True)
                header = [str(v or "").strip() for v in next(rows, ())]
                if not any(header):
                    continue
                if len(header) != len(set(header)):
                    raise DomainError("DETAIL_AMBIGUOUS_TABLE", "Excel表头重复，请明确列名。", 422)
                records = []
                for index, row in enumerate(rows, 2):
                    cells += len(row)
                    if cells > 250000:
                        raise DomainError("DETAIL_INPUT_BUDGET", "Excel有效单元格过多。", 422)
                    if not any(v is not None for v in row):
                        continue
                    records.append(
                        {
                            "_row": str(index),
                            **{k: str(v if v is not None else "") for k, v in zip(header, row)},
                        }
                    )
                tables[sheet.title] = records
        finally:
            book.close()
        if not any(rows and "Tag" in rows[0] for rows in tables.values()):
            raise DomainError("DETAIL_IO_UNREADABLE", "未识别I/O表的Tag列。", 422)
        return {"tables": tables}
    if kind in {"diagram", "regulations"}:
        if kind == "diagram" and suffix == ".xlsx":
            parsed = parse_source(content, name, "io")
            required = {"05_模块配置汇总", "06_机柜分支槽位", "10_供电冗余及容量"}
            if not required.issubset(parsed["tables"]):
                raise DomainError(
                    "DETAIL_IO_UNREADABLE", "该Excel未包含第三阶段统一硬件配置表。", 422
                )
            pages = [
                {
                    "page": i,
                    "text": title
                    + "\n"
                    + "\n".join(
                        "；".join(f"{k}={v}" for k, v in row.items())
                        for row in parsed["tables"][title]
                    ),
                }
                for i, title in enumerate(
                    sorted(required | ({"15_硬件BOM"} & set(parsed["tables"]))), 1
                )
            ]
        elif suffix == ".pdf":
            reader = PdfReader(io.BytesIO(content))
            if reader.is_encrypted or len(reader.pages) > 100:
                raise DomainError("DETAIL_PDF_UNREADABLE", "PDF加密或超过100页。", 422)
            pages = [
                {"page": i, "text": p.extract_text() or ""} for i, p in enumerate(reader.pages, 1)
            ]
        elif kind == "regulations" and suffix in {".md", ".txt"}:
            pages = [{"page": 1, "text": content.decode("utf-8-sig")}]
        elif kind == "regulations" and suffix == ".docx":
            checked_archive(io.BytesIO(content))
            document = Document(io.BytesIO(content))
            pages = [
                {
                    "page": 1,
                    "text": "\n".join(
                        [p.text for p in document.paragraphs]
                        + [
                            " | ".join(c.text for c in r.cells)
                            for t in document.tables
                            for r in t.rows
                        ]
                    ),
                }
            ]
        else:
            raise DomainError(
                "VALIDATION_ERROR",
                "配置图使用PDF或第三阶段统一Excel；规程支持Word、PDF、Markdown或文本。",
                422,
            )
        if sum(len(p["text"]) for p in pages) > 200000:
            raise DomainError("DETAIL_INPUT_BUDGET", "文档文字过多，请明确系统设计范围。", 422)
        if not any(p["text"].strip() for p in pages):
            raise DomainError(
                "DETAIL_PDF_UNREADABLE",
                "未识别图纸文字，请提供带文字的第三阶段PDF及配套I/O表。",
                422,
            )
        return {"pages": pages}
    raise DomainError("VALIDATION_ERROR", "资料类型无效。", 422)


def build_input(sources, parsed):
    card, strategy, workbook = (parsed[k] for k in ("card", "strategy", "io"))
    diagram = parsed.get("diagram", {"pages": []})
    requirements = [
        DetailFact(
            id=f["id"],
            kind=f["kind"],
            title=f["title"],
            text=f["text"],
            fields=f["fields"],
            locator=f["locator"],
        )
        for f in card["requirements"]
    ]
    scenarios = [
        DetailFact(
            id=f["id"],
            kind="scenario",
            title=f["title"],
            text=f["text"],
            fields=f["fields"],
            locator=f["locator"],
        )
        for f in card["scenarios"]
    ]
    strategy_facts = []
    section_fields, section_refs = {}, {}
    trace_fields, protections = {}, []
    for f in strategy["facts"]:
        fields = json.loads(f["text"]) if f["id"].startswith("T") else {}
        fact = DetailFact(
            id="ST:" + f["id"],
            kind="strategy",
            title=f["section"],
            text=f["text"],
            fields=fields,
            locator=f["locator"],
        )
        strategy_facts.append(fact)
        section_fields.setdefault(f["section"], {}).update(
            {fields["字段"]: fields["定义"]} if "字段" in fields and "定义" in fields else {}
        )
        section_refs.setdefault(f["section"], []).append(fact.id)
        if "原需求编号" in fields:
            trace_fields[fields["原需求编号"]] = (fact.id, fields)
        if "保护编号 / 事件" in fields:
            protections.append((fact, fields))
    tables = workbook["tables"]
    signals, hardware_requirements, assumptions, checks = [], [], [], []
    for sheet, rows in tables.items():
        for row in rows:
            locator = f"{sheet}!行{row['_row']}"
            ref = "HW:" + locator
            if "Tag" in row and "方向" in row:
                key = row.get("信号ID", "") or "S" + str(len(signals) + 1)
                signals.append(
                    DetailSignal(
                        id=key,
                        tag=row["Tag"],
                        direction=row["方向"] if row["方向"] in {"input", "output"} else "unknown",
                        io_type=row.get("接入方式", row.get("类型", "unknown")),
                        object=row.get("对象", ""),
                        domain=row.get("隔离域", ""),
                        address=row.get("物理位置地址", row.get("物理地址", "")),
                        period_ms=finite_number(row.get("周期ms")),
                        fail_action=row.get("故障动作", ""),
                        polarity=row.get("输出极性", ""),
                        refs=[ref, *references(row.get("上游引用", ""))],
                        fields=row,
                    )
                )
            if sheet in {
                "设计依据与假设",
                "下一阶段约定",
                "校核与后续验证",
                "精度预算",
                "供电与尺寸预算",
                "机柜配置",
            } or re.match(
                r"^(?:00_设计说明|05_模块配置|06_机柜|08_规格|09_通信|10_供电|11_待核实|12_独立审查|15_硬件BOM)",
                sheet,
            ):
                key = row.get("编号") or ref
                fact = DetailFact(
                    id=key,
                    kind="hardware",
                    title=row.get("主题", row.get("条目", row.get("事项", sheet))),
                    text="；".join(f"{k}={v}" for k, v in row.items() if not k.startswith("_")),
                    fields=row,
                    locator=locator,
                )
                hardware_requirements.append(fact)
                if sheet == "设计依据与假设":
                    assumptions.append(fact)
    tags = [s.tag for s in signals]
    if len(tags) != len(set(tags)) or len({s.id for s in signals}) != len(signals):
        raise DomainError("DETAIL_DUPLICATE_TAG", "I/O表存在重复Tag或信号编号。", 422)
    upper_signals = {s["tag"] for s in strategy["signals"]}
    missing = sorted(upper_signals - set(tags))
    if missing:
        checks.append(
            finding(
                "IO-MISSING-UPSTREAM",
                f"I/O表缺少{len(missing)}个上游信号：" + "、".join(missing[:20]),
                ["SOURCE:io", "SOURCE:strategy"],
            )
        )
    for sheet, rows in tables.items():
        if sheet == "版本说明":
            for row in rows:
                if row.get("项目") == "输入SHA256" and row.get("值") != next(
                    s.sha256 for s in sources if s.kind == "strategy"
                ):
                    checks.append(
                        finding(
                            "UPSTREAM-VERSION-MISMATCH",
                            "I/O表登记的策略SHA256与本次Word不一致。",
                            ["SOURCE:io", "SOURCE:strategy"],
                        )
                    )
    diagram_text = "\n".join(p["text"] for p in diagram["pages"])
    cabinet_ids = {r["机柜"] for rows in tables.values() for r in rows if r.get("机柜")}
    missing_cabinets = sorted(cabinet_ids - set(re.findall(r"CAB-[A-Za-z0-9_-]+", diagram_text)))
    if missing_cabinets and diagram["pages"] and not unified_workbook(workbook):
        checks.append(
            finding(
                "DIAGRAM-CABINET-MISMATCH",
                "图纸未识别到表中机柜：" + "、".join(missing_cabinets),
                ["SOURCE:diagram", "SOURCE:io"],
            )
        )
    if assumptions:
        checks.append(
            finding(
                "INHERITED-ASSUMPTIONS",
                f"继承{len(assumptions)}项硬件设计假设，厂家适配及现场验证仍待执行。",
                [f.id for f in assumptions],
                "按原假设逐项核定并执行验证。",
            )
        )
    signal_by_tag = {s.tag: s for s in signals}
    actuator_tags = {}
    for s in strategy["signals"]:
        if s["direction"] == "output":
            for ref in s["refs"]:
                if ref.startswith("AC-"):
                    actuator_tags.setdefault(ref, []).append(s["tag"])

    def targets(refs, text):
        return list(
            dict.fromkeys(
                [
                    signal_by_tag[t].id
                    for t in TAG.findall(text)
                    if t in signal_by_tag and signal_by_tag[t].direction == "output"
                ]
                + [
                    signal_by_tag[t].id
                    for ref in refs
                    for t in actuator_tags.get(ref, [])
                    if t in signal_by_tag
                ]
            )
        )

    cases = []
    for f in scenarios:
        section = next((k for k in section_fields if k.startswith(f.id + " ")), None)
        fields = {**f.fields, **(section_fields[section] if section else {})}
        relevant = [
            r.id
            for r in requirements
            if f.id in references(r.text + json.dumps(r.fields, ensure_ascii=False))
        ]
        text = json.dumps(fields, ensure_ascii=False)
        refs = [f.id, *(section_refs.get(section, []) if section else [])]
        cases.append(
            DetailCase(
                id="UC:" + f.id,
                kind="operation",
                title=f.title,
                scenario_ids=[f.id],
                requirement_ids=relevant,
                entry=fields.get("进入条件", ""),
                logic=fields.get("响应策略", fields.get("控制目标", "")),
                outputs=fields.get("控制目标", ""),
                exit=fields.get("退出条件", ""),
                recovery=fields.get("恢复路径", ""),
                targets=targets(references(text), text),
                refs=refs,
            )
        )
    for fact, fields in protections:
        key = references(fields["保护编号 / 事件"])[0]
        text = json.dumps(fields, ensure_ascii=False)
        cases.append(
            DetailCase(
                id="UC:" + key,
                kind="protection",
                title=fields["保护编号 / 事件"],
                requirement_ids=[key],
                entry=fields.get("触发与延时", ""),
                logic=fields.get("动作", ""),
                outputs=fields.get("动作", ""),
                exit=fields.get("复归", ""),
                recovery=fields.get("复归", ""),
                targets=targets(references(text), text),
                refs=[fact.id, key],
            )
        )
    changed_refs = []
    for r in requirements:
        if r.kind == "R4" and not any(
            r.id in c.requirement_ids for c in cases if c.kind == "protection"
        ):
            fields = r.fields
            cases.append(
                DetailCase(
                    id="UC:" + r.id,
                    kind="protection",
                    title=r.title,
                    requirement_ids=[r.id],
                    entry=fields.get("触发条件", ""),
                    logic=r.text,
                    outputs=fields.get("保护动作", ""),
                    exit=fields.get("复归条件", ""),
                    recovery=fields.get("复归条件", ""),
                    targets=targets(
                        references(r.text + json.dumps(fields, ensure_ascii=False)), r.text
                    ),
                    refs=[r.id],
                )
            )
    # Retain per-ID source bindings instead of asking the model to copy 116 rows.
    for r in requirements:
        if r.id in trace_fields:
            ref, fields = trace_fields[r.id]
            links = references(fields.get("明确关联 / 类型", ""))
            for c in cases:
                if set(c.scenario_ids) & set(links) and r.id not in c.requirement_ids:
                    c.requirement_ids.append(r.id)
            if r.text and r.text not in fields.get("对象与要求", ""):
                changed_refs.extend([r.id, ref])
    if changed_refs:
        checks.append(
            finding(
                "SOURCE-DIFFERENCES",
                f"{len(changed_refs) // 2}条需求的原卡文字与策略追溯存在命名或内容差异，须核对变更依据；原卡中的模拟实测表述不作为本次验证证据。",
                changed_refs,
            )
        )
    regulations = [
        DetailFact(
            id=f"REG:{index}",
            kind="regulations",
            title="补充规程",
            text=p["text"],
            locator=f"补充资料第{p['page']}页",
        )
        for index, p in enumerate(parsed.get("regulations", {}).get("pages", []), 1)
    ]
    frozen = json.dumps(
        [s.model_dump() for s in sources], ensure_ascii=False, sort_keys=True
    ).encode()
    return DetailInput(
        sources=sources,
        requirements=requirements,
        scenarios=scenarios,
        hardware_requirements=hardware_requirements,
        strategy_facts=strategy_facts,
        signals=signals,
        cases=cases,
        assumptions=assumptions,
        regulations=regulations,
        diagram_text=diagram_text,
        workbook_tables=tables,
        findings=checks,
        sha256=hashlib.sha256(frozen).hexdigest(),
    )
