"""Typed, deterministic office tools shared by forms and the MCP dispatcher."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from packages.contracts.common import Model

from packages.workpal import configuration, office_limit


class ReadDocument(Model):
    file_id: str
    start: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=office_limit("read_chars"))] = 8000


class ReadTable(Model):
    file_id: str
    sheet: str | None = None
    columns: list[str] = []
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=office_limit("read_rows"))] = 30


class Filter(Model):
    column: str
    operator: Literal["eq", "ne", "gt", "ge", "lt", "le", "contains", "empty"] = "eq"
    value: str | float | int | None = None


class TransformTable(Model):
    file_id: str
    sheet: str | None = None
    operation: Literal["filter", "sort", "group", "deduplicate", "join", "compare"]
    columns: list[str] = []
    filters: list[Filter] = []
    aggregations: dict[str, Literal["sum", "mean", "min", "max", "count"]] = {}
    descending: bool = False
    other_file_id: str | None = None
    filename: str = "处理结果.xlsx"


class Rule(Model):
    column: str
    required: bool = False
    type: Literal["text", "number", "date"] | None = None
    minimum: float | None = None
    maximum: float | None = None
    unique: bool = False


class ValidateTable(Model):
    file_id: str
    sheet: str | None = None
    rules: list[Rule]


class Calculate(Model):
    expression: Annotated[str, Field(min_length=1, max_length=office_limit("expression_chars"))]


class DateCalculate(Model):
    operation: Literal["difference", "add_days"]
    date: str
    other_date: str | None = None
    days: Annotated[int, Field(ge=-office_limit("calendar_days"), le=office_limit("calendar_days"))] = 0


class Section(Model):
    kind: Literal["heading", "paragraph", "list", "table"]
    text: str = ""
    level: Annotated[int, Field(ge=1, le=3)] = 1
    items: list[str] = []
    rows: list[list[str | float | int | None]] = []


class GenerateDocument(Model):
    source_file_id: str | None = Field(default=None, description="按原文转换 TXT 或 Markdown 文件为 Word。")
    title: Annotated[str, Field(max_length=200)] = "文档"
    content: Annotated[str, Field(max_length=office_limit("document_chars"))] = Field(
        default="",
        description="要实际写入 Word 的完整正文，支持纯文本及 Markdown 标题、列表和表格。",
    )
    paragraphs: list[str] = []
    sections: list[Section] = []
    table_file_id: str | None = None
    template_file_id: str | None = None
    filename: str = "生成文档.docx"

    @model_validator(mode="after")
    def require_body(self):
        sections_have_text = any(
            (s.kind in ("heading", "paragraph") and s.text.strip())
            or (s.kind == "list" and any(item.strip() for item in s.items))
            or (
                s.kind == "table"
                and any(value is not None and str(value).strip() for row in s.rows for value in row)
            )
            for s in self.sections
        )
        if not (
            self.content.strip()
            or any(p.strip() for p in self.paragraphs)
            or sections_have_text
            or self.source_file_id
            or self.table_file_id
            or self.template_file_id
        ):
            raise ValueError(
                "Word 正文不能为空：请提供 content、paragraphs、sections 或有效附表／模板；标题不算正文"
            )
        return self


class GenerateSpreadsheet(Model):
    headers: list[str]
    rows: list[list[str | float | int | None]]
    filename: str = "生成表格.xlsx"


class ExportText(Model):
    source_file_id: str | None = Field(default=None, description="将已有 PDF、Word、Markdown 或 TXT 转为文本文件。")
    content: Annotated[str, Field(max_length=office_limit("document_chars"))] = ""
    filename: str = "结果.md"

    @model_validator(mode="after")
    def require_source(self):
        if not self.source_file_id and "content" not in self.model_fields_set:
            raise ValueError("请填写正文或选择源文件")
        return self


FileIds = Annotated[list[str], Field(min_length=1, max_length=office_limit("tool_files"))]


class ProcessPDF(Model):
    file_ids: FileIds
    operation: Literal["merge", "extract", "rotate"] = "merge"
    pages: Annotated[str, Field(max_length=office_limit("page_selector_chars"))] = Field(
        default="",
        description="页码从 1 开始，如 1-3,5；留空表示全部。提取/旋转只接受一份 PDF。合并按 file_ids 顺序。",
    )
    rotation: Literal[90, 180, 270] = 90
    filename: str = "整理结果.pdf"


class PDFToExcel(Model):
    file_id: str
    pages: Annotated[str, Field(max_length=office_limit("page_selector_chars"))] = Field(
        default="", description="页码从 1 开始，例如 1-3,5；留空转换全部。"
    )
    mode: Literal["auto", "lines", "text-aligned", "text"] = Field(
        default="auto", description="auto 优先边框、无边框时尝试文本对齐；lines 仅边框；text-aligned 同 auto；text 只导出逐页文本。"
    )
    filename: str = "PDF转换结果.xlsx"


class MergeTables(Model):
    file_ids: Annotated[list[str], Field(min_length=2, max_length=office_limit("tool_files"))]
    alignment: Literal["strict", "union"] = "strict"
    source_column: str = "来源文件"
    filename: str = "合并表格.xlsx"


class CleanTable(Model):
    preserve_layout: bool = Field(default=False, description="只转换文件格式，保留布局和空列，多个工作表转为单独的 CSV。")
    file_id: str
    sheet: str | None = None
    columns: list[str] = []
    trim: bool = True
    normalize_width: bool = False
    filename: str = "清洗结果.xlsx"


class TextInput(Model):
    content: Annotated[str, Field(max_length=office_limit("document_chars"))] = ""
    file_id: str | None = None

    @model_validator(mode="after")
    def require_source(self):
        if bool(self.content) == bool(self.file_id):
            raise ValueError("请填写文本或选择一份文档，二者选一")
        return self


class ProcessText(TextInput):
    operation: Literal["clean", "deduplicate", "statistics"] = "clean"
    normalize_width: bool = False
    filename: str = "文本整理.txt"


class CompareDocuments(TextInput):
    other_content: Annotated[str, Field(max_length=office_limit("compare_chars"))] = ""
    other_file_id: str | None = None
    filename: str = "文稿差异.txt"

    @model_validator(mode="after")
    def require_other(self):
        if bool(self.other_content) == bool(self.other_file_id):
            raise ValueError("请填写新版文本或选择新版文档，二者选一")
        return self


class RedactText(TextInput):
    categories: list[Literal["phone", "id_card", "email", "bank_card"]] = [
        "phone",
        "id_card",
        "email",
    ]
    custom_terms: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=office_limit("redaction_term_chars"))]], Field(max_length=office_limit("redaction_terms"))
    ] = []
    filename: str = "脱敏文本.txt"


class WorkdayCalculate(Model):
    operation: Literal["difference", "add_days"] = "difference"
    date: str
    other_date: str | None = None
    days: Annotated[int, Field(ge=-office_limit("calendar_days"), le=office_limit("calendar_days"))] = 0
    holidays: Annotated[list[str], Field(max_length=office_limit("calendar_exceptions"))] = []
    working_dates: Annotated[list[str], Field(max_length=office_limit("calendar_exceptions"))] = []


class BundleFiles(Model):
    file_ids: FileIds
    filename: str = "办公材料.zip"


class ExtractArchive(Model):
    file_id: str
    encoding: Literal["auto", "gb18030", "big5", "cp437", "cp1252", "utf-8"] = Field(
        default="auto", description="旧档案文件名编码。自动模式优先使用 Unicode，旧中文 ZIP 回退站点编码。"
    )


class ConvertWorkbook(Model):
    file_id: str
    sheet: str = Field(default="", description="指定工作表名称，留空保留所有工作表。")
    header: bool = Field(default=True, description="突出首行表头并开启筛选。")


class ImagesToPdf(Model):
    file_ids: FileIds
    paper: Literal["auto", "A4", "original"] = "auto"


class ConvertImage(Model):
    file_ids: FileIds
    format: Literal["png", "jpeg", "webp"] = "png"
    max_edge: int = Field(default=0, ge=0, description="最长边像素，0 保持原尺寸，只缩小不放大。")
    quality: int = Field(default=90, ge=1, le=100)


class GenerateQR(Model):
    content: str = Field(min_length=1, description="需要编码的文本或网址，保持原文。")
    correction: Literal["M", "Q", "H"] = "M"


class ReadCodes(Model):
    file_ids: FileIds
    export_excel: bool = False


SANDBOX_TOOLS = {
    "workbook_to_excel": (
        "数据文件转 Excel",
        "将 XLS、XLSB、XLSM、ODS、TSV、JSONL 或 Parquet 数据转为 XLSX。按值保留多张表，设置列宽和筛选，不保留公式或宏。",
        ConvertWorkbook,
    ),
    "images_to_pdf": (
        "图片转 PDF",
        "将多张照片、截图、扫描图片按顺序合成 PDF。按照片方向旋转，支持 A4 或原图尺寸。",
        ImagesToPdf,
    ),
    "convert_images": (
        "图片格式转换",
        "批量缩放、压缩图片或转换为 PNG、JPEG、WebP，保留长宽比。动图仅取首帧。",
        ConvertImage,
    ),
    "generate_qr": (
        "生成二维码",
        "将文本或网址编码为 PNG 二维码，生成后回读核对。不访问网址。",
        GenerateQR,
    ),
    "read_codes": (
        "识别二维码与条码",
        "从图片中批量识别二维码和一维条形码，可按文件名导出 Excel。只读取内容，不访问链接。",
        ReadCodes,
    ),
}


def unavailable_tools():
    return set() if configuration()["code_execution"]["enabled"] else set(SANDBOX_TOOLS)


TOOL_REGISTRY = {
    "pdf_to_excel": (
        "PDF 转 Excel",
        "直接将文本型 PDF 的表格和逐页原文写入 Excel，无需等待模型重写表格。"
        "匹配连续页表头与列位置，保留来源页和不确定处。自动模式可对扫描页使用视觉识别。",
        PDFToExcel,
    ),
    "read_document": (
        "读取文档",
        "分段读取 DOCX、TXT、Markdown、文本型 PDF；start 是字符偏移。",
        ReadDocument,
    ),
    "read_table": (
        "读取表格",
        "读取 XLSX/CSV，返回工作表列表 sheets、当前 sheet、字段和分页信息。"
        "标题行、合并单元格、空白或重复表头可按原始单元格读取（read_mode=cells），"
        "此时字段为 A/B 等列字母，row_numbers 为原始行号；不自动填充合并单元格。"
        "空工作表可按 sheets 选择其他 sheet；请按 next_offset 分页，不要把一页当成整份文件。",
        ReadTable,
    ),
    "transform_table": (
        "处理表格",
        "对完整表格进行筛选、排序、分组统计、去重、匹配或差异比较，输出 XLSX。分组时 columns 为分组列，aggregations 为统计列到统计方法的映射。",
        TransformTable,
    ),
    "validate_table": (
        "校验表格",
        "检查必填、类型、数值范围和唯一性；返回问题清单。",
        ValidateTable,
    ),
    "calculate": (
        "数值与统计计算",
        "计算受限表达式，支持算术及 sum、mean、min、max、round、abs，不执行程序代码。",
        Calculate,
    ),
    "date_calculate": (
        "日期计算",
        "计算两个 ISO 日期的相差天数，或给日期增加指定天数。",
        DateCalculate,
    ),
    "generate_document": (
        "生成 Word",
        "生成 Word（DOCX）。必须用 content 传入完整正文，或用 paragraphs/sections 传入正文块；标题不能代替正文。content 支持纯文本及 Markdown 标题、列表和表格。不要只在最终对话中写正文。可附表或使用 DOCX 模板；导出 Markdown 请用 export_text。",
        GenerateDocument,
    ),
    "generate_spreadsheet": (
        "生成表格",
        "根据 headers 和 rows 生成 XLSX 或 CSV；数据较大时使用 transform_table。",
        GenerateSpreadsheet,
    ),
    "export_text": ("导出文本", "将内容保存为 TXT 或 Markdown 文件，返回可下载文件。", ExportText),
    "process_pdf": (
        "PDF 合并与页面整理",
        "合并多份 PDF，或对一份 PDF 提取指定页面、旋转页面。支持扫描件页面操作，不提供 OCR；不接受加密 PDF。",
        ProcessPDF,
    ),
    "merge_tables": (
        "批量合并表格",
        "按所选顺序纵向合并多份 XLSX/CSV 的首张工作表，严格匹配字段或按字段名取并集；可增加来源列，输出 XLSX/CSV。",
        MergeTables,
    ),
    "clean_table": (
        "表格清洗与转换",
        "清理指定列或全部列的文本首尾空白，可统一全角字符；用输出文件名选择 XLSX 或 CSV。按值导出，不保留原样式或公式。",
        CleanTable,
    ),
    "process_text": (
        "文本整理与统计",
        "粘贴文本或选择文档，清理空白、按行去重或统计字数；输出 TXT/Markdown。统计不改原文，去重保留首次出现顺序。",
        ProcessText,
    ),
    "compare_documents": (
        "文稿版本对比",
        "对比两段文本或 DOCX/TXT/Markdown/文本型 PDF，按行标记新增和删除，导出差异 TXT。只比较文本内容。",
        CompareDocuments,
    ),
    "redact_text": (
        "常见信息脱敏",
        "按格式遮盖大陆手机号、18 位身份证号、邮箱、16–19 位银行卡号及指定词语，导出纯文本。规则匹配可能漏报或误报，请人工复核。",
        RedactText,
    ),
    "workday_calculate": (
        "工作日计算",
        "按周一至周五计算工作日差或截止日期；可手动提供放假日期和补班日期。不含内置节假日日历；区间不含起始日、包含结束日。",
        WorkdayCalculate,
    ),
    "bundle_files": (
        "文件打包",
        "将 多份当前任务可访问的办公文件按原文件名打包为 ZIP，同名自动编号；不解压输入文件。",
        BundleFiles,
    ),
    "extract_archive": (
        "解压文件",
        "解压 ZIP/RAR（含 RAR5）当前一层，返回 files 中真实文件的 id、name、下载地址，"
        "以及 members 中原目录路径与输出文件名的对应关系。"
        "解压后用返回的文件 id 调用 read_document/read_table 读取内容；嵌套压缩包可继续解压。"
        "不支持加密包、分卷包和链接。文件名重复时自动编号。",
        ExtractArchive,
    ),
    **SANDBOX_TOOLS,
}


def file_list_label(names):
    names = list(names)
    first = "、".join(f"「{name}」" for name in names[:2])
    return f"{first}等 {len(names)} 个文件" if len(names) > 2 else first


def tool_progress(tool, arguments, names):
    """Describe the operation using filenames resolved within the user's file scope."""
    files = file_list_label(names)
    subject = files or "输入的内容"
    if tool == "transform_table":
        action = {"filter":"筛选", "sort":"排序", "group":"分组统计", "deduplicate":"去重",
                  "join":"匹配", "compare":"比较"}[arguments["operation"]]
        return f"正在对{subject}的数据进行{action}"
    if tool == "process_pdf":
        return {"merge": f"正在合并{subject}", "extract": f"正在从{subject}提取指定页面",
                "rotate": f"正在旋转{subject}中的指定页面"}[arguments["operation"]]
    if tool == "clean_table" and arguments.get("preserve_layout"):
        target = "CSV" if arguments["filename"].lower().endswith(".csv") else "Excel"
        return f"正在将{subject}转换为 {target}"
    actions = {
        "workbook_to_excel": f"正在读取{subject}并整理为 Excel",
        "images_to_pdf": f"正在按顺序将{subject}合成为 PDF",
        "convert_images": f"正在调整{subject}的尺寸和格式",
        "generate_qr": "正在生成二维码并回读内容",
        "read_codes": f"正在识别{subject}中的二维码和条码",
        "pdf_to_excel": f"正在提取{subject}中的表格并写入 Excel",
        "read_document": f"正在读取{subject}的正文",
        "read_table": f"正在读取{subject}的表头和数据行",
        "validate_table": f"正在按校验规则检查{subject}的数据",
        "calculate": "正在计算表达式的结果",
        "date_calculate": "正在计算两个日期之间的天数" if arguments.get("operation") == "difference" else "正在按指定天数推算目标日期",
        "workday_calculate": "正在统计两个日期之间的工作日" if arguments.get("operation") == "difference" else "正在按工作日历推算目标日期",
        "generate_document": f"正在根据{subject}生成 Word 文档",
        "generate_spreadsheet": "正在将表头和数据行写入表格",
        "export_text": f"正在将{subject}导出为文本文件",
        "merge_tables": f"正在合并{subject}中的数据行",
        "clean_table": f"正在清洗{subject}中的表格数据",
        "process_text": {"clean": f"正在整理{subject}的文本格式", "deduplicate": f"正在去除{subject}中的重复行",
                         "statistics": f"正在统计{subject}的字数"}.get(arguments.get("operation")),
        "compare_documents": f"正在比对{subject}的文本差异",
        "redact_text": f"正在遮盖{subject}中的敏感信息",
        "bundle_files": f"正在将{subject}打包为 ZIP",
        "extract_archive": f"正在解压{subject}",
    }
    return actions.get(tool, f"正在使用「{TOOL_REGISTRY[tool][0]}」处理当前请求")


def validate_arguments(tool, arguments):
    from pydantic import ValidationError

    from packages.domain.core import DomainError

    if tool not in TOOL_REGISTRY:
        raise DomainError("UNKNOWN_TOOL", "工具不存在", 404)
    if tool in unavailable_tools():
        raise DomainError("TOOL_DISABLED", "此工具需要管理员启用代码隔离环境。", 409)
    try:
        return TOOL_REGISTRY[tool][2].model_validate(arguments).model_dump(mode="json")
    except ValidationError as exc:
        fields = ", ".join(
            ".".join(map(str, e["loc"])) or e["msg"].removeprefix("Value error, ")
            for e in exc.errors()[:8]
        )
        raise DomainError("INVALID_TOOL_ARGUMENTS", "请检查工具参数：" + fields, 422) from exc
