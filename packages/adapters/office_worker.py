"""One bounded subprocess per office operation. No shell, network or user code."""

import csv
import datetime as dt
import io
import json
import math
import os
import re
import resource
import sys
import zipfile
from pathlib import Path

from packages.adapters.office_limits import file_bytes, tool_seconds
from packages.workpal import office_limit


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


def execute(tool, args, paths, output):
    if tool == "_visual_preview":
        from packages.adapters.office_inspection import visual_part
        return visual_part(paths["file_id"], args["page"]), []
    if tool == "_project_import":
        from packages.adapters.office_archives import extract_archive
        return extract_archive(paths["file_id"], output)
    raise ValueError("未知文件操作")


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
    cpu_seconds = tool_seconds()
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    try:
        name = request["tool"]
        if name == "_validate_artifacts":
            result, artifacts = {}, request["arguments"]["artifacts"]
            name = request["arguments"]["name"]
        else:
            result, artifacts = execute(name, request["arguments"], request["paths"], Path(request["output"]))
        if artifacts:
            from packages.adapters.office_delivery import validate_artifacts
            validate_artifacts(name, artifacts)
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
            code, message = "TOOL_DEPENDENCY_ERROR", "工具依赖加载失败，请管理员检查离线运行依赖。"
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
