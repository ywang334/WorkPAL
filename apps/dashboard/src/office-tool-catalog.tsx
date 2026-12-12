import {CatalogSearch,Mark} from "./resource-library";
import {Icon} from "./workpal-chat";
import type { Tool } from "./office-api";
import { toolGroups } from "./office-tools-extra";

export const toolSummaries: Record<string, string> = {
  workbook_to_excel: "把 XLS、XLSB、XLSM、ODS、CSV、TSV、JSONL 或 Parquet 整理成 XLSX。",
  images_to_pdf: "按顺序合并照片和扫描件，自动适配横竖页面。",
  convert_images: "批量转换为 PNG、JPEG 或 WebP，调整尺寸和画质。",
  generate_qr: "将网址或文本制成二维码，自动回读核对。",
  read_codes: "批量读取图片中的二维码和条形码，可导出 Excel 清单。",
  pdf_to_excel: "将 PDF 表格整理为 Excel，合并匹配的续页并按需识别扫描页。",
  read_document: "读取 Word、文本和文本型 PDF，快速查看材料内容。",
  read_table: "查看 Excel、CSV 的工作表、字段和数据记录。",
  transform_table: "筛选、排序、分组汇总、去重，或匹配比较两张表。",
  validate_table: "检查必填项、数据类型、数值范围和重复记录。",
  calculate: "完成日常算术、求和、平均值等数值与统计计算。",
  date_calculate: "计算日期间隔，或按指定天数推算日期。",
  generate_document: "将正文、章节、列表和附表整理为可下载的 Word。",
  generate_spreadsheet: "填写或粘贴表格数据，生成 Excel 或 CSV 文件。",
  export_text: "将文字内容保存为 TXT 或 Markdown 文件。",
  process_pdf: "合并多份 PDF，提取指定页面，或调整页面方向。",
  merge_tables: "按字段名合并多份 Excel、CSV，可增加来源文件列。",
  clean_table: "清理文本空白、统一全角字符，转换 Excel 与 CSV。",
  process_text: "清理多余空白、按行去重，统计字符、汉字与单词。",
  compare_documents: "比较两版文稿，查看新增、删除内容并导出差异。",
  redact_text: "遮盖手机号、身份证号、邮箱及指定词语，分享前请复核。",
  workday_calculate: "推算工作日和截止日期，支持自行填写放假与补班日期。",
  bundle_files: "将多份办公材料整理为 ZIP，同名文件自动编号。",
  extract_archive: "解压 ZIP、RAR，下载文件或交给助手继续读取、分析。",
};

export function toolIcon(id:string){
  if (id==="generate_qr")return "qr";
  if (id==="read_codes")return "barcode";
  if (id==="convert_images"||id==="images_to_pdf")return "image";
  if (id==="calculate")return "calculator";
  if (id==="workday_calculate"||id==="date_calculate")return "calendar";
  if (id==="process_pdf"||id==="merge_tables")return "stack";
  if (id==="validate_table"||id==="redact_text")return "shield";
  if (/table|spreadsheet|excel/.test(id))return "table";
  if (/archive|bundle/.test(id))return "folder";
  if (/generate|export/.test(id))return "pencil";
  return "document";
}

export function ToolCatalog({ tools, search, group, busy, onSearch, onGroup, onOpen }: {
  tools: Tool[];
  search: string;
  group: string;
  busy: boolean;
  onSearch: (value: string) => void;
  onGroup: (value: string) => void;
  onOpen: (id: string) => void;
}) {
  const groups = Array.from(new Set(tools.map(t => toolGroups[t.id] ?? "其他工具")));
  const query = search.trim().toLowerCase();
  const filtered = tools.filter(t =>
    (group === "全部" || (toolGroups[t.id] ?? "其他工具") === group) &&
    (t.title + t.description + (toolSummaries[t.id] ?? "")).toLowerCase().includes(query),
  );
  return <section className="lib-page" aria-label="工具中心">
    <header className="lib-title"><div><h2>工具中心</h2></div></header>
    <div className="lib-filters"><CatalogSearch value={search} change={onSearch} label="搜索办公工具" hint="搜索工具名称或用途"/></div>
    <div className="lib-tabs" aria-label="工具分类">{["全部",...groups].map(g=><button key={g} aria-pressed={g===group} onClick={()=>onGroup(g)}>{g}</button>)}</div>
    {groups.map(g=>{const items=filtered.filter(t=>(toolGroups[t.id]??"其他工具")===g);return items.length>0&&<section key={g}>
      <h3 className="lib-group-title">{g}</h3><div className="lib-grid">{items.map(t=><article className="lib-item lib-tool" key={t.id} data-tool-id={t.id}>
        <button className="lib-item-main" disabled={busy} aria-label={"打开"+t.title} onClick={()=>onOpen(t.id)}>
          <Mark icon={toolIcon(t.id)}/><span><strong>{t.title}</strong><span className="lib-summary">{toolSummaries[t.id]??t.description}</span>{!t.enabled&&<small>管理员已停用</small>}</span><Icon name="chevron"/>
        </button></article>)}</div></section>;})}
    {!filtered.length&&<div className="lib-empty"><Mark icon="search"/><h3>没有匹配的工具</h3><button onClick={()=>{onGroup("全部");onSearch("");}}>清除筛选</button></div>}
  </section>;
}
