import React from "react";

export const toolGroups: Record<string, string> = {
  workbook_to_excel: "表格与数据",
  images_to_pdf: "图片与条码", convert_images: "图片与条码",
  generate_qr: "图片与条码", read_codes: "图片与条码",
  pdf_to_excel: "文档与 PDF",
  read_document: "文档与 PDF", generate_document: "文档与 PDF", process_pdf: "文档与 PDF",
  read_table: "表格与数据", transform_table: "表格与数据", validate_table: "表格与数据",
  generate_spreadsheet: "表格与数据", merge_tables: "表格与数据", clean_table: "表格与数据",
  process_text: "文本与隐私", compare_documents: "文本与隐私", redact_text: "文本与隐私", export_text: "文本与隐私",
  calculate: "计算与文件", date_calculate: "计算与文件", workday_calculate: "计算与文件", bundle_files: "计算与文件", extract_archive: "计算与文件",
};

type Props = {
  selected: string;
  values: Record<string, unknown>;
  update: (key: string, value: unknown) => void;
  fileField: (key: string, required?: boolean) => React.ReactNode;
  text: (key: string, placeholder?: string, multiline?: boolean) => React.ReactNode;
  multipleFiles: React.ReactNode;
};

export function ExtraToolFields({ selected, values, update, fileField, text, multipleFiles }: Props) {
  function choice(key: string, label: string, initial: string, options: string[][]) {
    return <label>{label}<select value={String(values[key] ?? initial)} onChange={e => update(key, e.target.value)}>
      {options.map(([value, title]) => <option key={value} value={value}>{title}</option>)}
    </select></label>;
  }
  function check(key: string, label: string, initial = false) {
    return <label className="of-check"><input type="checkbox" checked={Boolean(values[key] ?? initial)} onChange={e => update(key, e.target.checked)} />{label}</label>;
  }
  function source(prefix = "", title = "输入内容") {
    const mode = String(values[prefix + "source_mode"] ?? "text");
    return <fieldset className="of-tool-source"><legend>{title}</legend>
      {choice(prefix + "source_mode", "输入方式", "text", [["text", "粘贴文本"], ["file", "选择文档"]])}
      {mode === "text" ? text(prefix + "content", "填写文本内容", true) : fileField(prefix + "file_id", true)}
    </fieldset>;
  }
  if (selected === "workbook_to_excel") return <>
    <label>工作表名称（可选）<input value={String(values.sheet ?? "")}
      placeholder="留空转换所有工作表" onChange={e=>update("sheet",e.target.value)}/></label>
    {check("header", "突出首行表头，并启用筛选", true)}
    <p className="of-muted">按单元格的值转换，不保留原有格式、公式和宏。</p>
  </>;
  if (selected === "images_to_pdf") return <>
    {choice("paper","页面尺寸","auto",[["auto","A4，自动适配横竖方向"],["A4","A4，统一纵向"],["original","按原图尺寸"]])}
    <p className="of-muted">每张图片单独一页。需要调整顺序时，返回上一步移动文件。</p>
  </>;
  if (selected === "convert_images") return <>
    {choice("format","输出格式","png",[["png","PNG · 保留透明背景"],["jpeg","JPEG · 白色背景"],["webp","WebP · 保留透明背景"]])}
    <label>最长边（像素）<input type="number" min={0} placeholder="留空保留原尺寸" value={String(values.max_edge??"")}
      onChange={e=>update("max_edge",e.target.value===""?"":Number(e.target.value))}/></label>
    {values.format && values.format!=="png" ? <label>图片质量（1–100）<input type="number" min={1} max={100}
      value={String(values.quality??90)} onChange={e=>update("quality",e.target.value===""?"":Number(e.target.value))}/></label>:null}
    <p className="of-muted">等比缩小，原图较小时不放大。动图和多页图片只转换第一帧。</p>
  </>;
  if (selected === "generate_qr") return <>
    {text("content", "输入网址或需要编码的文本", true)}
    {choice("correction","纠错等级","M",[["M","标准 · 屏幕展示"],["Q","较高 · 打印材料"],["H","高 · 易磨损标签"]])}
  </>;
  if (selected === "read_codes") return <>
    {check("export_excel","同时导出 Excel 清单")}
    <p className="of-muted">只读取图片中的码值，不打开链接。请核对内容后使用。</p>
  </>;
  if (selected === "pdf_to_excel") return <>
    
    {text("pages", "例如 1-3,5；留空转换全部")}
    {choice("mode", "识别方式", "auto", [["auto", "自动：优先边框，尝试文本对齐"], ["lines", "仅识别有边框表格"], ["text-aligned", "按文本对齐识别列（需核对）"], ["text", "只导出逐页原文"]])}
    {text("filename", "PDF转换结果.xlsx")}
    <p className="muted">自动模式优先提取表格并合并可匹配的续页。扫描页按需使用视觉识别，识别范围见工作簿的「转换说明」。</p>
  </>;
  if (selected === "process_pdf") return <>
    {choice("operation", "页面操作", "merge", [["merge", "按顺序合并 PDF"], ["extract", "提取页面"], ["rotate", "旋转页面"]])}
    {multipleFiles}
    {values.operation !== undefined && values.operation !== "merge" && text("pages", "例如：1-3,5（留空为全部页面）")}
    {values.operation === "rotate" && choice("rotation", "顺时针旋转", "90", [["90", "90°"], ["180", "180°"], ["270", "270°"]])}
    {text("filename", "整理结果.pdf")}
  </>;
  if (selected === "merge_tables") return <>
    {multipleFiles}
    {choice("alignment", "字段对齐方式", "strict", [["strict", "严格匹配字段（顺序可不同）"], ["union", "按字段名取并集，缺少的值留空"]])}
    <label>来源列名称（留空不添加）<input value={String(values.source_column ?? "来源文件")} onChange={e => update("source_column", e.target.value)} /></label>
    {text("filename", "合并表格.xlsx（也支持 .csv）")}
  </>;
  if (selected === "clean_table") return <>
    {text("sheet")}{text("columns", "需要清洗的列名，以逗号分隔；留空为全部列")}
    {check("trim", "清除文本首尾空白", true)}{check("normalize_width", "统一全角字符与兼容字符")}
    {text("filename", "清洗结果.xlsx（改为 .csv 可转换格式）")}
  </>;
  if (selected === "process_text") return <>
    {source()}
    {choice("operation", "整理方式", "clean", [["clean", "清理首尾空白与多余空行"], ["deduplicate", "按行去重（同时清理空白与空行）"], ["statistics", "统计字符、汉字、英文单词与行数"]])}
    {values.operation !== "statistics" && check("normalize_width", "统一全角字符与兼容字符")}
    {text("filename", "文本整理.txt（也支持 .md）")}
  </>;
  if (selected === "compare_documents") return <>
    {source("", "原文")}{source("other_", "对照文稿")}{text("filename", "文稿差异.txt")}
  </>;
  if (selected === "redact_text") return <>
    {source()}
    <fieldset className="of-tool-source"><legend>需要遮盖的信息</legend>
      {[["phone", "大陆手机号"], ["id_card", "18 位身份证号"], ["email", "邮箱"], ["bank_card", "16–19 位银行卡号"]].map(([key, label]) => {
        const categories = (values.categories ?? ["phone", "id_card", "email"]) as string[];
        return <label className="of-check" key={key}><input type="checkbox" checked={categories.includes(key)} onChange={e => update("categories", e.target.checked ? [...categories, key] : categories.filter(c => c !== key))} />{label}</label>;
      })}
    </fieldset>
    {text("custom_terms", "每行一个需要遮盖的姓名、单位或其他词语", true)}
    <p className="of-muted">规则匹配可能漏报或误报，分享前请人工复核。输出为纯文本。</p>
    {text("filename", "脱敏文本.txt")}
  </>;
  if (selected === "workday_calculate") return <>
    {choice("operation", "计算方式", "difference", [["difference", "两个日期相差的工作日"], ["add_days", "增加／减少工作日，计算截止日期"]])}
    <label>起始日期<input type="date" required value={String(values.date ?? "")} onChange={e => update("date", e.target.value)} /></label>
    {(values.operation ?? "difference") === "difference" ? <label>结束日期<input type="date" required value={String(values.other_date ?? "")} onChange={e => update("other_date", e.target.value)} /></label> : <label>增加工作日数<input type="number" value={Number(values.days ?? 0)} onChange={e => update("days", Number(e.target.value))} /></label>}
    {text("holidays", "例如：2026-10-01，每行一个日期", true)}
    {text("working_dates", "例如：2026-10-10，每行一个日期", true)}
    <p className="of-muted">以周一至周五为基础，不含起始日、包含结束日。请自行填写放假与补班日期。</p>
  </>;
  if (selected === "bundle_files") return <>{multipleFiles}{text("filename", "办公材料.zip")}</>;
  if (selected === "extract_archive") return <>
    
    {choice("encoding", "文件名编码", "auto", [["auto","自动识别"],["gb18030","简体中文（GBK / GB18030）"],["big5","繁体中文（Big5）"],["cp437","DOS 西文（CP437）"],["cp1252","Windows 西文"],["utf-8","UTF-8"]])}
    <p className="of-muted">支持 ZIP、RAR 和 RAR5；解压当前一层，同名文件自动编号。暂不支持加密包和分卷包。</p>
  </>;
  return null;
}
