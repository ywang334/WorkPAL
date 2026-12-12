"""One bounded subprocess per office operation. No shell, network or user code."""

import ast
import csv
import datetime as dt
import io
import json
import math
import operator
import os
import re
import resource
import statistics
import sys
import zipfile
from pathlib import Path

from packages.workpal import office_limit

from packages.adapters.office_limits import file_bytes, tool_seconds


def document_content(doc, content, add_table):
    """Write text and supported Markdown blocks; never treat it as a file path."""
    lines, paragraph = content.splitlines(), []

    def flush():
        if paragraph:
            doc.add_paragraph("\n".join(paragraph))
            paragraph.clear()

    def cells(line):
        return [v.strip().replace(r"\|", "|") for v in re.split(r"(?<!\\)\|", line.strip().strip("|"))]

    i, code = 0, False
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith(("```", "~~~")):
            flush()
            code = not code
        elif code:
            doc.add_paragraph(lines[i])
        elif not line:
            flush()
        elif "|" in line and i + 1 < len(lines) and all(
            re.fullmatch(r":?-{3,}:?", c) for c in cells(lines[i + 1])
        ):
            flush()
            rows = [cells(line)]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(cells(lines[i]))
                i += 1
            add_table(rows)
            continue
        elif match := re.match(r"^(#{1,6})\s+(.+)$", line):
            flush()
            doc.add_heading(match[2], min(len(match[1]), 3))
        elif match := re.match(r"^[-*+]\s+(.+)$", line):
            flush()
            doc.add_paragraph(match[1], style="List Bullet")
        elif match := re.match(r"^\d+[.)]\s+(.+)$", line):
            flush()
            doc.add_paragraph(match[1], style="List Number")
        else:
            paragraph.append(lines[i])
        i += 1
    flush()


def markdown_as_text(content):
    paragraphs = []

    class PlainText:
        number = 0

        def add_paragraph(self, value, style=None):
            self.number = self.number + 1 if style == "List Number" else 0
            prefix = f"{self.number}. " if self.number else "• " if style == "List Bullet" else ""
            paragraphs.append(prefix + value)

        def add_heading(self, value, level):
            self.add_paragraph(value)

    writer = PlainText()
    def add_table(rows):
        writer.add_paragraph("\n".join("\t".join(row) for row in rows))

    document_content(writer, content, add_table)
    return "\n\n".join(paragraphs)


def checked_archive(path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            if (
                len(z.infolist()) > office_limit("archive_entries")
                or sum(i.file_size for i in z.infolist()) > office_limit("expanded_bytes")
            ):
                raise ValueError("文件解压内容过大")


def scalar(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


def table_cells(path, sheet=None, export_values=False):
    """Read cells without assuming that a worksheet is a database table."""
    path = Path(path)
    warnings, sheets = [], []
    if path.suffix == ".xlsx":
        import openpyxl

        checked_archive(path)
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
        formulas = openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False) if export_values else None
        try:
            sheets = workbook.sheetnames
            if sheet and sheet not in sheets:
                raise ValueError("工作表不存在，可选：" + "、".join(sheets))
            ws = workbook[sheet] if sheet else workbook.active
            selected_sheet = ws.title
            # Some exporters store stale dimensions, or format entire columns.
            # Inspect actual cells instead of trusting the declared rectangle.
            ws.reset_dimensions()
            rows = []
            formats = None
            if formulas:
                formula_sheet = formulas[selected_sheet]
                formula_sheet.reset_dimensions()
                formats = iter(formula_sheet.rows)
            missing_cache = 0
            for row in ws.iter_rows(values_only=True):
                values = [scalar(v) for v in row]
                if formats is not None:
                    for i, cell in enumerate(next(formats, ())):
                        if cell.data_type == "f" and values[i] is None:
                            values[i] = str(cell.value)
                            missing_cache += 1
                        elif type(cell.value) is int and cell.value >= 0 and re.fullmatch(r"0{2,}", cell.number_format or ""):
                            values[i] = str(cell.value).zfill(len(cell.number_format))
                while values and values[-1] is None:
                    values.pop()
                if len(values) > office_limit("table_columns"):
                    raise ValueError("表格超过配置的列数，请先拆分")
                rows.append(values)
                if len(rows) > office_limit("table_rows") + 1:
                    raise ValueError("表格超过配置的行数，请先拆分")
        finally:
            workbook.close()
            if formulas:
                formulas.close()
        if export_values:
            warnings = [f"有 {missing_cache} 个公式无缓存值，CSV 中按文本保留原公式。"] if missing_cache else []
        else:
            warnings = ["公式按已有缓存值读取，未重新计算；空单元格可能是公式缺少缓存。"]
    elif path.suffix == ".csv":
        selected_sheet = None
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030")
        rows = list(csv.reader(io.StringIO(text)))
        if len(rows) > office_limit("table_rows") + 1 or any(len(r) > office_limit("table_columns") for r in rows):
            raise ValueError("表格超过配置的行列数")
    else:
        raise ValueError("此工具需要 XLSX 或 CSV")
    while rows and not any(v not in (None, "") for v in rows[-1]):
        rows.pop()
    return rows, sheets, warnings, selected_sheet


def table(path, sheet=None):
    rows, sheets, warnings, _ = table_cells(path, sheet)
    if not rows:
        raise ValueError("表格为空")
    width = max(map(len, rows))
    headers = [str(v).strip() if v is not None else "" for v in rows[0]]
    headers += [""] * (width - len(headers))
    if any(not h for h in headers) or len(set(headers)) != len(headers):
        raise ValueError("此处理操作要求首行字段非空且不重复；可先用读取表格查看原始单元格，再整理表头。")
    values = [
        dict(zip(headers, r + [None] * max(0, len(headers) - len(r))))
        for r in rows[1:]
        if any(v not in (None, "") for v in r)
    ]
    return headers, values, sheets, warnings


def read_table(path, arguments):
    cells, sheets, warnings, selected_sheet = table_cells(path, arguments.get("sheet"))
    width = max(map(len, cells), default=0)
    headers = [str(v).strip() if v is not None else "" for v in cells[0]] if cells else []
    headers += [""] * (width - len(headers))
    structured = bool(headers) and all(headers) and len(set(headers)) == len(headers)
    if structured:
        indexed = [(i, row) for i, row in enumerate(cells[1:], 2)
                   if any(v not in (None, "") for v in row)]
    else:
        # Keep title rows, repeated labels and blanks in their original positions.
        # Never guess a header or propagate values into merged cells.
        def column_name(index):
            name = ""
            while index:
                index, digit = divmod(index - 1, 26)
                name = chr(65 + digit) + name
            return name

        headers = [column_name(i) for i in range(1, width + 1)]
        indexed = list(enumerate(cells, 1))
        warnings.append("首行不是完整唯一表头，已按原始单元格读取；字段为 Excel 列字母，"
                        "row_numbers 为原始行号，标题、多层表头和空白位置保留，合并单元格不自动填充。"
                        if cells else "当前工作表为空，可通过 sheet 参数选择 sheets 中的其他工作表。")
    columns = arguments.get("columns") or headers
    if any(c not in headers for c in columns):
        raise ValueError("选择的字段不存在；请使用返回的 headers 字段，原始单元格模式使用列字母。")
    positions = [headers.index(c) for c in columns]
    start, end = arguments["offset"], arguments["offset"] + arguments["limit"]
    page = indexed[start:end]
    return dict(
        headers=columns,
        rows=[{c: row[j] if j < len(row) else None for c, j in zip(columns, positions)}
              for _, row in page],
        row_numbers=[i for i, _ in page],
        read_mode="table" if structured else "cells",
        sheet=selected_sheet,
        total_rows=len(indexed), sheets=sheets, warnings=warnings,
        next_offset=end if end < len(indexed) else None,
    )


def number(value):
    if isinstance(value, bool):
        raise ValueError("布尔值不能作为数值")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("数值必须有限")
    return value


def expression(source):
    tree = ast.parse(source, mode="eval")
    if len(list(ast.walk(tree))) > office_limit("expression_nodes"):
        raise ValueError("表达式过长")
    binary = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.Mod: operator.mod,
        ast.Pow: operator.pow,
    }
    functions = {
        "sum": sum,
        "mean": statistics.mean,
        "min": min,
        "max": max,
        "round": round,
        "abs": abs,
    }

    def evaluate(node):
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return number(node.value)
        if isinstance(node, (ast.List, ast.Tuple)):
            return [evaluate(n) for n in node.elts]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return (-1 if isinstance(node.op, ast.USub) else 1) * number(evaluate(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in binary:
            left, right = number(evaluate(node.left)), number(evaluate(node.right))
            if isinstance(node.op, ast.Pow) and (abs(right) > 100 or abs(left) > 1e20):
                raise ValueError("指数超出计算范围")
            return number(binary[type(node.op)](left, right))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in functions
            and not node.keywords
        ):
            args = [evaluate(n) for n in node.args]
            if node.func.id == "round" and len(args) == 2:
                args[1] = int(args[1])
            return number(functions[node.func.id](*args))
        raise ValueError("表达式包含不支持的操作")

    return evaluate(tree)


def safe_cell(value):
    # All generated strings stay literal, including text beginning with '='.
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return scalar(value)


def spreadsheet(output, filename, headers, rows):
    suffix = ".csv" if filename.lower().endswith(".csv") else ".xlsx"
    path = output / ("result" + suffix)
    if suffix == ".csv":
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([safe_cell(v) for v in headers])
            writer.writerows([[safe_cell(v) for v in r] for r in rows])
    else:
        import openpyxl
        from packages.adapters.office_sheet import style_sheet

        workbook = openpyxl.Workbook()
        ws = workbook.active
        ws.title = "结果"
        from openpyxl.cell import WriteOnlyCell
        from itertools import chain
        for row in chain([headers], rows):
            cells = [WriteOnlyCell(ws, value=scalar(v)) for v in row]
            for cell in cells:
                if cell.data_type=="f":
                    cell.data_type="s"
            ws.append(cells)
        style_sheet(ws)
        workbook.save(path)
        workbook.close()
    name = Path(filename.replace("\\", "/")).stem[:100] + suffix
    return {"path": str(path), "name": name}


def document_text(path):
    path = Path(path)
    if path.suffix == ".docx":
        from docx import Document
        from docx.text.paragraph import Paragraph

        checked_archive(path)
        doc = Document(path)
        text = "\n".join(
            item.text
            if isinstance(item, Paragraph)
            else "\n".join("\t".join(c.text for c in row.cells) for row in item.rows)
            for item in doc.iter_inner_content()
        )
    elif path.suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(path)
        if reader.is_encrypted:
            raise ValueError("暂不支持加密 PDF")
        if len(reader.pages) > office_limit("pdf_pages"):
            raise ValueError("PDF 超过配置的页数，请先拆分")
        text = "\n".join(p.extract_text() or "" for p in reader.pages)
        if not text.strip():
            raise ValueError("未提取到文本；扫描 PDF 暂不支持，请提供文本型文件")
    elif path.suffix in (".txt", ".md"):
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030")
    else:
        raise ValueError("不支持此文档格式")
    return text


def pdf_text_export(source, a):
    from pypdf import PdfReader
    pdf = PdfReader(source)
    if pdf.is_encrypted or len(pdf.pages) > office_limit("pdf_pages"):
        raise ValueError("PDF 已加密或页数超过配置")
    pages, scans = [], []
    for page_number, page in enumerate(pdf.pages,1):
        content = page.extract_text() or ""
        if not content.strip() and len(page.images):
            scans.append(page_number)
        pages.append(content)
    if a.get("_inspect_scans") and scans:
        return "", {"_scan_pages":scans}
    readings = a.get("_visual_pages", {})
    for number in scans:
        read = readings.get(str(number), {})
        lines = [read.get("text", "")]
        for scanned_table in read.get("tables", []):
            lines.extend("\t".join(row) for row in scanned_table)
        pages[number-1] = "\n".join(x for x in lines if x.strip()) or f"〔第 {number} 页未识别〕"
    if not any(text.strip() and not text.startswith("〔第 ") for text in pages):
        raise ValueError("PDF 没有可读文本或可识别的扫描内容")
    content = "\n\f\n".join(pages)
    export_meta = {"total_pages":len(pages),"no_text_pages":scans,"visual_pages":[int(n) for n in readings],
                   "warnings":[f"第 {p} 页未识别" for p in scans if pages[p-1].startswith("〔第 ")]}
    return content, export_meta


def execute(tool, a, paths, output):
    if tool == "_visual_preview":
        from packages.adapters.office_inspection import visual_part
        return visual_part(paths["file_id"], a["page"]), []
    if tool == "pdf_to_excel":
        from packages.adapters.office_pdf import pdf_to_excel

        return pdf_to_excel(a, paths, output)
    from packages.adapters.office_extra_worker import EXTRA_TOOLS, execute_extra

    if tool in EXTRA_TOOLS:
        return execute_extra(tool, a, paths, output)
    if tool == "calculate":
        return {"value": expression(a["expression"])}, []
    if tool == "date_calculate":
        date = dt.date.fromisoformat(a["date"])
        return (
            {"days": (dt.date.fromisoformat(a["other_date"]) - date).days}
            if a["operation"] == "difference"
            else {"date": (date + dt.timedelta(days=a["days"])).isoformat()}
        ), []
    if tool == "read_document":
        text = document_text(paths["file_id"])
        end = a["start"] + a["limit"]
        return {
            "text": text[a["start"] : end],
            "total_characters": len(text),
            "next_start": end if end < len(text) else None,
        }, []
    if tool == "read_table":
        return read_table(paths["file_id"], a), []
    if tool in ("transform_table", "validate_table"):
        headers, rows, sheets, warnings = table(paths["file_id"], a.get("sheet"))
        if tool == "validate_table":
            issues = []
            total = 0
            for rule in a["rules"]:
                column, seen = rule["column"], set()
                if column not in headers:
                    issues.append({"row": 1, "column": column, "issue": "缺少字段"})
                    total += 1
                    continue
                for i, row in enumerate(rows, 2):
                    value, errors = row[column], []
                    if value in (None, ""):
                        if rule["required"]:
                            errors.append("必填值缺失")
                    else:
                        if rule["type"] == "text" and not isinstance(value, str):
                            errors.append("类型不符合要求")
                        try:
                            if (
                                rule["type"] == "number"
                                or rule["minimum"] is not None
                                or rule["maximum"] is not None
                            ):
                                n = number(value)
                                if (
                                    rule["minimum"] is not None
                                    and n < rule["minimum"]
                                    or rule["maximum"] is not None
                                    and n > rule["maximum"]
                                ):
                                    errors.append("数值越界")
                            if rule["type"] == "date":
                                dt.date.fromisoformat(str(value)[:10])
                        except (ValueError, TypeError):
                            errors.append("类型不符合要求")
                        if rule["unique"] and str(value) in seen:
                            errors.append("值重复")
                        seen.add(str(value))
                    for err in errors:
                        total += 1
                        if len(issues) < office_limit("validation_issues"):
                            issues.append({"row": i, "column": column, "issue": err})
            return dict(
                valid=total == 0,
                issue_count=total,
                issues=issues,
                total_rows=len(rows),
                warnings=warnings,
            ), []
        columns, operation = a["columns"], a["operation"]
        if any(c not in headers for c in columns + list(a["aggregations"])):
            raise ValueError("指定字段不存在，可选：" + "、".join(headers))
        if operation == "filter":

            def matches(row, f):
                if f["column"] not in headers:
                    raise ValueError("筛选字段不存在")
                value, expected, op = row[f["column"]], f["value"], f["operator"]
                if op == "empty":
                    return value in (None, "")
                if op == "contains":
                    return str(expected) in str(value or "")
                if op in ("eq", "ne"):
                    equal = str(value) == str(expected)
                    if type(value) in (int, float) or type(expected) in (int, float):
                        try:
                            equal = number(value) == number(expected)
                        except (ValueError, TypeError):
                            equal = False
                    return equal if op == "eq" else not equal
                return {"gt": operator.gt, "ge": operator.ge, "lt": operator.lt, "le": operator.le}[
                    op
                ](number(value), number(expected))

            rows = [r for r in rows if all(matches(r, f) for f in a["filters"])]
        elif operation == "sort":
            if not columns:
                raise ValueError("请选择排序列")

            def sort_key(r):
                result = []
                for c in columns:
                    v = r[c]
                    try:
                        result.append((0, number(v)))
                    except (TypeError, ValueError):
                        result.append((1, str(v or "")))
                return result

            rows.sort(key=sort_key, reverse=a["descending"])
        elif operation == "deduplicate":
            seen, unique = set(), []
            for row in rows:
                key = tuple(str(row[c]) for c in columns or headers)
                if key not in seen:
                    seen.add(key)
                    unique.append(row)
            rows = unique
        elif operation == "group":
            if not a["aggregations"]:
                raise ValueError("请指定统计列及方法")
            grouped = {}
            for row in rows:
                grouped.setdefault(tuple(row[c] for c in columns), []).append(row)
            result = []
            for key, items in grouped.items():
                out = dict(zip(columns, key))
                for column, op in a["aggregations"].items():
                    values = (
                        [number(r[column]) for r in items if r[column] not in (None, "")]
                        if op != "count"
                        else []
                    )
                    out[column + "_" + op] = (
                        len(items)
                        if op == "count"
                        else (
                            {"sum": sum, "mean": statistics.mean, "min": min, "max": max}[op](
                                values
                            )
                            if values
                            else None
                        )
                    )
                result.append(out)
            headers, rows = columns + [c + "_" + op for c, op in a["aggregations"].items()], result
        elif operation in ("join", "compare"):
            if not a["other_file_id"] or not columns:
                raise ValueError("请选择另一张表及匹配列")
            right_headers, right, _, _ = table(paths["other_file_id"])
            if any(c not in right_headers for c in columns):
                raise ValueError("另一张表缺少匹配字段")

            def key(r):
                return tuple(str(r[c]) for c in columns)

            indexed = {}
            for row in right:
                k = key(row)
                if k in indexed:
                    raise ValueError("另一张表匹配键重复，请先去重")
                indexed[k] = row
            if operation == "join":
                added = {
                    c: c + "_另一表" if c in headers else c
                    for c in right_headers
                    if c not in columns
                }
                rows = [
                    {
                        **r,
                        **{
                            target: indexed.get(key(r), {}).get(source)
                            for source, target in added.items()
                        },
                    }
                    for r in rows
                ]
                headers += list(added.values())
            else:
                result = []
                left_keys = set()
                for row in rows:
                    k = key(row)
                    left_keys.add(k)
                    other = indexed.get(k)
                    changed = [
                        c
                        for c in headers
                        if c not in columns
                        and other is not None
                        and str(row[c]) != str(other.get(c))
                    ]
                    if other is None or changed:
                        result.append(
                            {
                                **row,
                                "差异": "仅本表存在"
                                if other is None
                                else "字段不同：" + "、".join(changed),
                            }
                        )
                for k, row in indexed.items():
                    if k not in left_keys:
                        result.append({**{c: row.get(c) for c in headers}, "差异": "仅另一表存在"})
                rows, headers = result, headers + ["差异"]
        artifact = spreadsheet(
            output, a["filename"], headers, [[r.get(c) for c in headers] for r in rows]
        )
        return dict(headers=headers, rows=rows[:30], total_rows=len(rows), warnings=warnings), [
            artifact
        ]
    if tool == "generate_spreadsheet":
        if not a["headers"] or len(a["headers"]) > office_limit("table_columns") or len(a["rows"]) > office_limit("table_rows"):
            raise ValueError("表格字段或行数超出范围")
        return {"rows": len(a["rows"])}, [
            spreadsheet(output, a["filename"], a["headers"], a["rows"])
        ]
    export_meta = {}
    literal_text = False
    if tool in ("generate_document","export_text") and paths.get("source_file_id"):
        source = Path(paths["source_file_id"])
        if a.get("content"):
            raise ValueError("请选择源文件或直接填写正文")
        if source.suffix == ".pdf" and tool == "export_text":
            a["content"], export_meta = pdf_text_export(source, a)
            if "_scan_pages" in export_meta:
                return export_meta, []
        elif source.suffix==".docx" and a["filename"].lower().endswith(".md"):
            from docx import Document
            from docx.text.paragraph import Paragraph
            checked_archive(source)
            parts=[]
            for item in Document(source).iter_inner_content():
                if isinstance(item,Paragraph):
                    style=item.style.name if item.style else ""
                    level=1 if style=="Title" else int(style[-1]) if re.fullmatch(r"Heading [1-6]",style) else 0
                    prefix="#"*level+" " if level else "- " if style.startswith("List Bullet") else "1. " if style.startswith("List Number") else ""
                    parts.append(prefix+item.text)
                else:
                    rows=[[c.text.replace("|","\\|").replace("\n","<br>") for c in row.cells] for row in item.rows]
                    if rows:
                        rows.insert(1,["---"]*len(rows[0]))
                        parts.append("\n".join("| "+" | ".join(r)+" |" for r in rows))
            a["content"]="\n\n".join(parts)
        else:
            a["content"]=document_text(source)
            literal_text = source.suffix == ".txt"
            if source.suffix == ".md" and tool == "export_text" and a["filename"].lower().endswith(".txt"):
                a["content"] = markdown_as_text(a["content"])
    if tool == "export_text":
        suffix = ".txt" if a["filename"].lower().endswith(".txt") else ".md"
        path = output / ("result" + suffix)
        path.write_text(a["content"], encoding="utf-8")
        return {"characters": len(a["content"]), **export_meta}, [
            {"path": str(path), "name": Path(a["filename"].replace("\\", "/")).stem[:100] + suffix}
        ]
    if tool == "generate_document":
        from docx import Document
        from docx.oxml.ns import qn
        from docx.shared import Pt

        if a["template_file_id"]:
            if Path(paths["template_file_id"]).suffix != ".docx":
                raise ValueError("模板须为 DOCX")
            checked_archive(paths["template_file_id"])
        doc = Document(paths["template_file_id"]) if a["template_file_id"] else Document()
        style = doc.styles["Normal"]
        style.font.name, style.font.size = "宋体", Pt(11)
        style.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
        if a["title"]:
            doc.add_heading(a["title"], 0)

        def add_table(rows):
            if not rows:
                return
            t = doc.add_table(rows=0, cols=max(len(r) for r in rows))
            t.style = "Light Shading Accent 1"
            for row_index, row in enumerate(rows):
                table_row = t.add_row()
                if row_index == 0:
                    from docx.oxml import OxmlElement
                    table_row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
                cells = table_row.cells
                for i, value in enumerate(row):
                    cells[i].text = "" if value is None else str(value)

        if literal_text:
            for line in a["content"].splitlines():
                doc.add_paragraph(line)
        else:
            document_content(doc, a["content"], add_table)
        for paragraph in a["paragraphs"]:
            doc.add_paragraph(paragraph)
        for section in a["sections"]:
            if section["kind"] == "heading":
                doc.add_heading(section["text"], section["level"])
            elif section["kind"] == "paragraph":
                doc.add_paragraph(section["text"])
            elif section["kind"] == "list":
                for item in section["items"]:
                    doc.add_paragraph(item, style="List Bullet")
            else:
                add_table(section["rows"])
        if a["table_file_id"]:
            headers, rows, _, _ = table(paths["table_file_id"])
            if len(rows) > office_limit("word_table_rows"):
                raise ValueError("附表超过配置的行数，请先汇总")
            add_table([headers] + [[r[c] for c in headers] for r in rows])
        body = [p.text for p in doc.paragraphs if p.style.name != "Title" and p.text.strip()]
        cell_text = [cell.text for t in doc.tables for row in t.rows for cell in row.cells if cell.text.strip()]
        body_characters = sum(len(text.strip()) for text in [*body, *cell_text])
        if not body_characters:
            raise ValueError("Word 正文为空，未生成文件；请提供实际段落、列表或表格内容，不能只传标题。")
        path = output / "result.docx"
        doc.save(path)
        return {"title": a["title"], "body_characters": body_characters,
                "paragraph_count": len(body), "table_count": len(doc.tables)}, [
            {"path": str(path), "name": Path(a["filename"].replace("\\", "/")).stem[:100] + ".docx"}
        ]
    raise ValueError("未知工具")


def main():
    # openpyxl optionally imports NumPy. BLAS thread stacks can exhaust the
    # address-space limit before even a one-cell workbook is read on servers.
    # Override inherited settings, and do this before any optional imports.
    for key in ("OPENBLAS_NUM_THREADS", "OPENBLAS_DEFAULT_NUM_THREADS", "OMP_NUM_THREADS",
                "MKL_NUM_THREADS", "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
                "NUMEXPR_NUM_THREADS"):
        os.environ[key] = "1"
    resource.setrlimit(resource.RLIMIT_AS, (office_limit("worker_memory_bytes"), office_limit("worker_memory_bytes")))
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_bytes(), file_bytes()))
    os.umask(0o077)
    request = json.load(sys.stdin)
    cpu_seconds = tool_seconds(request.get("tool"))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    try:
        result, artifacts = execute(
            request["tool"], request["arguments"], request["paths"], Path(request["output"])
        )
        if artifacts:
            from packages.adapters.office_inspection import conversion_packet
            packet = conversion_packet(request["tool"], request["arguments"], request["paths"], artifacts, result)
            if packet:
                result["_review_packet"] = packet
        print(
            json.dumps(
                {"result": result, "artifacts": artifacts}, ensure_ascii=False, allow_nan=False
            )
        )
    except Exception as exc:
        code = "TOOL_FAILED"
        if isinstance(exc, MemoryError):
            code, message = "TOOL_MEMORY_LIMIT", "工具内存不足，请拆分工作表或联系管理员检查运行环境。"
        elif isinstance(exc, ImportError):
            code, message = "TOOL_DEPENDENCY_ERROR", "办公工具依赖加载失败，请管理员检查离线运行依赖。"
        else:
            message = (str(exc)[:300]
                       if isinstance(exc, (ValueError, TypeError, KeyError, ZeroDivisionError))
                       else "文件解析或生成失败，请检查格式和内容")
        print(
            json.dumps(
                {"error": message, "error_code": code},
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
