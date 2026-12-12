"""Deterministic, bounded PDF extraction: table cells never travel through the LLM."""
import re
from pathlib import Path

from packages.workpal import office_limit


def direct_pdf_request(message, preferred_tools=()):
    """Only the plain conversion command; custom extraction stays with the agent."""
    if message.get("skill") or set(preferred_tools) - {"pdf_to_excel"}:
        return False
    content = re.sub(r"[\s，。！!？?、\"'“”]", "", message.get("content", "")).lower()
    files = message.get("files", [])
    return bool(files) and all(f.get("name", "").lower().endswith(".pdf") for f in files) and bool(
        re.fullmatch(r"(?:请|帮我|请帮我)?(?:把|将)?(?:这个|这份|附件中的|附件|上传的|这些)?"
                     r"pdf(?:文件|文档)?(?:转换成|转换为|转成|转为|转换|转)(?:excel|xlsx)(?:文件|表格)?", content)
    )


def pdf_to_excel(arguments, paths, output):
    import pdfplumber
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.cell import WriteOnlyCell
    from packages.adapters.office_sheet import style_sheet

    from packages.adapters.office_extra_worker import selected_pages

    path = Path(paths["file_id"])
    if path.suffix.lower() != ".pdf":
        raise ValueError("PDF 转 Excel 只接受 PDF 文件")
    mode = arguments.get("mode", "auto")
    workbook = Workbook()
    summary = workbook.active
    summary.title = "转换说明"
    summary.append(["页码", "识别表格数", "原文行数", "图片数", "检查说明"])
    raw = workbook.create_sheet("逐页原文")
    raw.append(["PDF页码", "原文行号", "文本分段", "原文（保留文本，不识别图片）"])
    table_count = text_lines = text_chars = cells = 0
    image_pages, no_text_pages, fallback_pages = [], [], []

    def cell(value):
        nonlocal cells
        cells += 1
        if cells > office_limit("pdf_cells"):
            raise ValueError("提取结果超过配置的单元格数，请按页码分段转换")
        if value is None:
            return None
        value = ILLEGAL_CHARACTERS_RE.sub("", str(value))
        if len(value) > 32767:
            raise ValueError("单个表格单元格超过 Excel 的 32767 字符上限，请检查 PDF 或改用逐页文本模式")
        # Store PDF values as literal text, including formulas, dates and leading zeros.
        return value

    def append(sheet, values):
        cells_to_write = []
        for value in values:
            entry = WriteOnlyCell(sheet, value=cell(value))
            if entry.data_type == "f":
                entry.data_type = "s"
            cells_to_write.append(entry)
        sheet.append(cells_to_write)

    scan_candidates = []
    recognized = arguments.get("_visual_pages", {})
    groups = []
    previous = None
    with pdfplumber.open(path) as pdf:
        if pdf.doc.encryption is not None:
            raise ValueError("暂不支持加密 PDF，请提供已解密的副本")
        pages = selected_pages(arguments.get("pages", ""), len(pdf.pages))
        if len(pages) > office_limit("pdf_pages"):
            raise ValueError("单次转换超过配置的页数，请指定页码范围分段转换")
        for index in pages:
            page = pdf.pages[index]
            page_number = index + 1
            try:
                text = page.extract_text(layout=False) or ""
                text_chars += len(text)
                if text_chars > office_limit("pdf_text_chars"):
                    raise ValueError("提取文本超过配置的字符数，请按页码分段转换")
                reading = recognized.get(str(page_number), {})
                visual_text = reading.get("text", "")
                lines = text.splitlines()
                if visual_text:
                    original_lines = set(lines)
                    lines += [line for line in visual_text.splitlines() if line not in original_lines]
                for number, line in enumerate(lines, 1):
                    for part, offset in enumerate(range(0, max(len(line), 1), 30000), 1):
                        append(raw, [page_number, number, part, line[offset:offset + 30000]])
                text_lines += len(lines)
                pictures = len(page.images)
                if pictures:
                    image_pages.append(page_number)
                if not text.strip():
                    no_text_pages.append(page_number)
                    if pictures or page.curves or page.rects or page.lines:
                        scan_candidates.append(page_number)
                tables, method = [], ""
                found = []
                if mode != "text":
                    for region in ([] if mode == "text-aligned" else page.find_tables()):
                        rows = region.extract()
                        if len(rows)>=2 and max(map(len, rows), default=0)>=2:
                            tables.append(rows)
                            found.append(region)
                    method = "按边框识别；合并单元格保留空值，须核对跨页续表"
                    if not tables and mode in ("auto", "text-aligned") and text.strip():
                        candidates = page.extract_tables({"vertical_strategy": "text", "horizontal_strategy": "text",
                                                          "min_words_vertical": 3, "min_words_horizontal": 1})
                        tables = [t for t in candidates if len([r for r in t if any(r)]) >= 3
                                  and max(map(len, t), default=0) >= 2]
                        if tables:
                            fallback_pages.append(page_number)
                            method = "按文本对齐推测列，属于候选表格，必须与逐页原文核对"
                # A scanned body can have a selectable page number or letterhead.
                if text.strip() and len(text.strip()) < 80 and not tables and any(
                    float(pic.get("width") or 0) * float(pic.get("height") or 0) >
                    .55 * float(page.width) * float(page.height) for pic in page.images
                ):
                    scan_candidates.append(page_number)
                if reading:
                    tables, found = reading.get("tables", []), []
                    method = "按原页图像识别；无法判读的内容留空"
                for number, table in enumerate(tables, 1):
                    if table_count >= office_limit("pdf_tables"):
                        raise ValueError("单次导出超过配置的表格数，请按页码分段转换")
                    sheet = workbook.create_sheet(f"第{page_number}页_表{number}")
                    for row in table:
                        append(sheet, row)
                    style_sheet(sheet)
                    if found:
                        region = found[number-1]
                        header = tuple(re.sub(r"\s+", "", str(v or "")).casefold() for v in table[0])
                        # Compare physical columns as well as repeated headings. A new caption separates tables.
                        columns = tuple(round(float(c.bbox[0]),1) for c in region.columns)
                        above = page.crop((page.bbox[0], page.bbox[1], page.bbox[2], region.bbox[1])).extract_text() if region.bbox[1]>page.bbox[1]+1 else ""
                        captions = [line.strip() for line in (above or "").splitlines() if line.strip() and
                                    not re.fullmatch(r"(?:page\s*|第\s*)?\d+(?:\s*[/共]\s*\d+)?\s*页?",line.strip(),re.I)]
                        caption = captions[-1] if captions else ""
                        continues = (number==1 and previous and previous["page"]==page_number-1 and
                                     header==previous["header"] and sum(bool(x) for x in header)>=2 and
                                     any(any(ch.isalpha() for ch in x) for x in header) and
                                     len(columns)==len(previous["columns"]) and
                                     all(abs(x-y)<=3 for x,y in zip(columns,previous["columns"])) and
                                     (not caption or caption==previous["caption"]))
                        if not continues:
                            groups.append([])
                        groups[-1].append(sheet)
                        previous = {"page":page_number,"header":header,"columns":columns,
                                    "caption":caption or (previous["caption"] if continues else "")}
                    else:
                        previous = None
                    table_count += 1
                notes = [method] if tables else ["未识别表格，已将可提取文本写入逐页原文"]
                if reading:
                    notes.append(reading.get("note") or "本页使用视觉识别，请对照原页")
                elif pictures:
                    notes.append("含图片：图片内容未识别或嵌入，需对照原 PDF")
                if not text.strip() and not reading:
                    notes.append("本页无可提取文本：可能是扫描页、空白页或文字编码异常；未做 OCR")
                append(summary, [page_number, len(tables), len(lines), pictures, "；".join(notes)])
            finally:
                page.close()
        total_pages = len(pdf.pages)
    if arguments.get("_inspect_scans") and scan_candidates:
        workbook.close()
        return {"_scan_pages":scan_candidates}, []
    if not text_chars and not any(r.get("tables") or r.get("text") for r in recognized.values()):
        if recognized:
            reason = next((r.get("note") for r in recognized.values() if r.get("note")), "图像中未识别到可读表格或正文")
            raise ValueError("没有可提取文本，视觉识别未获得可用内容：" + reason)
        raise ValueError("所选页面没有可提取文本，不能完成文本型 PDF 转 Excel；请先 OCR 或提供文本型 PDF")
    consolidated = []
    consolidated_rows = 0
    ambiguous_pages = []
    joined_fragments = 0
    for group in groups:
        if len(group)<2:
            continue
        combined = workbook.create_sheet(f"连续表{len(consolidated)+1}",len(consolidated))
        written = 0
        for position, source in enumerate(group):
            start = 1 if position==0 else 2
            rows = source.iter_rows(min_row=start, values_only=True)
            for index, row in enumerate(rows):
                if position and index == 0 and not row[0] and any(row[1:]):
                    page_number = int(re.search(r"第(\d+)页", source.title)[1])
                    populated = [col for col, value in enumerate(row, 1) if value]
                    if len(populated) == 1:
                        column = populated[0]
                        previous_cell = combined.cell(written, column)
                        fragment = str(row[column-1])
                        # Only a discretionary hyphen or an explicit continuation marker licenses joining a cell.
                        explicit = re.match(r"^(?:[（(]续[）)]|\[continued\])\s*", fragment, re.I)
                        previous_value = str(previous_cell.value or "")
                        if previous_value and (previous_value.endswith("\u00ad") or explicit):
                            previous_cell.value = previous_value.rstrip("\u00ad") + (fragment[explicit.end():] if explicit else fragment)
                            previous_cell.data_type = "s"
                            joined_fragments += 1
                            continue
                    ambiguous_pages.append(page_number)
                append(combined,row)
                written += 1
            source.sheet_state = "hidden"
        consolidated_rows += combined.max_row-1
        style_sheet(combined)
        consolidated.append(combined.title)
    for sheet in (summary, raw):
        style_sheet(sheet)
    primary = next((s for s in workbook.worksheets if s.sheet_state == "visible" and s not in (summary, raw)), None)
    workbook.active = primary or (raw if text_lines else summary)
    summary.column_dimensions["E"].width = 95
    raw.column_dimensions["D"].width = 100
    filename = Path(arguments.get("filename", "PDF转换结果.xlsx").replace("\\", "/")).stem[:100]
    filename = re.sub(r"[\x00-\x1f]", "", filename) or "PDF转换结果"
    destination = output / "pdf-result.xlsx"
    workbook.save(destination)
    workbook.close()
    message = f"已转换 {len(pages)}/{total_pages} 页，导出 {table_count} 张表和 {text_lines} 行逐页原文。"
    if consolidated:
        message += f"连续页表头和列位置匹配，已整理为 {len(consolidated)} 张连续表，共 {consolidated_rows} 行数据；表内保留重复业务记录。"
    if not table_count:
        message += "未识别到可靠表格，本次为逐页文本工作簿，请使用原文核对并选择其他识别方式。"
    if joined_fragments:
        message += f"依据显式续接标记还原了 {joined_fragments} 个跨页单元格。"
    if ambiguous_pages:
        message += "第 " + "、".join(map(str, ambiguous_pages)) + " 页页首有空主列，已保留原行供核对。"
    if fallback_pages:
        message += "部分表格按文本对齐推测列，须人工核对。"
    if recognized:
        message += f"已按图像识别 {sum(bool(r.get('tables') or r.get('text')) for r in recognized.values())}/{len(recognized)} 个扫描页，逐页覆盖及不确定处见转换说明。"
    elif image_pages or no_text_pages:
        message += "部分页含图片或无可提取文本，未做 OCR；详见转换说明，不能视为整份内容完整识别。"
    return {"text": message, "pages_converted": len(pages), "total_pages": total_pages,
            "table_count": table_count, "continuation_groups":len(consolidated), "consolidated_rows":consolidated_rows, "text_lines": text_lines, "image_pages": image_pages,
            "ambiguous_pages":ambiguous_pages, "visual_pages": list(map(int, recognized)), "no_text_pages": no_text_pages, "candidate_table_pages": fallback_pages,
            "requires_review": True}, [{"path": str(destination), "name": filename + ".xlsx"}]
