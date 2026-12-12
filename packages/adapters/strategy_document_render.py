"""Continuous strategy Word and diagrams, generated from the same reviewed content."""

import os
from collections import OrderedDict
from pathlib import Path
from uuid import uuid4

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from packages.adapters.requirements_document import compact_ids
from packages.adapters.strategy_document import png_graph, svg_graph
from packages.adapters.strategy_graph_layout import layout

DECISIONS = {
    "derived_design": "本方案推导",
    "candidate": "候选，需责任方确认",
    "input_conflict": "原需求冲突",
    "input_required": "设计输入需补齐",
}


def diagram_graph(diagram):
    return layout(diagram)


def add_table(doc, columns, rows):
    grid = doc.add_table(rows=1, cols=len(columns))
    grid.style = "Table Grid"
    for cell, title in zip(grid.rows[0].cells, columns):
        cell.text = title
        for run in cell.paragraphs[0].runs:
            run.bold = True
    repeat = OxmlElement("w:tblHeader")
    grid.rows[0]._tr.get_or_add_trPr().append(repeat)
    for row in rows:
        for cell, value in zip(grid.add_row().cells, row):
            cell.text = str(value)
    for row in grid.rows:
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.space_after = Pt(3)
                for run in paragraph.runs:
                    run.font.size = Pt(8.5 if len(columns) > 5 else 9)
    doc.add_paragraph().paragraph_format.space_after = Pt(1)
    return grid


def render_document_strategy(result, destination):
    content = result.document
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.top_margin = section.bottom_margin = Cm(1.8)
    section.left_margin = section.right_margin = Cm(1.7)
    for name, size in [
        ("Normal", 10),
        ("Title", 24),
        ("Heading 1", 16),
        ("Heading 2", 13),
        ("Heading 3", 11),
    ]:
        style = doc.styles[name]
        style.font.name, style.font.size = "Microsoft YaHei", Pt(size)
        style.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "微软雅黑")
        if name.startswith("Heading"):
            style.font.color.rgb = RGBColor.from_string("244B3F")
    doc.styles["Normal"].paragraph_format.space_after = Pt(5)
    doc.styles["Normal"].paragraph_format.line_spacing = 1.12
    title = content.title
    if "控制策略" not in title or any(
        word in title.lower() for word in ("harness", "章节规划", "智能体")
    ):
        title = result.project + "控制策略方案"
    doc.add_paragraph(title, "Title")
    doc.add_paragraph("逻辑架构与功能设计 · 方案评审稿")
    doc.add_heading("文件说明与方案结论", 1)
    doc.add_paragraph(content.scope)
    doc.add_paragraph(content.summary)
    for principle in content.design_principles:
        doc.add_paragraph(principle)
    doc.add_heading("目录", 1)
    for n, chapter in enumerate(content.sections, 1):
        doc.add_paragraph(f"{n}. {chapter.title}")
    doc.add_page_break()
    diagrams, bookmark = {}, 0
    for n, chapter in enumerate(content.sections, 1):
        doc.add_heading(f"{n}. {chapter.title}", 1)
        sub, nested = 0, 0
        for i, block in enumerate(chapter.blocks):
            if block.heading:
                if block.level == 2:
                    sub, nested = sub + 1, 0
                    prefix = f"{n}.{sub}"
                else:
                    sub, nested = max(sub, 1), nested + 1
                    prefix = f"{n}.{sub}.{nested}"
                anchor = doc.add_heading(f"{prefix} {block.heading}", block.level)
            else:
                anchor = doc.add_paragraph()
                anchor.paragraph_format.space_after = Pt(0)
            bookmark += 1
            start, end = OxmlElement("w:bookmarkStart"), OxmlElement("w:bookmarkEnd")
            start.set(qn("w:id"), str(bookmark))
            start.set(qn("w:name"), f"STRAT_{block.entity_kind or 'text'}_{chapter.key}_B{i:03}")
            end.set(qn("w:id"), str(bookmark))
            anchor._p.append(start)
            anchor._p.append(end)
            for text in block.text.splitlines():
                if text.strip():
                    doc.add_paragraph(text.strip())
            if block.kind == "table":
                add_table(doc, block.columns, block.rows)
        for i, diagram in enumerate(chapter.diagrams, 1):
            key = f"diagram-{chapter.key}-{i}"
            graph = diagram_graph(diagram)
            png_graph(graph, destination.parent / (key + ".png"))
            (destination.parent / (key + ".svg")).write_text(svg_graph(graph))
            diagrams[key] = key + ".svg"
            doc.add_heading(diagram.title, 2)
            doc.add_paragraph(diagram.scope)
            doc.add_picture(str(destination.parent / (key + ".png")), width=Cm(17.4))
            labels = {node.id: node.label for node in diagram.nodes}
            add_table(
                doc,
                ["图中连线", "起点 → 终点", "信号 / 转换条件"],
                [
                    (f"E{j}", labels[edge.source] + " → " + labels[edge.target], edge.label)
                    for j, edge in enumerate(diagram.edges, 1)
                ],
            )
        cited = {i for block in chapter.blocks for i in block.source_ids}
        p = doc.add_paragraph("原需求定位：" + compact_ids(cited))
        for run in p.runs:
            run.font.size, run.font.color.rgb = Pt(8), RGBColor.from_string("68756C")
    decisions = [
        (f"D-{chapter.key}-{i}", decision)
        for chapter in content.sections
        for i, decision in enumerate(chapter.decisions, 1)
    ]
    doc.add_heading("附录 A 设计推导、候选条件与修订追踪", 1)
    if content.decision_register:
        add_table(
            doc,
            ["编号 / 状态", "设计内容", "影响与后续处理"],
            [
                (
                    item.id + "\n" + DECISIONS[item.status],
                    item.title + "\n" + item.resolution,
                    item.next_action,
                )
                for item in content.decision_register
            ],
        )
    elif decisions:
        add_table(
            doc,
            ["编号 / 状态", "设计内容", "理由 / 影响与后续处理"],
            [
                (
                    key + "\n" + DECISIONS[item.status],
                    item.title + "\n" + item.proposal,
                    item.rationale + "\n" + item.impact,
                )
                for key, item in decisions
            ],
        )
    else:
        doc.add_paragraph("本版未单独登记新增设计假设；适用边界及后续验证要求见正文。")
    doc.add_heading("附录 B 内容核对与原文追溯", 1)
    doc.add_paragraph(content.review_summary)
    doc.add_paragraph(
        "本阶段核对控制策略的内容与关联；动态性能、详细设计与项目批准分别按正文要求执行。"
    )
    for finding in content.findings:
        doc.add_paragraph(
            f"{finding.chapter_key} / {finding.severity}：{finding.reason}\n"
            + "建议："
            + finding.suggestion
        )
    grouped = OrderedDict()
    for source in content.sources:
        if source.context == "engineering":
            grouped.setdefault((source.file, source.locator.split("；")[0]), []).append(source.id)
    add_table(
        doc,
        ["原文位置", "资料", "章节定位"],
        [(compact_ids(numbers), file, heading) for (file, heading), numbers in grouped.items()],
    )
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    footer.add_run("第 ")
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)
    footer.add_run(" 页")
    temporary = destination.with_name(destination.name + "." + str(uuid4()) + ".tmp")
    try:
        doc.save(temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return diagrams
