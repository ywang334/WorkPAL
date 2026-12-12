import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ExtraToolFields } from "./office-tools-extra";
import {Mark} from "./resource-library";
import {Icon, attachmentFormats} from "./workpal-chat";
import {ExecutionProgress} from "./execution-progress";
import { ToolCatalog,toolIcon,toolSummaries } from "./office-tool-catalog";
import {
  officeApi,
  FileCards,
  ReviewNote,
  executionLabels,
  terminal,
  type Execution,
  type OfficeFile,
  type Tool,
} from "./office-api";

export function ExecutionCard({
  execution,
  onCancel,
}: {
  execution: Execution;
  onCancel?: () => void;
}) {
  const active = !terminal.has(execution.status);
  const result = execution.result ?? {};
  return (
    <section className="of-execution" aria-live="polite">
      <div className="of-row">
        {active ? <div><ExecutionProgress key={execution.id} run={execution}/></div> : <strong>{executionLabels[execution.status]}</strong>}
        {!terminal.has(execution.status) && onCancel && (
          <button onClick={onCancel}>取消任务</button>
        )}
      </div>
      {execution.error && (
        <p className="error" role="alert">
          {execution.error} 请核对已有结果，需要时可调整输入后重新提交。
        </p>
      )}
      {(execution.kind === "tool" || execution.status !== "succeeded") && (
        <FileCards files={execution.files} />
      )}
      {typeof result.value === "number" && (
        <div className="of-number">{result.value}</div>
      )}
      {typeof result.days === "number" && <p>相差 {result.days} 天</p>}
      {typeof result.date === "string" && <p>计算结果：{result.date}</p>}
      {typeof result.text === "string" && (
        <pre className="of-text-preview">{result.text}</pre>
      )}
      {Array.isArray(result.members) && result.members.length > 0 && (
        <div className="of-table-scroll">
          <table>
            <thead><tr><th>压缩包内路径</th><th>解压后文件名</th><th>大小（字节）</th></tr></thead>
            <tbody>{(result.members as {source_path: string; name: string; size: number}[]).map((member, index) => (
              <tr key={index}><td>{member.source_path}</td><td>{member.name}</td><td>{member.size}</td></tr>
            ))}</tbody>
          </table>
        </div>
      )}
      {typeof result.issue_count === "number" && (
        <p>
          {result.valid ? "校验通过" : "发现 " + result.issue_count + " 项问题"}
        </p>
      )}
      {Array.isArray(result.issues) && result.issues.length > 0 && (
        <div className="of-table-scroll">
          <table>
            <thead>
              <tr>
                <th>行号</th>
                <th>字段</th>
                <th>问题</th>
              </tr>
            </thead>
            <tbody>
              {(
                result.issues as {
                  row: number;
                  column: string;
                  issue: string;
                }[]
              ).map((r, i) => (
                <tr key={i}>
                  <td>{r.row}</td>
                  <td>{r.column}</td>
                  <td>{r.issue}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {Array.isArray(result.headers) && Array.isArray(result.rows) && (
        <>
          <p>共 {String(result.total_rows)} 行，以下为本次返回内容</p>
          <div className="of-table-scroll">
            <table>
              <thead>
                <tr>
                  {(result.headers as string[]).map((h) => (
                    <th key={h}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {(result.rows as Record<string, unknown>[]).map((r, i) => (
                  <tr key={i}>
                    {(result.headers as string[]).map((h) => (
                      <td key={h}>{String(r[h] ?? "")}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      {Array.isArray(result.warnings) &&
        (result.warnings as string[]).map((w) => (
          <p className="of-muted" key={w}>
            {w}
          </p>
        ))}
      <ReviewNote review={result.review}/>
      {!active && <ExecutionProgress key={execution.id} run={execution}/>}
    </section>
  );
}

const labels: Record<string, string> = {
  file_id: "输入文件",
  other_file_id: "另一份表格",
  template_file_id: "Word 模板（可选）",
  table_file_id: "附加表格（可选）",
  sheet: "工作表名称（留空使用首张）",
  offset: "起始行（从 0 开始）",
  limit: "读取数量",
  start: "起始字符（从 0 开始）",
  filename: "输出文件名",
  title: "文档标题",
  content: "文本内容",
  expression: "计算表达式",
  date: "起始日期",
  other_date: "结束日期",
  days: "增加天数",
  columns: "分组／排序／匹配字段",
  headers: "表头字段",
  other_content: "对照文本",
  pages: "页码范围",
  custom_terms: "指定词语（可选）",
  holidays: "放假日期（可选）",
  working_dates: "补班日期（可选）",
};

function fileFormats(tool: string, field: string) {
  if (tool === "pdf_to_excel" || tool === "process_pdf") return ".pdf";
  if (tool === "extract_archive") return ".zip,.rar";
  if (field === "template_file_id") return ".docx";
  if (field === "table_file_id" || tool.includes("table")) return ".xlsx,.csv";
  if (tool === "bundle_files") return attachmentFormats;
  if (tool === "workbook_to_excel") return ".xls,.xlsb,.xlsm,.ods,.csv,.tsv,.jsonl,.ndjson,.parquet";
  if (["images_to_pdf","convert_images","read_codes"].includes(tool)) return ".png,.jpg,.jpeg,.webp,.gif,.bmp,.tif,.tiff";
  return ".docx,.txt,.md,.pdf";
}

function acceptsFile(name:string, accept:string) {
  return accept.split(",").some(ext=>name.toLowerCase().endsWith(ext));
}

function FileUpload({accept, multiple=false, disabled, large, choose}:{
  accept:string; multiple?:boolean; disabled:boolean; large:boolean; choose:(files:File[])=>void;
}) {
  const [drag,setDrag]=useState(false);
  return <label className={"of-upload-button"+(large?" wp-drop-area":"")+(drag?" is-dragging":"")}
    onDragOver={e=>{
      if (!e.dataTransfer.types.includes("Files"))return;
      e.preventDefault();
      e.dataTransfer.dropEffect=disabled?"none":"copy";
      setDrag(!disabled);
    }}
    onDragLeave={()=>setDrag(false)}
    onDrop={e=>{
      e.preventDefault();
      setDrag(false);
      if (!disabled)choose(Array.from(e.dataTransfer.files));
    }}>
    <Icon name="upload"/><span>{large?"点击上传或拖入文件":"上传文件"}</span>
    {large&&accept.split(",").length<6&&<small>{accept.replace(/\./g,"").replace(/,/g,"、").toUpperCase()}</small>}
    <input type="file" aria-label="上传文件" accept={accept} multiple={multiple} disabled={disabled}
      onChange={e=>{choose(Array.from(e.target.files??[]));e.target.value="";}}/>
  </label>;
}

export function ToolWorkspace({
  limits,
  tools,
  files,
  onFiles,
  isAdmin,
  onRefresh,
}: {
  limits: Record<string,number>;
  tools: Tool[];
  files: OfficeFile[];
  onFiles: (files: OfficeFile[]) => void;
  isAdmin: boolean;
  onRefresh: () => Promise<void>;
}) {
  const toolRoute=()=>location.hash.match(/^#tools\/([^/]+)$/)?.[1];
  const [selected, setSelected] = useState(()=>toolRoute()??tools[0]?.id??"read_document"),
    [values, setValues] = useState<Record<string, unknown>>({});
  const [search, setSearch] = useState("");
  const [catalog, setCatalog] = useState(()=>!toolRoute()), [group, setGroup] = useState("全部");
  const workspace = useRef<HTMLDivElement>(null), catalogScroll = useRef(0), hasOpened = useRef(false);
  const [execution, setExecution] = useState<Execution | null>(null),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  const [options,setOptions]=useState(false);
  const [uploading,setUploading]=useState("");
  const multiSource=["process_pdf","merge_tables","bundle_files","images_to_pdf","convert_images","read_codes"].includes(selected);
  const fileSource=multiSource||["pdf_to_excel","read_document","read_table","transform_table","validate_table","extract_archive","clean_table","workbook_to_excel"].includes(selected);
  const intake=fileSource&&!options;
  function goBack(){
    history.replaceState(null,"","#tools"); setCatalog(true);
  }
  useEffect(()=>{
    const sync=()=>{const id=toolRoute();if(id)setSelected(id);setCatalog(!id);};
    window.addEventListener("hashchange",sync);return()=>window.removeEventListener("hashchange",sync);
  },[]);
  const tool = tools.find((t) => t.id === selected);
  async function toggleTool() {
    if(!tool || busy)return;
    setBusy(true);
    setError("");
    try {
      await officeApi("/tools/"+tool.id,{enabled:!tool.enabled},"PATCH");
      await onRefresh();
    } catch(e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const update = (key: string, value: unknown) =>
    setValues((old) => ({ ...old, [key]: value }));
  useLayoutEffect(() => {
    if (!hasOpened.current) return;
    const pane = workspace.current?.closest(".of-content");
    if (pane) pane.scrollTop = catalog ? catalogScroll.current : 0;
    const focus = catalog
      ? workspace.current?.querySelector<HTMLButtonElement>(`[data-tool-id="${selected}"] button`)
      : workspace.current?.querySelector<HTMLHeadingElement>(".of-tool-body h2");
    focus?.focus({ preventScroll: true });
  }, [catalog, selected]);
  function openTool(id: string) {
    catalogScroll.current = workspace.current?.closest(".of-content")?.scrollTop ?? 0;
    hasOpened.current = true;
    history.pushState(null,"","#tools/"+encodeURIComponent(id));
    if(id===selected && !busy && (!execution || terminal.has(execution.status))){
      setValues({}); setOptions(false); setExecution(null); setError("");
    }
    setSelected(id);
    setCatalog(false);
  }
  useEffect(() => {
    setValues({});
    setOptions(false);
    setExecution(null);
    setError("");
  }, [selected]);
  useLayoutEffect(()=>{
    if(catalog)return;
    const pane=workspace.current?.closest(".of-content");
    if(pane)pane.scrollTop=0;
  },[catalog,options,execution?.id]);
  useEffect(() => {
    if (!execution || terminal.has(execution.status)) return;
    let active = true;
    const timer = window.setInterval(() => {
      officeApi<Execution>("/executions/" + execution.id)
        .then((value) => {
          if (active) {
            setExecution(value);
            if (terminal.has(value.status)) onFiles(value.files);
          }
        })
        .catch((e) => active && setError((e as Error).message));
    }, 1000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [execution?.id, execution?.status, onFiles]);
  async function upload(batch: File[], key: string) {
    if(!batch.length||busy)return;
    if(key!=="file_ids" && batch.length>1){setError("此处一次只能选择一份文件。");return;}
    if(key==="file_ids" && batch.length+ids.length>limits.tool_files){setError("最多选择 "+limits.tool_files+" 份文件");return;}
    const formats=fileFormats(selected,key);
    const invalid=batch.find(file=>!acceptsFile(file.name,formats));
    if(invalid){setError("「"+invalid.name+"」格式不匹配，请选择 "+formats.replace(/\./g,"").replace(/,/g,"、").toUpperCase()+" 文件。");return;}
    const oversized=batch.find(file=>file.size>limits.file_bytes);
    if(oversized){setError("「"+oversized.name+"」超过单个附件大小上限，请压缩后再上传。");return;}
    setBusy(true);
    setError("");
    try {
      for (const file of batch) {
        setUploading("正在上传「"+file.name+"」");
        const data = new FormData();
        data.append("file", file);
        const uploaded = await officeApi<OfficeFile>("/files", data);
        onFiles([uploaded]);
        if (key === "file_ids") setValues(old => ({...old, file_ids: [...((old.file_ids ?? []) as string[]), uploaded.id]}));
        else update(key, uploaded.id);
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setUploading("");
      setBusy(false);
    }
  }
  function fileField(key: string, required = false) {
    const label=key==="other_file_id" && selected==="compare_documents"?"对照文档":labels[key];
    const formats=fileFormats(selected,key);
    const eligible=files.filter(f=>acceptsFile(f.name,formats));
    return (
      <div className="lib-file-field" key={key}>
        {!intake&&label}
        <div className={"of-file-picker"+(intake?" wp-intake":"")}>
          <select aria-label={label??"选择文件"} hidden={intake&&!eligible.length}
            required={required&&(!intake||eligible.length>0)}
            value={String(values[key] ?? "")}
            onChange={(e) => update(key, e.target.value || null)}
          >
            <option value="">{intake?"或选择已上传的文件":"选择文件"}</option>
            {eligible.map((f) => (
              <option value={f.id} key={f.id}>
                {f.name}
              </option>
            ))}
          </select>
          <FileUpload accept={formats} large={intake} disabled={busy} choose={batch=>void upload(batch,key)}/>
        </div>
      </div>
    );
  }
  const ids = (values.file_ids ?? []) as string[];
  const formats=fileFormats(selected,"file_ids");
  const eligibleFiles = files.filter(f=>acceptsFile(f.name,formats)&&!ids.includes(f.id));
  const multipleFiles = <div className="lib-file-field">
    <div className="of-file-picker wp-intake">
      <FileUpload accept={formats} multiple large disabled={busy||ids.length>=limits.tool_files} choose={batch=>void upload(batch,"file_ids")}/>
      {!!eligibleFiles.length&&<select aria-label="添加已有文件" value="" disabled={ids.length >= limits.tool_files || busy} onChange={e => { if (e.target.value) update("file_ids", [...ids, e.target.value]); }}>
        <option value="">或添加已上传的文件</option>{eligibleFiles.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
      </select>}
    </div>
    <ol className="of-batch-files">{ids.map((id, i) => <li key={id}><span>{files.find(f => f.id === id)?.name ?? "已选择文件"}</span><div>
      <button type="button" aria-label={`上移第 ${i + 1} 份文件`} disabled={i === 0 || busy} onClick={() => { const next = [...ids]; [next[i - 1], next[i]] = [next[i], next[i - 1]]; update("file_ids", next); }}>↑</button>
      <button type="button" aria-label={`下移第 ${i + 1} 份文件`} disabled={i === ids.length - 1 || busy} onClick={() => { const next = [...ids]; [next[i], next[i + 1]] = [next[i + 1], next[i]]; update("file_ids", next); }}>↓</button>
      <button type="button" aria-label={`移除第 ${i + 1} 份文件`} disabled={busy} onClick={() => update("file_ids", ids.filter((_, n) => i !== n))}>移除</button>
    </div></li>)}</ol>
  </div>;
  function text(key: string, placeholder = "", multiline = false) {
    return (
      <label key={key}>
        {labels[key] ?? key}
        {multiline ? (
          <textarea
            rows={key === "content" ? 10 : 4}
            value={String(values[key] ?? "")}
            placeholder={placeholder}
            onChange={(e) => update(key, e.target.value)}
          />
        ) : (
          <input
            value={String(values[key] ?? "")}
            placeholder={placeholder}
            onChange={(e) => update(key, e.target.value)}
          />
        )}
      </label>
    );
  }
  function numeric(key: string, initial: number) {
    return (
      <label key={key}>
        {labels[key]}
        <input
          type="number"
          min={key === "days" ? undefined : 0}
          value={Number(values[key] ?? initial)}
          onChange={(e) => update(key, Number(e.target.value))}
        />
      </label>
    );
  }
  async function run(e: React.FormEvent) {
    e.preventDefault();
    if(busy)return;
    if(intake){
      if(!multiSource&&!values.file_id){setError("请选择输入文件。");return;}
      if(multiSource&&ids.length<(selected==="merge_tables"?2:1)){setError(selected==="merge_tables"?"请选择至少两份表格。":"请选择输入文件。");return;}
      setOptions(true);setError("");workspace.current?.closest(".of-content")?.scrollTo({top:0});return;
    }
    setBusy(true);
    setError("");
    try {
      const a: Record<string, unknown> = { ...values };
      if (["process_text", "compare_documents", "redact_text"].includes(selected)) {
        for (const prefix of selected === "compare_documents" ? ["", "other_"] : [""]) {
          if (a[prefix + "source_mode"] === "file") delete a[prefix + "content"];
          else delete a[prefix + "file_id"];
          delete a[prefix + "source_mode"];
        }
      }
      for (const key of ["custom_terms", "holidays", "working_dates"])
        if (key in a) a[key] = String(a[key]).split(key === "custom_terms" ? /\n/ : /[,，\s]+/).map(v => v.trim()).filter(Boolean);
      if (selected === "clean_table") a.columns = String(a.columns ?? "").split(/[,，\n]/).map(v => v.trim()).filter(Boolean);
      if (selected === "process_pdf") {
        if (a.rotation) a.rotation = Number(a.rotation);
        if ((a.operation ?? "merge") === "merge") delete a.pages;
      }
      if (selected === "workday_calculate" && a.operation === "add_days") delete a.other_date;
      if (selected === "transform_table") {
        a.operation = a.operation ?? "group";
        a.columns = String(a.columns ?? "")
          .split(/[,，\n]/)
          .map((v) => v.trim())
          .filter(Boolean);
        a.aggregations = a.aggregate_column
          ? { [String(a.aggregate_column)]: a.aggregate_operation ?? "sum" }
          : {};
        a.filters = a.filter_column
          ? [
              {
                column: a.filter_column,
                operator: a.filter_operator ?? "eq",
                value: a.filter_value ?? "",
              },
            ]
          : [];
        for (const key of [
          "aggregate_column",
          "aggregate_operation",
          "filter_column",
          "filter_operator",
          "filter_value",
        ])
          delete a[key];
      }
      if (selected === "validate_table") {
        a.rules = [
          {
            column: String(a.column ?? ""),
            required: a.required ?? true,
            unique: a.unique ?? false,
            type: a.type || null,
            ...(a.minimum !== undefined ? { minimum: a.minimum } : {}),
            ...(a.maximum !== undefined ? { maximum: a.maximum } : {}),
          },
        ];
        for (const key of [
          "column",
          "required",
          "unique",
          "type",
          "minimum",
          "maximum",
        ])
          delete a[key];
      }
      if (selected === "generate_document") {
        a.paragraphs = String(a.paragraph_text ?? "")
          .split("\n")
          .filter(Boolean);
        delete a.paragraph_text;
        if (a.section_text) {
          a.sections = [
            {
              kind: a.section_kind ?? "heading",
              text: a.section_text,
              items: String(a.section_text).split("\n"),
            },
          ];
        }
        delete a.section_text;
        delete a.section_kind;
      }
      if (selected === "generate_spreadsheet") {
        a.headers = String(a.headers ?? "")
          .split(/[,，\t]/)
          .map((v) => v.trim());
        a.rows = String(a.row_text ?? "")
          .split("\n")
          .filter(Boolean)
          .map((line) =>
            line.split(line.includes("\t") ? "\t" : ",").map((v) => v.trim()),
          );
        delete a.row_text;
      }
      if (selected === "date_calculate")
        a.operation = a.operation ?? "difference";
      for (const key of Object.keys(a))
        if ((a[key] === "" && key !== "source_column") || a[key] === undefined) delete a[key];
      const result = await officeApi<Execution>("/tool-executions", {
        tool: selected,
        arguments: a,
      });
      setExecution(result);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="lib-tool-workspace" ref={workspace}>
      {catalog ? <ToolCatalog tools={tools} search={search} group={group} busy={busy} onSearch={setSearch} onGroup={setGroup} onOpen={openTool} /> : <>
      <div className="lib-tool-page">
      <div className="lib-tool-nav">
        <button className="lib-back" disabled={busy} onClick={goBack}><Icon name="back"/>返回工具中心</button>
        {isAdmin && tool && <button className="lib-toggle-tool" disabled={busy} onClick={toggleTool}>
          {tool.enabled ? "停用工具" : "启用工具"}
        </button>}
      </div>
      <div className="of-tool-body">
        {!tool&&<p role="status">工具暂不可用。</p>}
        {tool && (
          <>
            <header className="lib-tool-title"><Mark icon={toolIcon(selected)} large/>
              <div><h2 tabIndex={-1}>{tool.title}</h2><p>{toolSummaries[selected]??tool.description}</p></div>
            </header>
            {error && (
              <p className="error" role="alert">
                {error}
              </p>
            )}
            {fileSource&&<ol className="lib-steps" aria-label="处理进度">
              {["选择文件","处理设置","查看结果"].map((label,i)=>{
                const stage=execution?2:options?1:0;
                return <li key={label} aria-current={i===stage?"step":undefined} className={i<stage?"done":""}>
                  <span>{i<stage?<Icon name="check"/>:i+1}</span>{label}
                </li>;
              })}
            </ol>}
            {!execution&&<form className="of-tool-form lib-stage" onSubmit={run}>
              <h3 className={fileSource?"sr-only":undefined}>{intake?"选择输入文件":fileSource?"处理设置":"填写内容"}</h3>
              {uploading&&<div className="wp-uploading" role="status"><span className="wp-pulse"/>{uploading}</div>}
              {intake?(multiSource?multipleFiles:fileField("file_id",true)):<>
              <ExtraToolFields selected={selected} values={values} update={update} fileField={fileField} text={text} multipleFiles={null} />
              {["read_table", "transform_table", "validate_table"].includes(
                selected,
              ) && text("sheet")}
              {selected === "read_document" && (
                <div className="of-form-row">
                  {numeric("start", 0)}
                  {numeric("limit", 8000)}
                </div>
              )}
              {selected === "read_table" && (
                <div className="of-form-row">
                  {numeric("offset", 0)}
                  {numeric("limit", 30)}
                </div>
              )}
              {selected === "transform_table" && (
                <>
                  <label>
                    处理方式
                    <select
                      value={String(values.operation ?? "group")}
                      onChange={(e) => update("operation", e.target.value)}
                    >
                      {[
                        ["group", "分组汇总"],
                        ["filter", "筛选记录"],
                        ["sort", "排序"],
                        ["deduplicate", "去重"],
                        ["join", "字段匹配"],
                        ["compare", "差异比较"],
                      ].map(([v, l]) => (
                        <option value={v} key={v}>
                          {l}
                        </option>
                      ))}
                    </select>
                  </label>
                  {text("columns", "例如：人员、部门（多个字段用逗号分隔）")}
                  {(values.operation ?? "group") === "group" && (
                    <div className="of-form-row">
                      <label>
                        统计字段
                        <input
                          required
                          value={String(values.aggregate_column ?? "")}
                          onChange={(e) =>
                            update("aggregate_column", e.target.value)
                          }
                        />
                      </label>
                      <label>
                        统计方法
                        <select
                          value={String(values.aggregate_operation ?? "sum")}
                          onChange={(e) =>
                            update("aggregate_operation", e.target.value)
                          }
                        >
                          {[
                            ["sum", "求和"],
                            ["mean", "平均值"],
                            ["count", "记录数"],
                            ["min", "最小值"],
                            ["max", "最大值"],
                          ].map(([v, l]) => (
                            <option value={v} key={v}>
                              {l}
                            </option>
                          ))}
                        </select>
                      </label>
                    </div>
                  )}
                  {values.operation === "filter" && (
                    <div className="of-form-row">
                      <label>
                        筛选字段
                        <input
                          required
                          value={String(values.filter_column ?? "")}
                          onChange={(e) =>
                            update("filter_column", e.target.value)
                          }
                        />
                      </label>
                      <label>
                        条件
                        <select
                          value={String(values.filter_operator ?? "eq")}
                          onChange={(e) =>
                            update("filter_operator", e.target.value)
                          }
                        >
                          {[
                            ["eq", "等于"],
                            ["ne", "不等于"],
                            ["contains", "包含"],
                            ["gt", "大于"],
                            ["lt", "小于"],
                            ["empty", "为空"],
                          ].map(([v, l]) => (
                            <option value={v} key={v}>
                              {l}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label>
                        比较值
                        <input
                          value={String(values.filter_value ?? "")}
                          onChange={(e) =>
                            update("filter_value", e.target.value)
                          }
                        />
                      </label>
                    </div>
                  )}
                  {values.operation === "sort" && (
                    <label className="of-check">
                      <input
                        type="checkbox"
                        checked={!!values.descending}
                        onChange={(e) => update("descending", e.target.checked)}
                      />
                      降序排列
                    </label>
                  )}
                  {["join", "compare"].includes(String(values.operation)) &&
                    fileField("other_file_id", true)}
                  {text("filename", "处理结果.xlsx")}
                </>
              )}
              {selected === "validate_table" && (
                <>
                  <label>
                    校验字段
                    <input
                      required
                      value={String(values.column ?? "")}
                      onChange={(e) => update("column", e.target.value)}
                    />
                  </label>
                  <div className="of-form-row">
                    <label>
                      类型
                      <select
                        value={String(values.type ?? "")}
                        onChange={(e) => update("type", e.target.value)}
                      >
                        <option value="">不限</option>
                        <option value="text">文本</option>
                        <option value="number">数值</option>
                        <option value="date">日期</option>
                      </select>
                    </label>
                    <label className="of-check">
                      <input
                        type="checkbox"
                        checked={values.required !== false}
                        onChange={(e) => update("required", e.target.checked)}
                      />
                      必填
                    </label>
                    <label className="of-check">
                      <input
                        type="checkbox"
                        checked={!!values.unique}
                        onChange={(e) => update("unique", e.target.checked)}
                      />
                      值唯一
                    </label>
                  </div>
                  <div className="of-form-row">
                    <label>
                      最小值（可选）
                      <input
                        type="number"
                        step="any"
                        value={
                          values.minimum === undefined
                            ? ""
                            : Number(values.minimum)
                        }
                        onChange={(e) =>
                          update(
                            "minimum",
                            e.target.value === ""
                              ? undefined
                              : Number(e.target.value),
                          )
                        }
                      />
                    </label>
                    <label>
                      最大值（可选）
                      <input
                        type="number"
                        step="any"
                        value={
                          values.maximum === undefined
                            ? ""
                            : Number(values.maximum)
                        }
                        onChange={(e) =>
                          update(
                            "maximum",
                            e.target.value === ""
                              ? undefined
                              : Number(e.target.value),
                          )
                        }
                      />
                    </label>
                  </div>
                </>
              )}
              {selected === "calculate" &&
                text("expression", "例如：mean([2, 4, 6]) + 1")}
              {selected === "date_calculate" && (
                <>
                  <label>
                    计算方式
                    <select
                      value={String(values.operation ?? "difference")}
                      onChange={(e) => update("operation", e.target.value)}
                    >
                      <option value="difference">计算相差天数</option>
                      <option value="add_days">增加天数</option>
                    </select>
                  </label>
                  <label>
                    起始日期
                    <input
                      type="date"
                      required
                      value={String(values.date ?? "")}
                      onChange={(e) => update("date", e.target.value)}
                    />
                  </label>
                  {(values.operation ?? "difference") === "difference" ? (
                    <label>
                      结束日期
                      <input
                        type="date"
                        required
                        value={String(values.other_date ?? "")}
                        onChange={(e) => update("other_date", e.target.value)}
                      />
                    </label>
                  ) : (
                    numeric("days", 0)
                  )}
                </>
              )}
              {selected === "generate_document" && (
                <>
                  {text("title", "文档标题")}
                  <label>
                    正文 <small>每行作为一个段落</small>
                    <textarea
                      rows={8}
                      value={String(values.paragraph_text ?? "")}
                      onChange={(e) => update("paragraph_text", e.target.value)}
                    />
                  </label>
                  <details>
                    <summary>章节与模板（可选）</summary>
                    <label>
                      内容类型
                      <select
                        value={String(values.section_kind ?? "heading")}
                        onChange={(e) => update("section_kind", e.target.value)}
                      >
                        <option value="heading">章节标题</option>
                        <option value="list">项目列表</option>
                        <option value="paragraph">补充段落</option>
                      </select>
                    </label>
                    <label>
                      章节内容
                      <textarea
                        rows={3}
                        value={String(values.section_text ?? "")}
                        onChange={(e) => update("section_text", e.target.value)}
                      />
                    </label>
                    {fileField("template_file_id")}
                    {fileField("table_file_id")}
                  </details>
                  {text("filename", "生成文档.docx")}
                </>
              )}
              {selected === "generate_spreadsheet" && (
                <>
                  {text("headers", "人员,工时")}
                  <label>
                    表格内容 <small>可从 Excel 粘贴，每行一条记录</small>
                    <textarea
                      rows={8}
                      value={String(values.row_text ?? "")}
                      onChange={(e) => update("row_text", e.target.value)}
                      placeholder={"张三\t2\n李四\t3"}
                    />
                  </label>
                  {text("filename", "生成表格.xlsx（也支持 .csv）")}
                </>
              )}
              {selected === "export_text" && (
                <>
                  {text("content", "填写要保存的文本", true)}
                  {text("filename", "结果.md（也支持 .txt）")}
                </>
              )}
              </>}
              <footer className="lib-wizard-actions">{fileSource&&options&&<button type="button" onClick={()=>{setOptions(false);setError("");}}><Icon name="back"/>上一步</button>}
              <div><button
                className="lib-primary"
                disabled={
                  busy || !tool.enabled
                }
              >
                {busy?"处理中…":intake?"下一步":"开始处理"}
              </button></div></footer>
            </form>}
          </>
        )}
        {execution && (
          <section className="lib-result"><h3>处理结果</h3><ExecutionCard
            execution={execution}
            onCancel={() =>
              void officeApi<Execution>(
                "/executions/" + execution.id + "/cancel",
                undefined,
                "POST",
              )
                .then(setExecution)
                .catch((e) => setError(e.message))
            }
          />{terminal.has(execution.status)&&<button onClick={()=>{setExecution(null);setError("");}}>返回填写内容</button>}</section>
        )}
      </div></div>
      </>}
    </div>
  );
}
