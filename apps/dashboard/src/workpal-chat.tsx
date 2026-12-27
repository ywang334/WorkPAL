import {useEffect, useLayoutEffect, useRef, useState} from "react";
import type {FormEvent, ReactNode, RefObject} from "react";
import type {WorkspaceFile, Resource} from "./workpal-api";

export const attachmentFormats=".bmp,.bz2,.csv,.db,.dbf,.doc,.docx,.dotx,.duckdb,.dxf,.eml,.flac,.geojson,.gif,.gpx,.gz,.htm,.html,.ics,.ini,.jpeg,.jpg,.json,.jsonl,.kml,.log,.mat,.md,.mp3,.ndjson,.npy,.npz,.obj,.odp,.ods,.odt,.ogg,.parquet,.pdf,.png,.potx,.ppt,.pptx,.prj,.rar,.rtf,.shp,.shx,.skill,.sql,.sqlite,.sqlite3,.srt,.stl,.svg,.tar,.tex,.tif,.tiff,.toml,.tsv,.txt,.vtt,.wav,.webp,.xls,.xlsb,.xlsm,.xlsx,.xltx,.xml,.xz,.yaml,.yml,.zip";

const paths: Record<string,string> = {
  lychee: "M3 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0Zm0 0v11c0 1.7 3.6 3 8 3m8-14v4M3 11c0 1.7 3.6 3 8 3m9 2a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0Zm-1 2.5L22 21.5",
  compose: "M13 4H6a3 3 0 0 0-3 3v11a3 3 0 0 0 3 3h11a3 3 0 0 0 3-3v-7 M11 14l1-4L19 3a1.5 1.5 0 0 1 2 2l-7 8-3 1Z",
  panel: "M4 4h16a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1Z M9 4v16",
  agents: "M10 3C9 9 8 10 2 11c6 1 7 2 8 9 1-7 2-8 8-9-6-1-7-2-8-8Z M19 2v5m-2.5-2.5h5 M19 15v6m-3-3h6",
  skills: "M3 5q4-2 9 1 5-3 9-1v13q-5-2-9 1-5-3-9-1Z M12 6v13",
  account:"M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21a8 6 0 0 1 16 0",
  members:"M14 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM3 20a7 5 0 0 1 14 0 M17 5a3 3 0 0 1 0 6 M19 15q3 1 3 5",
  logout:"M10 4H6q-2 0-2 2v12q0 2 2 2h4 M10 12h11m-5-5 5 5-5 5",
  download:"M12 3v12m-5-5 5 5 5-5M4 15v3q0 2 2 2h12q2 0 2-2v-3",
  upload:"M12 15V3m-5 5 5-5 5 5M4 15v3q0 2 2 2h12q2 0 2-2v-3",
  document:"M6 3h9l5 5v11q0 2-2 2H6q-2 0-2-2V5q0-2 2-2ZM14 3v6h6M8 12h8m-8 4h6",
  eye:"M2 12Q12-4 22 12 12 28 2 12ZM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z",
  hidden:"M3 3l18 18M9 5q7-2 13 7l-3 4M5 8l-3 4q6 9 14 7",
  more: "M4 4h6v6H4z M14 4h6v6h-6z M4 14h6v6H4z M14 14h6v6h-6z",
  send: "M12 19V5 M6 11l6-6 6 6", stop: "M7 7h10v10H7Z", plus:"M12 4v16 M4 12h16",
  file:"M8 3h7l4 4v14H5V3h3z M14 3v5h5", close:"M6 6l12 12 M18 6L6 18",
  chevron:"m9 5 7 7-7 7", check:"m5 12 4 4 10-10", dots:"M4 12h.1 M12 12h.1 M20 12h.1",
  copy:"M9 8V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-2 M5 8h10a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2Z",
  trash:"M3 6h18 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v6 M14 10v6",
  search:"M16 16l5 5 M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0",
  stack:"m3 8 9-5 9 5-9 5z M3 12l9 5 9-5 M3 16l9 5 9-5",
  table:"M3 4h18v16H3z M3 9h18 M9 9v11 M3 14h18",
  slides:"M3 4h18v12H3z M12 16v3m-4 2 4-2 4 2 M7 12V9m4 3V7m4 5v-2",
  pencil:"m4 15-1 6 6-1L21 8l-5-5Z M13 6l5 5",
  storage:"M3 7V5a1 1 0 0 1 1-1h5l2.5 3H20a1 1 0 0 1 1 1v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7z M3 10h18",
  folder:"M3 6h7l2 3h9v11H3z", arrow:"M4 12h15m-6-6 6 6-6 6",
  shield:"m12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6z m-4 9 3 3 5-6",
  down:"m6 9 6 6 6-6", back:"m13 5-7 7 7 7", history:"M3 12a9 9 0 1 0 2-6 M3 3v5h5 M12 7v6l4 2",
};
export function Icon({name}: {name: string}) {
  return <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill={name==="stop"?"currentColor":"none"} stroke="currentColor" strokeWidth={name==="dots"?3:1.65} strokeLinecap="round" strokeLinejoin="round"><path d={paths[name]}/></svg>;
}

export function useDismiss(ref: RefObject<HTMLElement | null>, open: boolean, close: () => void) {
  useEffect(()=>{
    if(!open) return;
    const outside = (e:Event) => {if(!ref.current?.contains(e.target as Node)) close();};
    const escape = (e:KeyboardEvent) => {
      if(e.key==="Escape") {
        ref.current?.querySelector<HTMLElement>('[aria-expanded="true"]')?.focus();
        close();
      }
    };
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape);
    return ()=>{document.removeEventListener("pointerdown", outside, true); document.removeEventListener("focusin", outside); document.removeEventListener("keydown",escape);};
  },[ref,open,close]);
}

export type Effort = "low" | "medium" | "high";
const efforts: Effort[] = ["low","medium","high"];
const names = {low:"低",medium:"中",high:"高"};
const starters = [
  {icon:"document", label:"总结文档", prompt:"请总结这份文档，列出核心结论、关键依据和待办事项。"},
  {icon:"table", label:"分析表格", prompt:"请分析这份表格，概括数据趋势，标出异常值并说明可能的原因。"},
  {icon:"pencil", label:"润色文字", prompt:"请保留原意，把下面的文字改得更清晰、简洁、自然。\n\n"},
];

// Use the visible portion of the screen, including when the software keyboard is open.
function usePopupPosition(anchor: RefObject<HTMLDivElement | null>, menu: string | null) {
  useLayoutEffect(() => {
    const control=anchor.current;
    const popup=control?.querySelector<HTMLElement>(".wp-popup");
    if (!control || !popup || !menu) return;
    const viewport=window.visualViewport;
    const place=()=>{
      const box=control.getBoundingClientRect();
      const top=(viewport?.offsetTop ?? 0)+10;
      const bottom=top+(viewport?.height ?? innerHeight)-20;
      const left=(viewport?.offsetLeft ?? 0)+10;
      const right=left+(viewport?.width ?? innerWidth)-20;
      const above=box.top-top-9, below=bottom-box.bottom-9;
      const panel=popup;
      const upward=above>below;
      const space=Math.max(above,below);
      const overlay=space<(menu==="skills"?285:140);
      panel.style.maxHeight=(overlay?bottom-top:space)+"px";
      const x=menu==="effort"?box.right-panel.offsetWidth:box.left;
      panel.style.left=Math.max(left,Math.min(x,right-panel.offsetWidth))+"px";
      panel.style.top=(overlay?top+(bottom-top-panel.offsetHeight)/2:
        upward?box.top-panel.offsetHeight-9:box.bottom+9)+"px";
    }
    const observer=new ResizeObserver(place);
    observer.observe(popup);
    observer.observe(control);
    place();
    window.addEventListener("resize",place);
    document.addEventListener("scroll",place,true);
    viewport?.addEventListener("resize",place);
    viewport?.addEventListener("scroll",place);
    return ()=>{
      observer.disconnect();
      window.removeEventListener("resize",place);
      document.removeEventListener("scroll",place,true);
      viewport?.removeEventListener("resize",place);
      viewport?.removeEventListener("scroll",place);
    };
  }, [anchor,menu]);
}
type ComposerProps = {
  awaitingAnswer:boolean;
  home:boolean; uploading:string;
  draft:string; onDraft:(s:string)=>void; attachments:WorkspaceFile[]; onRemove:(id:string)=>void;
  onUpload:(files:FileList|null)=>void; skills:Resource[]; skill:Resource|null; onSkill:(skill:Resource|null)=>void;
  effort:Effort; onEffort:(s:Effort)=>void; adjustable:boolean; disabled:boolean; busy:boolean; running:boolean;
  onSend:(e:FormEvent)=>void; onStop:()=>void;
};

function fitDraft(box:HTMLTextAreaElement) {
  box.style.height="auto";
  box.style.height=box.scrollHeight+"px";
}

export function FileGroup({files, render, compact=false}:{
  files:WorkspaceFile[]; render:()=>ReactNode; compact?:boolean;
}) {
  const [expanded,setExpanded]=useState(false);
  if(files.length<=2)return render();
  const bytes=files.reduce((sum,f)=>sum+f.size,0);
  const size=bytes>=1048576?(bytes/1048576).toFixed(1)+" MB":Math.ceil(bytes/1024)+" KB";
  return <div className={"wp-file-group"+(compact?" compact":"")}>
    <button className="wp-files-toggle" type="button" aria-expanded={expanded}
      onClick={()=>setExpanded(open=>!open)}>
      <Icon name="folder"/><span>{files.length} 个文件</span><small>{size}</small><Icon name="down"/>
    </button>
    {expanded&&render()}
  </div>;
}

export function Composer(p:ComposerProps) {
  const form=useRef<HTMLFormElement>(null), fileInput=useRef<HTMLInputElement>(null), field=useRef<HTMLTextAreaElement>(null);
  const [menu,setMenu]=useState<"add"|"skills"|"effort"|null>(null), [query,setQuery]=useState("");
  const addControl=useRef<HTMLDivElement>(null), effortControl=useRef<HTMLDivElement>(null);
  const control=menu==="effort"?effortControl:addControl;
  useDismiss(control,menu!==null,()=>setMenu(null));
  usePopupPosition(control,menu);
  const [dragging,setDragging]=useState(false);
  useLayoutEffect(()=>{if(field.current)fitDraft(field.current);},[p.draft]);
  useLayoutEffect(()=>{
    const box=field.current;
    if(!box) return;
    let width=box.clientWidth;
    const observer=new ResizeObserver(()=>{
      if(width!==box.clientWidth){width=box.clientWidth;fitDraft(box);}
    });
    observer.observe(box);
    return ()=>observer.disconnect();
  },[]);
  const locked=p.busy||p.disabled||p.running;
  const canSend=!p.busy&&!p.disabled&&!!(p.draft.trim()||(!p.running&&p.attachments.length));
  const visible=p.skills.filter(s=>s.published_version>0&&!s.archived&&(s.content.title+" "+s.content.description).toLowerCase().includes(query.trim().toLowerCase()));
  return <form ref={form} className="wp-composer" onSubmit={p.onSend}
    onDragOver={e=>{
      if(!e.dataTransfer.types.includes("Files")) return;
      e.preventDefault();
      e.dataTransfer.dropEffect=locked?"none":"copy";
      setDragging(!locked);
    }}
    onDragLeave={e=>{if(!e.currentTarget.contains(e.relatedTarget as Node|null))setDragging(false);}}
    onDrop={e=>{
      if(!e.dataTransfer.files.length)return;
      e.preventDefault();setDragging(false);
      if(!locked)p.onUpload(e.dataTransfer.files);
    }}>
    {dragging&&<div className="wp-drop-hint"><Icon name="upload"/>松开即可添加文件</div>}
    {p.uploading&&<div className="wp-uploading" role="status"><span className="wp-pulse"/><span title={p.uploading}>{p.uploading}</span></div>}
    {p.skill && <div className="wp-chips wp-selected">
      {p.skill && <button type="button" onClick={()=>p.onSkill(null)} aria-label={"移除 Skill "+p.skill.content.title}><Icon name="skills"/>{p.skill.content.title}<Icon name="close"/></button>}
    </div>}
    {p.attachments.length>0&&<FileGroup compact files={p.attachments} render={()=>
      <div className="wp-chips wp-attached" role="group" aria-label="已添加的附件">
        {p.attachments.map(f=><button type="button" key={f.id} title={f.name} onClick={()=>p.onRemove(f.id)} aria-label={"移除 "+f.name}><Icon name="file"/><span>{f.name}</span><Icon name="close"/></button>)}
      </div>}/>}
    <div className="wp-input-line">
      <div ref={addControl} className="wp-control" onKeyDown={e=>{
        if(e.key==="Enter" && e.target instanceof HTMLInputElement)e.preventDefault();
      }}>
        <button type="button" className="wp-add" aria-label="添加文件或 Skill" title="添加文件或 Skill" aria-expanded={menu==="add"||menu==="skills"} disabled={locked} onClick={()=>{setMenu(menu==="add"||menu==="skills"?null:"add");setQuery("");}}><Icon name="plus"/></button>
        <input type="file" hidden ref={fileInput} multiple accept={attachmentFormats} onChange={e=>{p.onUpload(e.target.files);e.target.value="";}}/>
        {menu==="add" && <div className="wp-popup wp-add-menu">
          <button type="button" onClick={()=>{setMenu(null);fileInput.current?.click();}}><Icon name="file"/>上传文件</button>
          <button type="button" onClick={()=>setMenu("skills")}><Icon name="skills"/>选择 Skill<Icon name="chevron"/></button>
        </div>}
        {menu==="skills" && <div className="wp-popup wp-skill-menu" role="dialog" aria-label="选择本轮 Skill">
          <header><button type="button" aria-label="返回添加菜单" onClick={()=>{setQuery("");setMenu("add");}}><Icon name="back"/></button><strong>选择 Skill</strong></header>
          <input autoFocus type="search" aria-label="搜索 Skill" placeholder="搜索 Skill" value={query} onChange={e=>setQuery(e.target.value)}/>
          <div className="wp-skill-list">{visible.map(s=><button type="button" key={s.id} onClick={()=>{p.onSkill(s);setMenu(null);field.current?.focus();}}><span>{s.content.title}</span>{p.skill?.id===s.id&&<Icon name="check"/>}</button>)}
            {!visible.length&&<p>没有匹配的 Skill</p>}</div>
        </div>}
      </div>
      <textarea ref={field} rows={1} aria-label="任务要求" placeholder={p.draft?"":p.awaitingAnswer?"补充要求，问题请在上方回答":p.running?"补充或调整要求":"询问 WorkPAL"} value={p.draft}
        disabled={p.disabled || (p.busy&&!p.uploading&&!p.running)} readOnly={!!p.uploading||(p.busy&&p.running)} onChange={e=>p.onDraft(e.target.value)}
        onPaste={e=>{if(!locked&&e.clipboardData.files.length&&!e.clipboardData.getData("text/plain")){
          e.preventDefault();p.onUpload(e.clipboardData.files);
        }}}
        onKeyDown={e=>{if(e.key==="Enter"&&!e.shiftKey&&!e.nativeEvent.isComposing&&e.keyCode!==229){e.preventDefault();if(canSend) form.current?.requestSubmit();}}}/>
      {p.running ? <button type="button" className="wp-send wp-stop" aria-label="停止生成" title="停止生成" onClick={p.onStop}><Icon name="stop"/></button> :
      p.adjustable ? <div ref={effortControl} className="wp-control wp-effort">
        <button type="button" className="wp-effort-button" aria-label={"调整思考强度，当前"+names[p.effort]} aria-expanded={menu==="effort"} disabled={locked} onClick={()=>setMenu(menu==="effort"?null:"effort")}>{names[p.effort]}<Icon name="down"/></button>
        {menu==="effort"&&<div className="wp-popup wp-effort-menu"><header><strong>思考强度</strong><span>{names[p.effort]}</span></header>
          <input autoFocus aria-label="思考强度" aria-valuetext={names[p.effort]} type="range" min="0" max="2" step="1" value={efforts.indexOf(p.effort)} onChange={e=>p.onEffort(efforts[Number(e.target.value)])}/>
          <div className="wp-scale" aria-hidden="true"><span>低</span><span>中</span><span>高</span></div>
        </div>}
      </div> : <span className="wp-fixed-effort" title="此模型使用固定思考配置">模型默认</span>}
      <button type="submit" className="wp-send" aria-label={p.running?"发送补充要求":"发送消息"}
        title={p.running?"发送补充要求":"发送消息"} disabled={!canSend}><Icon name="send"/></button>
    </div>
    {p.home&&!p.draft&&!p.attachments.length&&!p.skill&&!menu&&!locked&&
      <div className="wp-starters">{starters.map(s=>
        <button key={s.label} type="button" onClick={()=>{p.onDraft(s.prompt);field.current?.focus();}}>
          <Icon name={s.icon}/>{s.label}
        </button>)}</div>}
  </form>;
}
