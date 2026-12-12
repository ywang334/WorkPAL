"""Small offline helpers importable only in WorkPAL's Python guest."""
import csv
import io
import json
import re
import unicodedata
from pathlib import Path

FONT = "/fonts/wqy-microhei.ttc"


class UserError(ValueError):
    pass


def read_text(path):
    """Keep original newlines. Prefer a BOM, UTF-8, then mainland Chinese encodings."""
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("gb18030")


def _table(path, sheet=""):
    """Yield (sheet name, rows) without promoting a title or header to column names."""
    path = Path(path)
    ext = path.suffix.lower()
    if ext in {".xls", ".xlsx", ".xlsm", ".xlsb", ".ods"}:
        from python_calamine import CalamineWorkbook
        with CalamineWorkbook.from_path(str(path)) as book:
            names = book.sheet_names
            if sheet and sheet not in names:
                raise UserError("工作表名称不存在，可选工作表为 " + "、".join(names))
            for name in [sheet] if sheet else names:
                yield name, book.get_sheet_by_name(name).to_python(skip_empty_area=False)
    elif ext in {".tsv", ".csv"}:
        yield path.stem, csv.reader(io.StringIO(read_text(path)), delimiter="\t" if ext == ".tsv" else ",")
    elif ext in {".jsonl", ".ndjson"}:
        rows = [json.loads(line) for line in read_text(path).splitlines() if line.strip()]
        if not rows or not all(isinstance(x, dict) for x in rows):
            raise UserError("JSONL 每个非空行需要包含一个对象。")
        keys = list(dict.fromkeys(k for row in rows for k in row))
        yield path.stem, [keys] + [[row.get(k) for k in keys] for row in rows]
    elif ext == ".parquet":
        import duckdb
        with duckdb.connect(config={"threads": 1}) as db:
            cur = db.execute("SELECT * FROM read_parquet(?)", [str(path)])
            yield path.stem, [[col[0] for col in cur.description], *cur.fetchall()]
    else:
        raise UserError("请选择 Excel、ODS、TSV、CSV、JSONL 或 Parquet 数据文件。")


def tables(path, sheet=""):
    """Get raw values as {sheet name: rows}, preserving duplicate and blank headers."""
    return {name: list(rows) for name, rows in _table(path, sheet)}


def save_excel(data, filename="结果.xlsx", header=True):
    """Write a DataFrame or a dict of DataFrames or raw rows into a styled workbook."""
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.utils import get_column_letter
    import datetime
    import math
    import itertools
    book = Workbook()
    book.remove(book.active)
    counts = []
    for sheet_name, rows in (data if isinstance(data, dict) else {"结果": data}).items():
        if hasattr(rows, "itertuples"):
            import pandas as pd
            rows = rows.astype(object).where(pd.notna(rows), None)
            rows = itertools.chain([list(rows.columns)], rows.itertuples(index=False, name=None))
        title = re.sub(r"[\[\]:*?/\\]", "_", str(sheet_name)).strip("'")[:31] or "工作表"
        base, serial = title, 1
        while title.casefold() in (s.casefold() for s in book.sheetnames):
            serial += 1
            title = base[:23] + "_" + str(serial)
        ws = book.create_sheet(title)
        ws.sheet_view.showGridLines = False
        widths = {}
        head = PatternFill("solid", fgColor="1D5068")
        stripe = PatternFill("solid", fgColor="EAF3F6")
        font = Font(bold=True, color="FFFFFF")
        align = Alignment(vertical="center", wrap_text=True)
        count = 0
        for count, row in enumerate(rows, 1):
            cells = []
            for i, v in enumerate(row, 1):
                if isinstance(v, (dict, list, tuple)):
                    v = json.dumps(v, ensure_ascii=False, default=str)
                if isinstance(v, (datetime.datetime, datetime.time)) and v.tzinfo is not None:
                    v = v.isoformat()
                if (type(v) is int and abs(v) >= 10**15) or (isinstance(v, float) and not math.isfinite(v)):
                    v = str(v)
                if isinstance(v, str) and len(v) > 32767:
                    raise UserError("有单元格超过 Excel 的 32767 字符上限。请拆分该字段。")
                cell = WriteOnlyCell(ws, v)
                if isinstance(v, str):
                    cell.data_type = "s"
                if count == 1 and header:
                    cell.fill, cell.font, cell.alignment = head, font, align
                elif count % 2 == 0:
                    cell.fill = stripe
                if count <= 240 and v is not None:
                    length = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in str(v)[:80])
                    widths[i] = max(widths.get(i, 12), min(length + 4, 62))
                cells.append(cell)
            if len(cells) > 16384 or count > 1048576:
                raise UserError("行数或列数超过 Excel 单表容量。请拆分工作表。")
            ws.append(cells)
        if count and header:
            ws.freeze_panes = "A2"
            ws.row_dimensions[1].height = 26
            ws.auto_filter.ref = ws.dimensions
        for pos, width in widths.items():
            ws.column_dimensions[get_column_letter(pos)].width = width
        counts.append(count)
    if not counts or not any(counts):
        raise UserError("没有可导出的数据。")
    book.save(filename)
    book.close()
    with open(filename, "rb") as f:
        checked = load_workbook(f, read_only=True)
        try:
            if len(checked.worksheets) != len(counts):
                raise UserError("回读时工作表数量不匹配。")
            for ws, n in zip(checked.worksheets, counts):
                if n and sum(1 for _ in ws.values) != n:
                    raise UserError("回读时工作表行数不匹配。")
        finally:
            checked.close()
    return counts


def _workbook(inputs, sheet, header):
    path = Path(inputs[0])
    counts = save_excel(tables(path, sheet), path.stem[:65] + ".xlsx", header)
    return f"已导出 {len(counts)} 张工作表，共 {sum(counts)} 行（含表头）。按值转换，不保留原格式、公式或宏。"


def _image(path, frame=0):
    from PIL import Image, ImageOps
    with Image.open(path) as source:
        source.seek(frame)
        return ImageOps.exif_transpose(source).convert("RGBA")


def _white(image):
    from PIL import Image
    output = Image.new("RGB", image.size, "white")
    output.paste(image, mask=image.getchannel("A"))
    return output


def _pdf(inputs, paper):
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.utils import ImageReader
    from PIL import Image
    from pypdf import PdfReader
    out = "图片合并.pdf"
    pdf = Canvas(out, pageCompression=1)
    pages = 0
    for path in inputs:
        with Image.open(path) as source:
            frames = source.n_frames if source.format == "TIFF" else 1
        for frame in range(frames):
            image = _white(_image(path, frame))
            w, h = image.size
            width, height = (w, h) if paper == "original" else (
                landscape(A4) if paper == "auto" and w > h else A4)
            scale = min(width / w, height / h)
            pdf.setPageSize((width, height))
            pdf.drawImage(ImageReader(image), (width - scale*w)/2, (height - scale*h)/2,
                          width=scale*w, height=scale*h)
            pdf.showPage()
            pages += 1
    pdf.save()
    if len(PdfReader(out).pages) != pages:
        raise UserError("PDF 页数核对失败。")
    return f"已按所选顺序生成 {pages} 页 PDF。"


def _convert(inputs, format, max_edge, quality):
    from PIL import Image
    for pos, path in enumerate(inputs, 1):
        image = _image(path)
        if max_edge:
            image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        if format == "jpeg":
            image = _white(image)
        ext = "jpg" if format == "jpeg" else format
        name = f"{pos:03d}-{Path(path).stem[:65]}.{ext}"
        image.save(name, **({"quality": quality} if format != "png" else {}))
        with Image.open(name) as check:
            check.verify()
    return f"已转换 {len(inputs)} 张图片。"


def _qr(inputs, content, correction):
    import qrcode
    import zxingcpp
    from PIL import Image
    from qrcode.exceptions import DataOverflowError
    if not content.strip():
        raise UserError("请输入需要编码的文本或网址。")
    qr = qrcode.QRCode(error_correction=getattr(qrcode.constants, "ERROR_CORRECT_"+correction))
    qr.add_data(content.encode("utf-8"), optimize=0)
    try:
        qr.make_image().save("二维码.png")
    except (ValueError, DataOverflowError):
        raise UserError("内容超过二维码容量，请缩短文本或降低纠错等级。")
    with Image.open("二维码.png") as image:
        result = zxingcpp.read_barcode(image.convert("RGB"))
        if not result or result.bytes != content.encode("utf-8"):
            raise UserError("二维码回读未通过。请缩短内容后再试。")
    return "已生成二维码，回读内容与输入一致。"


def _decode(inputs, export_excel):
    import zxingcpp
    rows = [["文件名", "类型", "内容"]]
    found = 0
    for path in inputs:
        codes = zxingcpp.read_barcodes(_white(_image(path)))
        name = Path(path).name
        if not codes:
            rows.append([name, "未识别", ""])
        for code in codes:
            rows.append([name, str(code.format), code.text])
            found += 1
    if export_excel:
        save_excel({"识别结果": rows}, "条码识别.xlsx")
    return f"共识别 {found} 个码。\n" + "\n".join(" · ".join(row) for row in rows[1:])


def run_preset(name, inputs, options):
    return {
        "workbook_to_excel": _workbook, "images_to_pdf": _pdf, "convert_images": _convert,
        "generate_qr": _qr, "read_codes": _decode,
    }[name](inputs, **options)
