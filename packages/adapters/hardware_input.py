"""Read actual Word tables and explicit physical-input spreadsheets, without sidecars."""

import hashlib
import io
import json
import re
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from openpyxl import Workbook, load_workbook

from packages.adapters.office_worker import checked_archive
from packages.contracts.hardware import (
    HardwareCatalogItem,
    HardwareFact,
    HardwareInput,
    HardwareSignal,
    PhysicalInterface,
)
from packages.domain.core import DomainError

REF = re.compile(r"(?:R[1-5]-[A-Z]+-\d+|SC-OP-\d+|CL\d+|MS-\d+|AC-\d+|EQ-\d+)")
TAG = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+")


def read_hardware_strategy(path, name=None):
    checked_archive(path)
    doc = Document(path)
    facts, signals, lineage = [], {}, []
    section, table_index = "正文", 0
    semantic = ""
    native = False
    for block_index, block in enumerate(doc.iter_inner_content(), 1):
        if isinstance(block, Paragraph):
            marker = next(
                (
                    re.fullmatch(r"STRAT_(\w+)_(C\d+)_B\d+", b.get(qn("w:name"), ""))
                    for b in block._p.iter(qn("w:bookmarkStart"))
                    if b.get(qn("w:name"), "").startswith("STRAT_")
                ),
                None,
            )
            if marker:
                semantic, native = marker[1], True
            elif block.style and block.style.name.startswith("Heading"):
                semantic = ""
            text = block.text.strip()
            if not text:
                continue
            if block.style and block.style.name.startswith("Heading"):
                section = text
            elif re.match(r"^\d+(?:\.\d+)*[.、 ]\s*\S", text) and len(text) < 100:
                section = text
            # Preserve all actual paragraphs, including input contracts and notes.
            facts.append(
                HardwareFact(
                    id=f"P{block_index}",
                    section=section,
                    text=text,
                    locator=f"正文块 {block_index}",
                )
            )
            continue
        table_index += 1
        rows = [[c.text.strip() for c in r.cells] for r in block.rows]
        if not rows:
            continue
        headers = rows[0]
        if len(headers) != len(set(headers)):
            raise DomainError(
                "HARDWARE_AMBIGUOUS_TABLE", f"表{table_index}存在重复表头，请明确列名后上传。", 422
            )
        for row_index, cells in enumerate(rows[1:], 2):
            fact_id = f"T{table_index}R{row_index}"
            text = json.dumps(dict(zip(headers, cells)), ensure_ascii=False, separators=(",", ":"))
            facts.append(
                HardwareFact(
                    id=fact_id,
                    section=section,
                    text=text,
                    locator=f"表{table_index} 第{row_index}行",
                )
            )
            if headers[0] in {"追溯项", "来源"}:
                lineage.append("：".join(cells))
            if native and semantic in {"measurement", "actuator", "interface"}:
                # These are logical definitions, not allocated physical channels.
                # Read the user's current table, not an embedded JSON snapshot.
                key = f"LOGIC-T{table_index}R{row_index}"
                first = next((cell for cell in cells if cell), key)
                body = "；".join(f"{h}：{v}" for h, v in zip(headers, cells))
                if semantic == "actuator" and "被动" in body:
                    continue
                signals[key] = HardwareSignal(
                    id=f"S{len(signals) + 1:03}",
                    tag=key,
                    direction="unknown",
                    object=first[:160],
                    definition=body,
                    refs=[fact_id, *dict.fromkeys(REF.findall(body))],
                )
            if headers[0] == "Tag / 类别":
                tag = cells[0].split(" / ")[0].strip()
                if tag in signals:
                    raise DomainError("HARDWARE_DUPLICATE_TAG", f"采集Tag重复：{tag}", 422)
                signals[tag] = HardwareSignal(
                    id=f"S{len(signals) + 1:03}",
                    tag=tag,
                    direction="input",
                    object=cells[1],
                    definition="；".join(cells[2:]),
                    refs=[fact_id, *dict.fromkeys(REF.findall(cells[0]))],
                )
            elif headers[0] in {"设备对象 / 类型", "设备 / 类型"} and "可写输出" in headers:
                commands = TAG.findall(cells[headers.index("可写输出")])
                for tag in commands:
                    if tag in signals:
                        raise DomainError("HARDWARE_DUPLICATE_TAG", f"输入输出Tag重复：{tag}", 422)
                    signals[tag] = HardwareSignal(
                        id=f"S{len(signals) + 1:03}",
                        tag=tag,
                        direction="output",
                        object=cells[0],
                        definition=tag + "；" + cells[-1],
                        refs=[fact_id, *dict.fromkeys(REF.findall(cells[0]))],
                    )
    # Native second-stage Word: retain named measurement/actuator facts even
    # when it has no expanded appendix. Their electrical expansion remains pending.
    if not signals:
        for fact in facts:
            if not fact.id.startswith("T"):
                continue
            fields = json.loads(fact.text)
            first = next(iter(fields.values()), "")
            if first.startswith("R5-") and "原需求编号 / 类别" in fields:
                key = first.split(" / ")[0]
                signals[key] = HardwareSignal(
                    id=f"S{len(signals) + 1:03}",
                    tag=key,
                    direction="unknown",
                    definition=fields.get("功能要求及原卡条件", first),
                    refs=[fact.id, key],
                )
        for fact in facts:
            if fact.text.startswith(("测点 ", "执行机构 ", "接口 ")):
                key = fact.text.split("·")[0].strip()
                signals[key] = HardwareSignal(
                    id=f"S{len(signals) + 1:03}",
                    tag=key,
                    direction="unknown",
                    definition=fact.text,
                    refs=[fact.id],
                )
    content = "\n".join(f.text for f in facts)
    if not re.search(
        r"控制策略|控制逻辑|控制方案|顺序控制|调节|联锁|control\s+(?:strategy|logic)", content, re.I
    ) or (
        not signals
        and (len(content) < 300 or not re.search("测量|测点|信号|接口|执行机构", content))
    ):
        raise DomainError(
            "HARDWARE_STRATEGY_UNREADABLE",
            "未识别到控制策略及测点/命令清单，请上传第二阶段完整Word。",
            422,
        )
    if len(signals) > 2000 or sum(len(f.text) for f in facts) > 1_000_000:
        raise DomainError("HARDWARE_INPUT_BUDGET", "资料过大，请按控制子系统划分。", 422)
    return HardwareInput(
        name=name or path.name,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        facts=facts,
        signals=list(signals.values()),
        lineage=lineage,
    )


def role_context(card):
    """Include full relevant fields once; avoid repeated appendices and algorithm-only fields."""
    context = []
    for fact in card.facts:
        section = fact.section
        if any(
            s in section
            for s in ("附录", "需求追溯", "能力校核", "验证任务", "下一阶段", "性能指标逐项")
        ):
            continue
        if (
            section.startswith(("CL", "T0", "T1", "四、"))
            or "状态机与" in section
            or "控制策略方案" in section
        ):
            continue
        if fact.id.startswith("P"):
            if "下一阶段" in section or "系统边界" in section:
                context.append({"id": fact.id, "text": fact.text})
            continue
        fields = json.loads(fact.text)
        if list(fields) == ["字段", "定义"]:
            # Algorithms are already defined upstream. Full interface-related
            # fields, scenario actions and recovery are preserved verbatim.
            if fields["字段"] in {"低功率明确算法", "逻辑", "依据", "主状态", "响应策略"}:
                continue
        if "过渡" in section and list(fields) != ["字段", "定义"]:
            continue
        if "工况" in section and list(fields) == ["字段", "定义"]:
            if fields["字段"] not in {"进入条件", "控制目标", "动作设备", "退出条件", "恢复路径"}:
                continue
        context.append({"id": fact.id, "section": section, "fields": fields})
    return context


def compact_context(context):
    """Shared headers preserve every selected field without repeated JSON keys."""
    groups = {}
    paragraphs = []
    for row in context:
        if "fields" not in row:
            paragraphs.append(row)
            continue
        key = (row["section"], tuple(row["fields"]))
        groups.setdefault(key, []).append([row["id"], *row["fields"].values()])
    return {
        "tables": [
            {"section": k[0], "columns": ["id", *k[1]], "rows": v} for k, v in groups.items()
        ],
        "paragraphs": paragraphs,
    }


def parse_supplement(content, name, kind):
    schema = PhysicalInterface if kind == "interfaces" else HardwareCatalogItem
    try:
        if Path(name).suffix.lower() == ".json":
            rows = json.loads(content)
        elif Path(name).suffix.lower() == ".xlsx":
            checked_archive(io.BytesIO(content))
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
            sheet = book.active
            values = sheet.iter_rows(values_only=True)
            headers = next(values)
            rows = []
            for values_row in values:
                if not any(v is not None for v in values_row):
                    continue
                row = {str(k): v for k, v in zip(headers, values_row) if k and v is not None}
                if any(isinstance(v, str) and v.startswith("=") for v in row.values()):
                    raise ValueError("公式不能作为设计依据")
                for field in ("compatible_ids", "required_ids"):
                    if field in row and isinstance(row[field], str):
                        row[field] = json.loads(row[field])
                rows.append(row)
                if len(rows) > (2000 if kind == "interfaces" else 128):
                    raise ValueError("超过条目数量上限")
            book.close()
        else:
            raise ValueError("请上传XLSX或JSON")
        if not isinstance(rows, list) or len(rows) > (2000 if kind == "interfaces" else 128):
            raise ValueError("条目格式或数量不正确")
        parsed = [schema.model_validate(row) for row in rows]
        keys = [r.tag if kind == "interfaces" else r.id for r in parsed]
        if len(keys) != len(set(keys)):
            raise ValueError("存在重复位号或目录编号")
        return [r.model_dump(mode="json") for r in parsed]
    except Exception as error:
        raise DomainError(
            "HARDWARE_SUPPLEMENT_INVALID", "补充资料格式错误：" + str(error)[:300], 422
        ) from None


def template(kind, signals=None):
    schema = PhysicalInterface if kind == "interfaces" else HardwareCatalogItem
    book = Workbook()
    sheet = book.active
    sheet.title = "物理接口" if kind == "interfaces" else "硬件目录"
    sheet.append(list(schema.model_fields))
    if kind == "interfaces" and signals:
        for signal in signals:
            sheet.append([signal.tag, "unknown"])
    sheet.freeze_panes = "A2"
    notes = book.create_sheet("填写说明")
    notes.append(["字段", "填写说明"])
    notes.append(["依据", "按实际工艺提资或厂家资料填写，未知项留空；basis填写文件及条款/页码。"])
    descriptions = {
        "tag": "上游信号位号，必须与策略中的Tag一致",
        "io_type": "接入方式：AI / AO / DI / DO / communication / software / unknown",
        "signal": "信号制式，例如4-20mA、24VDC；按目录统一写法",
        "wiring": "接线方式，如2-wire、干接点或PNP，须与目录一致",
        "supply": "供电条件",
        "safety_class": "项目明确的安全等级",
        "isolation": "通道/组间隔离要求，与安全等级分别填写",
        "intrinsic_safety": "本安要求；无需时明确填写not-required",
        "domain": "必须物理分离的控制/保护/冗余分区，名称须一致",
        "field_terminal": "完整现场端子定义，含设备/接线箱及端子号",
        "accuracy": "精度及完整单位，例如0.1%FS",
        "resolution_bits": "分辨率位数，整数",
        "period_ms": "更新周期，单位毫秒",
        "fail_state": "输出失电/故障状态",
        "basis": "依据文件与条款或页码（必填）",
        "id": "硬件目录中的唯一编号",
        "name": "厂家型号或规格名称",
        "kind": "器件类别：controller / io / isolation / power / network / base / terminal",
        "family": "产品族",
        "channels": "I/O卡件通道数",
        "max_modules": "控制器允许的模块数量",
        "max_io": "控制器允许的通道总数",
        "watts": "器件设计功耗，单位W",
        "capacity_watts": "电源可用容量，单位W",
        "width_mm": "安装宽度，单位mm",
        "compatible_ids": '兼容目录编号的JSON数组，例如["CPU01","AI01"]',
        "required_ids": "必须配套器件的目录编号JSON数组",
    }
    for field in schema.model_fields:
        notes.append([field, descriptions.get(field, field)])
    notes.column_dimensions["A"].width = 24
    notes.column_dimensions["B"].width = 95
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
