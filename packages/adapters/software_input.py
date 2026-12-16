"""Read actual Word tables in document order; never look for sibling JSON files."""

import hashlib
import io
import re
import zipfile
from pathlib import Path

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph

from packages.adapters.office_worker import checked_archive
from packages.domain.core import DomainError
from packages.workpal import configuration


def parse_design(content, name):
    if Path(name).suffix.lower() != ".docx" or not content or len(content) > configuration()["uploads"]["file_bytes"]:
        raise DomainError("SOFTWARE_INPUT_INVALID", "请上传符合站点大小限制的详细设计方案 Word 文件。", 422)
    checked_archive(io.BytesIO(content))
    try:
        document = Document(io.BytesIO(content))
    except (zipfile.BadZipFile, KeyError, ValueError):
        raise DomainError("SOFTWARE_SOURCE_UNREADABLE", "Word损坏或缺少正文。", 422) from None
    design = dict(definitions=[], loops=[], cases=[], outputs=[], signals=[], runtime=[],
                  protections=[], applicability=[], requirements=[], sections=[])
    heading = ""
    pending = None
    characters = 0
    for element in document.element.body:
        if element.tag.endswith("}p"):
            paragraph = Paragraph(element, document)
            value = paragraph.text.strip()
            characters += len(value)
            if not value:
                continue
            if paragraph.style.name.startswith("Heading"):
                heading = value
                if re.match(r"DDA-\d+", value):
                    pending = {"id": value.split()[0], "title": value, "text": ""}
                    design["definitions"].append(pending)
                else:
                    pending = None
            elif pending is not None:
                pending["text"] += ("\n" if pending["text"] else "") + value
        elif element.tag.endswith("}tbl"):
            table = Table(element, document)
            rows = [[c.text.strip() for c in row.cells] for row in table.rows]
            characters += sum(len(c) for row in rows for c in row)
            if characters > 1500000 or len(rows) > 3000:
                raise DomainError("SOFTWARE_INPUT_BUDGET", "Word有效内容超过读取预算。", 422)
            header, records = rows[0], rows[1:]
            if header == ["字段", "确定定义"] and heading.startswith("UC:"):
                design["cases"].append(dict(id=heading.split()[0], title=heading,
                                            fields=dict(records)))
            elif header == ["字段", "定义"] and heading.startswith("OUT-"):
                design["outputs"].append(dict(id=heading.split()[0], title=heading,
                                              fields=dict(records)))
            elif header[0] == "信号/Tag":
                design["signals"] = [dict(zip(header, row)) for row in records]
            elif header[0] == "运行变量":
                design["runtime"] = [dict(zip(header, row)) for row in records]
            elif header == ["引用", "既有定义"]:
                design["loops"] = [dict(zip(header, row)) for row in records]
            elif header[0] == "保护" and "进入条件" in header:
                design["protections"] = [dict(zip(header, row)) for row in records]
            elif header[0] == "工况" and "执行门条件" in header:
                design["applicability"] = [dict(zip(header, row)) for row in records]
            elif header[0] == "需求" and "原判据" in header:
                design["requirements"] = [dict(zip(header, row)) for row in records]
            else:
                design["sections"].append(dict(title=heading, header=header, rows=records))
    for key in ("definitions", "cases", "outputs", "signals"):
        if not design[key]:
            raise DomainError("SOFTWARE_DESIGN_INCOMPLETE", f"未识别详细设计的{key}，请使用完整版Word。", 422)
    ids = [x["id"] for key in ("definitions", "cases", "outputs") for x in design[key]]
    if len(ids) != len(set(ids)):
        raise DomainError("SOFTWARE_DUPLICATE_IDS", "详细设计中存在重复编号。", 422)
    design.update(source_name=name, source_sha256=hashlib.sha256(content).hexdigest(),
                  extraction="actual_word", count=len(design["cases"]))
    return design
