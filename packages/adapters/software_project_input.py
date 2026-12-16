"""Build a traceable, ordered index from detailed-design Word files."""

import io
import re
from pathlib import Path

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph

from packages.adapters.office_worker import checked_archive
from packages.domain.core import DomainError
from packages.workpal import configuration

ID_AT_START = re.compile(
    r"^(?:UC:[A-Z0-9]+(?:[-_:][A-Z0-9]+)+|[A-Z][A-Z0-9]{0,11}(?:[-_:][A-Z0-9]{1,16})*[-_]\d{1,4}[A-Z]?)(?=\s|$|[：:·、])"
)
CASE_SECTION = re.compile(r"用例|工况|运行场景|运行顺序|状态转移|case|scenario", re.I)
FUNCTION_COLUMN = re.compile(
    r"^(?:FB(?:编号)?|功能块(?:编号)?|功能编号|function.?block(?: id)?)$", re.I
)
INDEX = re.compile(r"索引|摘要|index|summary", re.I)


def parse_project_word(raw, name):
    if Path(name).suffix.lower() != ".docx" or not 0 < len(raw) <= configuration()["uploads"]["file_bytes"]:
        raise DomainError("SOFTWARE_INPUT_INVALID", "请上传符合站点大小限制的详细设计方案 Word 文件。", 422)
    checked_archive(io.BytesIO(raw))
    document = Document(io.BytesIO(raw))
    evidence, work, index = [], {}, {}
    levels = {}
    active = None
    paragraphs = []
    table_title = ""
    total = 0

    def add(text, kind):
        nonlocal total
        total += len(text)
        if total > 1_500_000 or len(evidence) >= 8000:
            raise DomainError("SOFTWARE_INPUT_BUDGET", "详细设计超过一次项目任务的读取范围。", 422)
        ref = f"E{len(evidence) + 1:04}"
        section = " / ".join(levels.values())
        evidence.append(dict(id=ref, section=section, kind=kind, text=text))
        return ref

    def flush():
        if paragraphs:
            for group in paragraphs:
                ref = add(group, "paragraph")
                if active:
                    work[active]["evidence_ids"].append(ref)
            paragraphs.clear()

    for element in document.element.body:
        if element.tag.endswith("}p"):
            paragraph = Paragraph(element, document)
            value = paragraph.text.strip()
            if not value:
                continue
            style = paragraph.style.name
            heading = re.search(r"(?:heading|标题)\s*(\d+)", style, re.I)
            if heading:
                flush()
                level = int(heading[1])
                levels = {k: v for k, v in levels.items() if k < level}
                levels[level] = value
                active = None
                match = ID_AT_START.match(value)
                if match and (
                    CASE_SECTION.search(" ".join(levels.values())) or value.startswith("UC:")
                ):
                    active = match[0]
                    work[active] = dict(id=active, title=value, kind="case", evidence_ids=[])
            elif len(value) < 160 and re.match(r"^(?:表|Table)\s*\d", value, re.I):
                table_title = value
            if paragraphs and len(paragraphs[-1]) + len(value) < 2100:
                paragraphs[-1] += "\n" + value
            else:
                paragraphs.append(value)
        elif element.tag.endswith("}tbl"):
            flush()
            rows = [[c.text.strip() for c in row.cells] for row in Table(element, document).rows]
            if not rows:
                continue
            headers = rows[0]
            section = " ".join(levels.values()) + " " + table_title
            is_function = bool(
                FUNCTION_COLUMN.search(headers[0])
                or (
                    headers[0] in {"编号", "ID"}
                    and any(FUNCTION_COLUMN.search(label) for label in headers[1:])
                )
            )
            is_case = bool(
                re.search(
                    r"^(?:OP编号|用例(?:编号)?|工况(?:编号)?|场景(?:编号)?|case id|scenario id)$",
                    headers[0],
                    re.I,
                )
                or (headers[0] in {"编号", "ID"} and CASE_SECTION.search(section))
            )
            is_case = is_case and "执行门条件" not in headers
            for row in rows[1:]:
                if not any(row):
                    continue
                text = (table_title + "\n" if table_title else "") + " | ".join(
                    f"{label}: {value}" for label, value in zip(headers, row) if value
                )
                ref = add(text, "table_row")
                if active:
                    work[active]["evidence_ids"].append(ref)
                match = ID_AT_START.match(row[0])
                if match and (is_function or is_case):
                    key = match[0]
                    item = dict(
                        id=key,
                        title=row[1] or row[0] if len(row) > 1 else row[0],
                        kind="function" if is_function else "case",
                        evidence_ids=[ref],
                    )
                    if INDEX.search(section) and not is_function:
                        index.setdefault(key, item)
                    else:
                        prior = work.setdefault(key, item)
                        if prior is not item:
                            prior["evidence_ids"].append(ref)
            table_title = ""
    flush()
    if not evidence:
        raise DomainError("SOFTWARE_DESIGN_INCOMPLETE", "Word中没有可读取的详细设计正文。", 422)
    # A document without coded use cases still supplies an auditable set of
    # source sections. The architecture must disposition each one.
    if not work:
        buckets = {}
        for block in evidence:
            section = block["section"] or "正文"
            size = len(block["text"].encode("utf-8"))
            item, consumed = buckets.get(section, (None, 0))
            if item is None or consumed + size > 9000:
                key = f"SECTION-{len(work) + 1:03}"
                item = dict(id=key, title=section, kind="section", evidence_ids=[])
                work[key] = item
                consumed = 0
            item["evidence_ids"].append(block["id"])
            buckets[section] = (item, consumed + size)
    return dict(
        evidence=evidence,
        work=list(work.values()),
        index_only=[item for key, item in index.items() if key not in work],
    )
