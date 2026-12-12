import hashlib
import json

import pytest
from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pypdf import PdfWriter

from packages.adapters.requirements_extract import extract_source


@pytest.mark.parametrize(
    "suffix,locator",
    [
        (".txt", "text_line"),
        (".md", "text_line"),
        (".json", "text_line"),
        (".csv", "xlsx_cell"),
        (".docx", "docx_heading"),
        (".xlsx", "xlsx_cell"),
        (".pptx", "pptx_slide"),
    ],
)
def test_read_only_formats_keep_physical_locators(tmp_path, suffix, locator):
    path = tmp_path / ("source" + suffix)
    if suffix == ".docx":
        doc = Document()
        doc.add_heading("控制功能", 1)
        doc.add_paragraph("给水反馈调节")
        doc.add_table(rows=1, cols=2).cell(0, 0).text = "泵速需求"
        doc.save(path)
    elif suffix == ".xlsx":
        book = Workbook()
        book.active.append(["测点", "用途"])
        book.active.append(["水位", "给水反馈调节"])
        book.create_sheet("保护").append(["项目定值未知"])
        book.save(path)
    elif suffix == ".pptx":
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = "给水反馈调节"
        deck.save(path)
    else:
        path.write_text(
            json.dumps({"功能": "给水反馈调节"}, ensure_ascii=False)
            if suffix == ".json"
            else "用途\n给水反馈调节\n",
            encoding="utf-8",
        )
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    records, warnings, status = extract_source(path, "source", "原始资料" + suffix)
    assert status in {"readable", "partial"}
    assert all(r.locator_type == locator and r.locator for r in records)
    assert "给水反馈调节" in "".join(r.text for r in records)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == sha
    if suffix == ".xlsx":
        assert any("保护!" in r.locator for r in records)
        assert warnings


def test_scanned_pdf_and_unsupported_and_bad_files_are_explicit(tmp_path):
    path = tmp_path / "scan.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with path.open("wb") as stream:
        writer.write(stream)
    records, warnings, status = extract_source(path, "scan", "scan.pdf")
    assert not records and status == "unreadable" and "未执行 OCR" in warnings[0]
    path = tmp_path / "not.zip"
    path.write_bytes(b"no")
    assert extract_source(path, "unsupported", "not.zip")[2] == "unsupported"
    path = tmp_path / "bad.docx"
    path.write_bytes(b"bad")
    assert extract_source(path, "bad", "bad.docx")[2] == "unreadable"


def test_long_text_not_silently_cut_and_old_card_never_approved(tmp_path):
    path = tmp_path / "long.txt"
    text = "给水" * 4000
    path.write_text(text)
    records, _, _ = extract_source(path, "long", "long.txt")
    assert "".join(r.text for r in records) == text
    doc = Document()
    doc.add_paragraph("旧卡保护值未经设计批准")
    path = tmp_path / "old.docx"
    doc.save(path)
    records, _, _ = extract_source(path, "old", "old.docx", "approved_design", "baseline_card")
    assert all(r.approval == "unknown" and r.source_type != "approved_design" for r in records)


def test_text_pdf_keeps_page_locator(tmp_path):
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    page = writer.add_blank_page(width=200, height=200)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 10 100 Td (Feedwater control) Tj ET")
    page[NameObject("/Contents")] = stream
    path = tmp_path / "text.pdf"
    with path.open("wb") as output:
        writer.write(output)
    records, warnings, status = extract_source(path, "pdf", "text.pdf")
    assert status == "partial" and warnings
    assert records[0].locator == "第 2 页" and records[0].locator_type == "pdf_page"
    assert "Feedwater control" in records[0].text
