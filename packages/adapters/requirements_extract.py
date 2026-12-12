"""Read-only extraction with physical locators; no OCR or model file access."""

import hashlib
import json
from pathlib import Path

from packages.adapters.office_files import ALLOWED
from packages.adapters.office_worker import checked_archive, document_text, table_cells
from packages.contracts.requirements import SourceExcerpt

FORMATS = (ALLOWED - {".zip", ".rar"}) | {".json", ".pptx"}


def extract_source(path, source_id, name, approval="unknown", role="design_source"):
    path = Path(path)
    suffix = path.suffix.lower()
    records, warnings = [], []

    def add(kind, locator, text):
        # Bound records, not documents: retain every character and locator.
        for offset in range(0, len(text), 1500):
            block = text[offset : offset + 1500]
            if block.strip():
                position = locator + (
                    f"；字符 {offset + 1}–{offset + len(block)}" if len(text) > 1500 else ""
                )
                rid = hashlib.sha256(f"{source_id}:{position}:{block}".encode()).hexdigest()[:20]
                records.append(
                    SourceExcerpt(
                        record_id="SRC-" + rid,
                        source_id=source_id,
                        source_file=name,
                        locator_type=kind,
                        locator=position,
                        text=block,
                        source_type="approved_design"
                        if approval == "approved_design" and role != "baseline_card"
                        else "other",
                        approval=approval if role != "baseline_card" else "unknown",
                    )
                )

    if suffix not in FORMATS:
        return [], ["不支持此格式"], "unsupported"
    try:
        if suffix == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(path)
            if reader.is_encrypted or len(reader.pages) > 1000:
                raise ValueError("加密 PDF 或超过 1000 页，请先处理")
            for i, page in enumerate(reader.pages, 1):
                text = page.extract_text(extraction_mode="layout") or ""
                if not text.strip():
                    warnings.append(f"第 {i} 页无文本，需要人工/视觉解析；未执行 OCR")
                add("pdf_page", f"第 {i} 页", text)
        elif suffix == ".docx":
            from docx import Document
            from docx.text.paragraph import Paragraph

            checked_archive(path)
            doc, heading = Document(path), ""
            for i, item in enumerate(doc.iter_inner_content(), 1):
                if isinstance(item, Paragraph):
                    if item.style and item.style.name.startswith("Heading"):
                        heading = item.text
                    add("docx_heading", f"{heading}；正文块 {i}", item.text)
                else:
                    # A table is one physical block. Preserve every row in order
                    # without repeating its heading and evidence metadata for
                    # each short key/value row in an editable requirements card.
                    add(
                        "docx_heading",
                        f"{heading}；表格块 {i} 行 1–{len(item.rows)}（摘录按行排列）",
                        "\n".join(" | ".join(cell.text for cell in row.cells) for row in item.rows),
                    )
        elif suffix in {".xlsx", ".csv"}:
            from openpyxl.utils import get_column_letter

            if suffix == ".xlsx":
                import openpyxl

                checked_archive(path)
                workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
                sheets = workbook.sheetnames
                workbook.close()
            else:
                sheets = [None]
            for sheet in sheets:
                rows, _, notes, selected = table_cells(path, sheet)
                warnings.extend(notes)
                for n, row in enumerate(rows, 1):
                    add(
                        "xlsx_cell",
                        f"{selected or 'CSV'}!A{n}:{get_column_letter(max(1, len(row)))}{n}",
                        " | ".join("" if v is None else str(v) for v in row),
                    )
        elif suffix == ".pptx":
            from pptx import Presentation

            checked_archive(path)
            for n, slide in enumerate(Presentation(path).slides, 1):
                parts = []
                for shape in slide.shapes:
                    if shape.has_text_frame:
                        parts.append(shape.text)
                    if shape.has_table:
                        parts.extend(" | ".join(c.text for c in r.cells) for r in shape.table.rows)
                text = "\n".join(parts)
                if not text.strip():
                    warnings.append(f"幻灯片 {n} 无文本，需要人工/视觉解析")
                add("pptx_slide", f"幻灯片 {n}", text)
        else:
            text = (
                document_text(path) if suffix != ".json" else path.read_text(encoding="utf-8-sig")
            )
            if suffix == ".json":
                json.loads(text)
            for n, line in enumerate(text.splitlines(), 1):
                add("text_line", f"第 {n} 行", line)
    except Exception as exc:
        warnings.append(f"提取失败：{type(exc).__name__}；请检查文件可读性/格式")
    status = "partial" if records and warnings else "readable" if records else "unreadable"
    return records, warnings, status
