"""Editable, continuous system requirements, without legacy per-item forms."""

import hashlib
import os
from collections import OrderedDict
from pathlib import Path
from uuid import uuid4

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor


def compact_ids(values):
    numbers = sorted(set(values))
    ranges, start, previous = [], None, None
    for n in [*numbers, None]:
        if start is not None and (n is None or n != previous + 1):
            ranges.append(f"S{start}" if start == previous else f"S{start}–S{previous}")
            start = None
        if n is not None:
            if start is None:
                start = n
            previous = n
    return "、".join(ranges)


def render_document(result, destination):
    from packages.adapters.requirements_document_names import document_scope, document_title

    content = result.document
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.top_margin = section.bottom_margin = Cm(2)
    section.left_margin = section.right_margin = Cm(1.8)
    for name, size in [
        ("Normal", 10.5),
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
    normal = doc.styles["Normal"].paragraph_format
    normal.space_after, normal.line_spacing = Pt(5), 1.15
    doc.add_paragraph(document_title(content.title, result.module.module_name), "Title")
    doc.add_paragraph("测控需求说明书")
    doc.add_paragraph(f"项目：{result.module.module_name}\n编制日期：{result.module.analysis_date}")
    doc.add_paragraph(
        "状态：" + ("待复核" if result.audit.verdict == "fail" else "内容核对完成，待工程复核")
    )
    doc.add_heading("文件说明", 1)
    doc.add_paragraph(document_scope(content.scope))
    doc.add_paragraph(
        "本文件根据所列项目资料形成。资料中的项目模型参数、参考设计与实际机组批准设计按其原有适用范围使用；待定设计输入和待执行验证应在后续设计与验证中确认。"
    )
    doc.add_heading("目录", 1)
    for n, chapter in enumerate(content.sections, 1):
        doc.add_paragraph(f"{n}. {chapter.title}")
    doc.add_page_break()
    from packages.contracts.requirements_document import TOPIC_CATEGORIES

    bookmark_id = 0
    for n, chapter in enumerate(content.sections, 1):
        doc.add_heading(f"{n}. {chapter.title}", 1)
        heading_number = 0
        subheading_number = 0
        for block_number, block in enumerate(chapter.blocks, 1):
            if block.heading:
                if block.level == 2:
                    heading_number += 1
                    subheading_number = 0
                    prefix = f"{n}.{heading_number}"
                else:
                    heading_number = max(1, heading_number)
                    subheading_number += 1
                    prefix = f"{n}.{heading_number}.{subheading_number}"
                anchor = doc.add_heading(f"{prefix} {block.heading}", block.level)
            else:
                anchor = doc.add_paragraph()
                anchor.paragraph_format.space_after = Pt(0)
            # Native Word bookmarks identify a block without adding visible ID
            # boilerplate. Consumers still read the edited paragraphs and cells.
            bookmark_id += 1
            start = OxmlElement("w:bookmarkStart")
            start.set(qn("w:id"), str(bookmark_id))
            start.set(
                qn("w:name"),
                f"REQ_{TOPIC_CATEGORIES[chapter.topic]}_{chapter.key}_B{block_number:03}_{block.entity_kind or 'text'}",
            )
            end = OxmlElement("w:bookmarkEnd")
            end.set(qn("w:id"), str(bookmark_id))
            anchor._p.append(start)
            anchor._p.append(end)
            if block.kind == "prose":
                for text in block.text.splitlines():
                    if text.strip():
                        doc.add_paragraph(text.strip())
            else:
                for text in block.text.splitlines():
                    if text.strip():
                        doc.add_paragraph(text.strip())
                table = doc.add_table(rows=1, cols=len(block.columns))
                table.style = "Table Grid"
                for cell, text in zip(table.rows[0].cells, block.columns):
                    cell.text = text
                    for run in cell.paragraphs[0].runs:
                        run.bold = True
                header = OxmlElement("w:tblHeader")
                table.rows[0]._tr.get_or_add_trPr().append(header)
                for row in block.rows:
                    for cell, text in zip(table.add_row().cells, row):
                        cell.text = text
                for row in table.rows:
                    for cell in row.cells:
                        for paragraph in cell.paragraphs:
                            paragraph.paragraph_format.space_after = Pt(3)
                            for run in paragraph.runs:
                                run.font.size = Pt(8.5 if len(block.columns) > 5 else 9)
            p = doc.add_paragraph("依据：" + compact_ids(block.source_ids))
            p.paragraph_format.space_after = Pt(6)
            for run in p.runs:
                run.font.size, run.font.color.rgb = Pt(8), RGBColor.from_string("68756C")
    doc.add_heading("附录 A 资料与原文定位", 1)
    evidence = {e.evidence_id: e for e in result.evidence_records}
    grouped = OrderedDict()
    for number, identifier in content.source_index.items():
        item = evidence[identifier]
        heading = (
            item.locator.split("；")[0] if item.locator_type == "docx_heading" else item.locator
        )
        key = (item.source_file, heading)
        grouped.setdefault(key, []).append(int(number))
    table = doc.add_table(rows=1, cols=3)
    table.style = "Table Grid"
    for cell, text in zip(table.rows[0].cells, ["原文编号", "资料", "定位"]):
        cell.text = text
    for (file, locator), numbers in grouped.items():
        for cell, text in zip(table.add_row().cells, [compact_ids(numbers), file, locator]):
            cell.text = text
    doc.add_heading("附录 B 内容核对与待确认事项", 1)
    doc.add_paragraph(content.review_summary)
    doc.add_paragraph(
        "已按独立核对意见对有关章节进行定向修订。以下保留原始意见，便于工程人员确认修订效果；自动核对与修订不代表工程批准或现场验证完成。"
    )
    for item in result.issues:
        if item.status in {"open", "unresolved"}:
            doc.add_paragraph(f"{item.id}：{item.description}\n建议：{item.next_action}")
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    footer.add_run("第 ")
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)
    footer.add_run(" 页")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + "." + str(uuid4()) + ".tmp")
    try:
        doc.save(temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return hashlib.sha256(destination.read_bytes()).hexdigest()
