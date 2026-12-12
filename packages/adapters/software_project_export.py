"""Derive handoff documentation and matrices from the delivered source version."""

import csv
from collections import Counter

from docx import Document
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from packages.adapters.hardware_document import safe_cell

STATUS = {
    "implemented": "有实现，待工程验证",
    "partial": "部分实现",
    "review_open": "审查待处理",
    "blocked": "受阻",
    "index_only": "仅索引",
}


def rows(result):
    indexed = {
        item["id"]: item
        for key in ("work", "index_only")
        for item in result.contract["design"][key]
    }
    records = []
    for item in result.trace:
        key = item["design_id"]
        evidence = indexed[key]
        records.append(
            [
                key,
                evidence["title"],
                STATUS[item["status"]],
                "、".join(item["paths"]),
                item.get("line", 0) or "",
                item.get("review", "待审查"),
                "、".join(evidence["evidence_ids"]),
                item.get("explanation", ""),
                item.get("stimulus", ""),
                item.get("expected", ""),
                "待执行",
            ]
        )
    return records


def export_project(result, directory):
    contract = result.contract
    interfaces = contract["interface_catalog"]
    work = rows(result)
    stats = Counter(item["status"] for item in result.trace)
    counts = "、".join(f"{STATUS[state]} {count} 项" for state, count in stats.items())
    groups = Counter((u["unit"]["domain"], u["unit"]["layer"]) for u in interfaces)
    ordered = sorted(groups)

    doc = Document()
    doc.add_heading(result.project + "控制软件交付说明", 0)
    doc.add_paragraph(f"输入 {contract['source_name']}，SHA-256 {contract['source_sha256']}。")
    doc.add_paragraph(f"候选源码 SHA-256 {result.source_sha256}。{result.review.summary}")
    doc.add_heading("源码组织与职责域", level=1)
    doc.add_paragraph(contract["architecture"]["summary"])
    for domain, layer in ordered:
        doc.add_paragraph(f"{domain} / {layer}，{groups[(domain, layer)]} 个模块。")
    doc.add_heading("功能块接口与集成说明", level=1)
    for entry in interfaces:
        unit = entry["unit"]
        doc.add_heading(f"{unit['title']} · {unit['name']}", level=2)
        doc.add_paragraph(unit["responsibility"])
        doc.add_paragraph(
            f"路径 {entry['path']}。工作项 {'、'.join(unit['work_ids'])}。源码审查 {entry['review']}。"
        )
        doc.add_paragraph(entry["handoff"])
        ports = doc.add_table(rows=1, cols=5)
        ports.style = "Light Shading Accent 1"
        for cell, title in zip(
            ports.rows[0].cells, ("端口", "方向", "类型与单位", "含义", "原文编号")
        ):
            cell.text = title
        for port in entry["ports"]:
            for cell, value in zip(
                ports.add_row().cells,
                (
                    port["name"],
                    port["direction"],
                    f"{port['type']} {port['unit']}",
                    port["meaning"],
                    port["evidence_id"],
                ),
            ):
                cell.text = value
    doc.add_heading("任务入口、跨模块接线与现场接口", level=1)
    doc.add_paragraph(
        "70_Tasks 按功能层提供离线任务入口。各实例通过独立输入变量接受快照，输出捕获到实例独立变量。目标任务周期、部署域、跨模块数据连接、输出许可、设备映射和厂商适配待工程落实。"
    )
    doc.add_heading("覆盖、验证计划与待办", level=1)
    doc.add_paragraph(counts + "。接口工作簿逐项列出负责模块、代码行、审查状态及验证刺激与预期。")
    for finding in result.findings:
        doc.add_paragraph(
            f"{finding.id} [{finding.severity}] {finding.description}。{finding.suggestion}",
            style="List Bullet",
        )
    for revision in contract.get("repair_history", []):
        doc.add_paragraph(f"{revision['module']} · {revision['detail']}", style="List Bullet")
    doc.add_paragraph(
        "当前状态为离线源码候选。目标平台编译、人工审查、闭环动态验证及现场验收待执行。"
    )
    doc.save(directory / "控制软件交付说明.docx")

    book = Workbook()
    book.remove(book.active)

    def sheet(name, columns, records):
        page = book.create_sheet(name)
        page.append(columns)
        for record in records:
            page.append([safe_cell(value) if isinstance(value, str) else value for value in record])
        page.freeze_panes = "B2"
        page.auto_filter.ref = page.dimensions
        for cell in page[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1B544B")
        for index, _ in enumerate(columns, 1):
            page.column_dimensions[get_column_letter(index)].width = 26 if index < 4 else 36
        for row in page.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)

    sheet(
        "模块与集成",
        ["职责域", "模块", "层级", "源码位置", "职责", "集成条件", "审查", "模块源码哈希"],
        (
            [
                e["unit"]["domain"],
                e["unit"]["name"],
                e["unit"]["layer"],
                e["path"],
                e["unit"]["responsibility"],
                e["handoff"],
                e["review"],
                e["source_sha256"],
            ]
            for e in interfaces
        ),
    )
    sheet(
        "软件接口",
        ["模块", "端口", "方向", "IEC类型", "单位", "说明", "原文编号"],
        (
            [
                e["unit"]["name"],
                p["name"],
                p["direction"],
                p["type"],
                p["unit"],
                p["meaning"],
                p["evidence_id"],
            ]
            for e in interfaces
            for p in e["ports"]
        ),
    )
    columns = [
        "工作项",
        "设计对象",
        "实现状态",
        "源码",
        "行",
        "审查",
        "原文编号",
        "实现与缺口",
        "刺激",
        "预期结果",
        "执行状态",
    ]
    sheet("设计追溯与验证", columns, work)
    sheet(
        "原文索引",
        ["编号", "章节", "类型", "原文"],
        (
            [e["id"], e["section"], e["kind"], e["text"][:32767]]
            for e in contract["design"]["evidence"]
        ),
    )
    sheet(
        "问题清单",
        ["编号", "级别", "源码", "行", "问题", "修正条件"],
        (
            [f.id, f.severity, f.path, f.line_start or "", f.description, f.suggestion]
            for f in result.findings
        ),
    )
    if contract.get("repair_history"):
        sheet(
            "修订与复审",
            ["模块", "采用修订版", "处理结果", "初审结论", "复审结论"],
            (
                [
                    item["module"],
                    "是" if item["adopted"] else "否",
                    item["detail"],
                    item["initial_audit"]["verdict"],
                    (item["recheck"] or {}).get("verdict", "待处理"),
                ]
                for item in contract["repair_history"]
            ),
        )
    book.save(directory / "软件接口与闭环状态.xlsx")

    tests = directory / "tests"
    tests.mkdir(exist_ok=True)
    with (tests / "场景验证计划.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(
            [safe_cell(value) if isinstance(value, str) else value for value in row] for row in work
        )

    lines = [
        f"# {result.project}控制软件候选项目",
        "",
        result.review.summary,
        "",
        counts + "。",
        "",
        "## 文件导航",
        "",
        "- `src/` 按责任层和控制域组织单一候选版本。",
        "- `src/70_Tasks/` 离线任务入口和独立实例输入、输出捕获。",
        "- `控制软件交付说明.docx` 按模块说明职责、端口、集成条件和待处理问题。",
        "- `软件接口与闭环状态.xlsx` 包含模块、端口、用例到源码行的定位、原文和问题清单。",
        "- `tests/场景验证计划.csv` 验证刺激与预期，均待执行。",
        "",
        "## 模块",
        "",
    ]
    for entry in interfaces:
        unit = entry["unit"]
        lines.extend(
            [
                f"### {unit['title']}",
                "",
                f"`{entry['path']}`",
                "",
                unit["responsibility"],
                "",
                entry["handoff"],
                "",
            ]
        )
    lines.extend(
        [
            "## 验证与交接",
            "",
            "静态检查、模型审查、目标平台编译、调度验证与现场验收分别记录。",
            "目标平台任务周期、硬件和跨模块数据接线待工程确认。",
            "",
        ]
    )
    (directory / "README.md").write_text("\n".join(lines), encoding="utf-8")
    return {"handoff": "控制软件交付说明.docx", "interfaces": "软件接口与闭环状态.xlsx"}
