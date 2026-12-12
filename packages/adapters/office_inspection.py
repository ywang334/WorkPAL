"""Bounded readback of real office files and on-demand visual samples."""

import base64
import csv
import io
import json
import re
from pathlib import Path

from packages.workpal import office_limit

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}


def visual_part(path, page=1):
    from PIL import Image, ImageOps

    path = Path(path)
    edge = office_limit("visual_edge")
    if path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(path) as pdf:
            if not 1 <= page <= len(pdf):
                raise ValueError("预览页码超出文档范围")
            p = pdf[page - 1]
            try:
                scale = min(2.5, edge / max(p.get_size()))
                bitmap = p.render(scale=scale)
                try:
                    image = bitmap.to_pil().copy()
                finally:
                    bitmap.close()
            finally:
                p.close()
    elif path.suffix.lower() in IMAGE_TYPES:
        with Image.open(path) as source:
            if not 1 <= page <= getattr(source, "n_frames", 1):
                raise ValueError("预览帧号超出图片范围")
            source.seek(page - 1)
            source.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            image = ImageOps.exif_transpose(source).convert("RGBA")
    else:
        raise ValueError("视觉预览支持图片和 PDF 页面")
    image = image.convert("RGBA")
    background = Image.new("RGB", image.size, "white")
    background.paste(image, mask=image.getchannel("A"))
    stream = io.BytesIO()
    background.save(stream, format="PNG")
    mime = "image/png"
    if stream.tell() > office_limit("visual_png_bytes"):
        stream = io.BytesIO()
        background.save(stream, format="JPEG", quality=88)
        mime = "image/jpeg"
    return {
        "type": "file",
        "filename": f"page-{page}." + ("png" if mime == "image/png" else "jpg"),
        "mime": mime,
        "url": "data:" + mime + ";base64," + base64.b64encode(stream.getvalue()).decode("ascii"),
    }


def text_sample(text, limit=680):
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: limit // 2] + " … " + text[-limit // 2 :]


def values(row):
    return [text_sample(v, 110) if v is not None else None for v in list(row)[:12]]


def sample_file(path):
    path = Path(path)
    ext = path.suffix.lower()
    if ext == ".xlsx":
        import openpyxl
        from packages.adapters.office_worker import checked_archive

        checked_archive(path)
        book = openpyxl.load_workbook(path, read_only=True, data_only=False)
        try:
            visible = [s for s in book.worksheets if s.sheet_state == "visible"]
            sheets = []
            for sheet in visible[:4]:
                last = min(sheet.max_row or 1, office_limit("table_rows") + 1)
                positions = {1, 2, 3, (last + 1) // 2, last}
                sample = {
                    str(i): values(row)
                    for i, row in enumerate(
                        sheet.iter_rows(
                            max_row=last, max_col=min(12, sheet.max_column or 1), values_only=True
                        ),
                        1,
                    )
                    if i in positions
                }
                sheets.append(
                    {
                        "name": sheet.title,
                        "rows_including_header": sheet.max_row,
                        "columns": sheet.max_column,
                        "rows_sample": sample,
                    }
                )
            return {
                "format": "xlsx",
                "sheet_count": len(book.sheetnames),
                "visible_sheets": len(visible),
                "sheets": sheets,
            }
        finally:
            book.close()
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(path)
        n = len(reader.pages)
        pages = sorted({1, (n + 1) // 2, n}) if n else []
        return {
            "format": "pdf",
            "pages": n,
            "samples": [
                {"page": p, "text": text_sample(reader.pages[p - 1].extract_text() or "")}
                for p in pages
            ],
        }
    if ext == ".docx":
        from docx import Document
        from packages.adapters.office_worker import checked_archive

        checked_archive(path)
        doc = Document(path)
        return {
            "format": "docx",
            "paragraph_count": len(doc.paragraphs),
            "text": text_sample("\n".join(p.text for p in doc.paragraphs)),
            "table_count": len(doc.tables),
            "tables": [
                {
                    "rows": len(t.rows),
                    "sample": [values(c.text for c in row.cells) for row in t.rows[:2]],
                }
                for t in doc.tables[:3]
            ],
        }
    if ext == ".csv":
        try:
            return _csv_sample(path, "utf-8-sig")
        except UnicodeDecodeError:
            return _csv_sample(path, "gb18030")
    if ext in {".txt", ".md"}:
        from packages.adapters.office_worker import document_text

        t = document_text(path)
        return {"format": ext[1:], "characters": len(t), "text": text_sample(t)}
    return {"format": ext.lstrip("."), "bytes": path.stat().st_size}


def _csv_sample(path, encoding):
    sample, last, count = [], [], 0
    with path.open(encoding=encoding, newline="") as stream:
        for count, row in enumerate(csv.reader(stream), 1):
            last = values(row)
            if count <= 3:
                sample.append(last)
    return {"format": "csv", "rows_including_header": count, "first_rows": sample, "last_row": last}


def conversion_packet(tool, arguments, paths, artifacts, result):
    if not artifacts or tool in {"extract_archive", "bundle_files"}:
        return None
    targets = [
        a
        for a in artifacts
        if Path(a["path"]).suffix.lower() in {".xlsx", ".csv", ".txt", ".md", ".pdf", ".docx"}
    ]
    if not targets:
        return None

    def inspect(path):
        try:
            return sample_file(path)
        except Exception:
            return {"format": Path(path).suffix, "notice": "无法独立回读该样本"}

    inputs = []
    for key, value in paths.items():
        if key.endswith("file_id") or key == "file_ids":
            inputs.extend(value if isinstance(value, list) else [value])
    source = [inspect(p) for p in inputs[:4]] if tool != "redact_text" else []
    if not source and tool != "redact_text":
        for key in ("content", "title", "paragraphs", "headers", "rows", "sections"):
            if arguments.get(key):
                v = arguments[key]
                if isinstance(v, list):
                    source.append(
                        {
                            "field": key,
                            "count": len(v),
                            "sample": text_sample(v[:2]),
                            "last": text_sample(v[-1:], 200),
                        }
                    )
                else:
                    source.append({"field": key, "text": text_sample(v)})
    metrics = {
        k: v
        for k, v in result.items()
        if k
        in {
            "pages_converted",
            "total_pages",
            "table_count",
            "total_rows",
            "consolidated_rows",
            "continuation_groups",
            "text_lines",
            "warnings",
            "no_text_pages",
            "candidate_table_pages",
            "visual_pages",
            "ambiguous_pages",
        }
    }
    return {
        "tool": tool,
        "input_count": len(inputs),
        "output_count": len(targets),
        "input_samples": source,
        "output_samples": [{"name": a["name"], **inspect(a["path"])} for a in targets[:4]],
        "tool_metrics": metrics,
    }


def review_evidence(packets, budget):
    """Keep both sides of every sampled conversion in the review prompt."""
    count = len(packets)
    slots = min(count, max(1, budget // 900))
    indices = sorted({round(i * (count - 1) / max(1, slots - 1)) for i in range(slots)})
    lines = [f"共 {count} 项转换，以下抽取 {len(indices)} 项。"]
    for i in indices:
        packet = packets[i]
        per_side = max(60, (budget // len(indices) - 110) // 3)
        lines.append(
            f"转换 {i + 1} · "
            + packet["tool"]
            + f"（输入文件 {packet['input_count']}，产物 {packet['output_count']}，以下为抽样）"
        )
        for key, label in (
            ("input_samples", "原件"),
            ("output_samples", "产物"),
            ("tool_metrics", "工具统计"),
        ):
            lines.append(
                label
                + " "
                + text_sample(
                    json.dumps(packet[key], ensure_ascii=False, separators=(",", ":")), per_side
                )
            )
    return indices, "\n".join(lines)


def direct_conversion(message, preferred=()):
    """Only route unambiguous format changes. Instructions that alter content stay with the agent."""
    from packages.adapters.office_pdf import direct_pdf_request

    if direct_pdf_request(message, preferred):
        return [
            ("pdf_to_excel", {"file_id": f["id"], "filename": Path(f["name"]).stem + ".xlsx"})
            for f in message["files"]
        ]
    if message.get("skill") or not message.get("files"):
        return []
    aliases = {
        "pdf": "pdf",
        "excel": "xlsx",
        "xlsx": "xlsx",
        "csv": "csv",
        "word": "docx",
        "docx": "docx",
        "markdown": "md",
        "md": "md",
        "txt": "txt",
        "文本": "txt",
    }
    request = re.sub(r"[\s。，！!?？]", "", message["content"]).casefold()
    formats = "|".join(aliases)
    match = re.fullmatch(
        rf"(?:请帮我|请|帮我)?(?:把|将)?(?:附件中的|上传的|这份|这个|附件)?({formats})?(?:文档|文件|表格)?(?:转换成|转换为|转成|转为|转)({formats})(?:文件|文档|表格)?",
        request,
    )
    if not match:
        return []
    declared, target = match.groups()
    target = aliases[target]
    calls = []
    for file in message["files"]:
        name = Path(file["name"])
        source = name.suffix.lower().lstrip(".")
        if source == "pdf" and target == "xlsx" and not (set(preferred) - {"pdf_to_excel"}):
            if declared and aliases[declared] != source:
                return []
            calls.append(("pdf_to_excel", {"file_id": file["id"], "filename": name.stem + ".xlsx"}))
            continue
        if declared and aliases[declared] != source:
            return []
        if source in ("csv", "xlsx") and target in ("csv", "xlsx") and source != target:
            tool = "clean_table"
            args = {"file_id": file["id"], "preserve_layout": True, "trim": False}
        elif source == "pdf" and target == "txt":
            tool = "export_text"
            args = {"source_file_id": file["id"]}
        elif (
            source in ("docx", "md", "txt") and target in ("docx", "md", "txt") and source != target
        ):
            tool = "generate_document" if target == "docx" else "export_text"
            args = {"source_file_id": file["id"]}
            if target == "docx":
                args["title"] = ""
        else:
            return []
        if set(preferred) - {tool}:
            return []
        calls.append((tool, {**args, "filename": name.stem + "." + target}))
    return calls
