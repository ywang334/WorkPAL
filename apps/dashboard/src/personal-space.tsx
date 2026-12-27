import {useEffect, useRef, useState} from "react";
import {fileSize, workpalApi, type Schema, type WorkspaceFile} from "./workpal-api";
import {Icon} from "./workpal-chat";
import "./personal-space.css";

type StoredFile = Schema["StoredFile"];
type Usage = Schema["StorageUsage"];
const categories = [["all","全部"],["generated","已生成"],["uploaded","已上传"]] as const;
const groupsPerPage=25, filesPerPage=50;
const dateFormat = new Intl.DateTimeFormat("zh-CN", {
  year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false,
});

function Capacity({usage}:{usage:Usage}) {
  const {used_bytes:used, quota_bytes:limit} = usage;
  const full = used >= limit;
  return <section className="ps-capacity" aria-label="存储用量">
    <div><strong>已使用 {fileSize(used)} <span>/ {fileSize(limit)}</span></strong>
      <span>{usage.count} 个文件</span></div>
    <div className="ps-meter" role="meter" aria-label="已用空间" aria-valuenow={Math.min(limit,used)}
      aria-valuetext={fileSize(used)} aria-valuemin={0} aria-valuemax={limit}>
      <i style={{width:100*usage.generated_bytes/limit+"%"}}/>
      <i style={{width:100*usage.uploaded_bytes/limit+"%"}}/>
    </div>
    <div className="ps-legend"><span>已生成 {fileSize(usage.generated_bytes)}</span>
      <span>已上传 {fileSize(usage.uploaded_bytes)}</span></div>
    {full && <p role="alert">空间已满，请清理文件后再上传或生成新文件。</p>}
  </section>;
}

type Folder = Schema["StorageGroup"];
type Selection = Map<string,{file:StoredFile;folder:string}>;
type FileActions = {
  selected:Selection;
  onSelect:(folder:string,files:StoredFile[],add:boolean)=>void;
  onUse:(files:WorkspaceFile[])=>void;
  onDelete:(files:StoredFile[])=>void;
};

function useListing<T extends Schema["StorageGroups"] | Schema["StoragePage"]>(
  path:string, revision:string, limit:number, delay=0,
) {
  const [result,setResult]=useState<{url:string;page:T}>();
  const [cursor,setCursor]=useState({path,offset:0});
  const [error,setError]=useState("");
  const [loading,setLoading]=useState(true);
  const [retry,setRetry]=useState(0);
  const offset=cursor.path===path ? cursor.offset : 0;
  const url=path+"&offset="+offset+"&limit="+limit;
  useEffect(()=>{
    setCursor(current=>current.path===path ? current : {path,offset:0});
  },[path]);
  useEffect(()=>{
    let alive=true;
    setLoading(true);
    setError("");
    const timer=setTimeout(async()=>{
      try {
        const page=await workpalApi<T>(url);
        if(!alive)return;
        if(offset && offset>=page.total) {
          setCursor({path,offset:Math.max(0, Math.ceil(page.total/limit)-1)*limit});
          return;
        }
        setResult({url,page});
      }catch(e){
        if(alive)setError((e as Error).message);
      }finally{if(alive)setLoading(false);}
    },delay);
    return ()=>{alive=false;clearTimeout(timer);};
  },[url,path,offset,limit,revision,retry,delay]);
  const page=result?.url===url ? result.page : undefined;
  const total=page?.total??0;
  function pager(change:()=>void){
    if(total<=limit)return null;
    function move(next:number){setCursor({path,offset:next});change();}
    return <footer>
      <button disabled={!offset||loading} onClick={()=>move(offset-limit)}>上一页</button>
      <span>{offset/limit+1} / {Math.ceil(total/limit)}</span>
      <button disabled={offset+limit>=total||loading} onClick={()=>move(offset+limit)}>下一页</button>
    </footer>;
  }
  const problem=error&&<p className="error" role="alert">{error} <button onClick={()=>setRetry(n=>n+1)}>刷新</button></p>;
  return {page,usage:result?.page.usage,loading,problem,pager};
}

function FolderFiles({folder,query,revision,selected,onSelect,onUse,onDelete}:FileActions & {
  folder:Folder; query:string; revision:string;
}){
  const {page,loading,problem,pager}=useListing<Schema["StoragePage"]>(
    "/storage/files?"+query+"&group_id="+encodeURIComponent(folder.id),revision,filesPerPage,
  );
  const all=useRef<HTMLInputElement>(null);
  const top=useRef<HTMLDivElement>(null);
  const items=page?.items??[];
  const checked=items.filter(file=>selected.has(file.id)).length;
  const select=(files:StoredFile[],add:boolean)=>onSelect(folder.id,files,add);
  useEffect(()=>{
    if(all.current)all.current.indeterminate=checked>0 && checked<items.length;
  },[checked,items.length]);
  return <div className="ps-contents" ref={top} aria-busy={loading}>
    {problem}
    {!items.length&&!problem&&<p role="status">{loading?"正在读取文件…":"此处没有文件"}</p>}
    {page&&items.length>0&&<div className="ps-tools">
      <label><input ref={all} type="checkbox" disabled={loading}
        checked={checked===items.length} onChange={e=>select(items,e.target.checked)}/>
        {page.total>filesPerPage?"全选本页":"全选文件"}</label>
      {folder.title!==null&&<a href={"#work/"+encodeURIComponent(folder.id)}>打开会话<Icon name="arrow"/></a>}
    </div>}
      <ul className="ps-list">{items.map(file=>{
        const ext=file.name.match(/\.([a-zA-Z0-9]{1,5})$/)?.[1].toUpperCase();
        return <li key={file.id}>
          <input aria-label={"选择 "+file.name} type="checkbox" disabled={loading} checked={selected.has(file.id)}
            onChange={e=>select([file],e.target.checked)}/>
          <span className="of-file-icon" data-ext={ext} aria-hidden="true">{ext||<Icon name="file"/>}</span>
          <div className="ps-name"><a href={file.download_url} download title={file.name}>{file.name}</a>
            <small>{file.origin==="generated"?"已生成":"已上传"}</small>
          </div>
          <span className="ps-size">{fileSize(file.size)}</span>
          <time dateTime={file.created_at}>{dateFormat.format(new Date(file.created_at))}</time>
          <div className="ps-actions">
            <a href={file.download_url} download title="下载" aria-label={"下载 "+file.name}><Icon name="download"/></a>
            <button title="加入对话" aria-label={"加入对话 "+file.name} disabled={loading} onClick={()=>onUse([file])}><Icon name="plus"/></button>
            <button title="删除" className="ps-danger" aria-label={"删除 "+file.name} disabled={loading} onClick={()=>onDelete([file])}><Icon name="trash"/></button>
          </div>
        </li>;
      })}</ul>
    {pager(()=>top.current?.scrollIntoView({block:"start"}))}
  </div>;
}

function ConversationFolder({folder,query,revision,open,toggle,...actions}:FileActions & {
  folder:Folder; query:string; revision:string; open:boolean; toggle:()=>void;
}){
  const count=Array.from(actions.selected.values()).filter(item=>item.folder===folder.id).length;
  const title=folder.title??"未关联会话";
  const generated=folder.generated_count, uploaded=folder.count-generated;
  return <section className="ps-folder" aria-label={title}>
    <button className="ps-folder-toggle" aria-expanded={open} onClick={toggle}>
      <span className="ps-folder-icon"><Icon name={folder.title===null?"folder":"storage"}/></span>
      <span className="ps-folder-info"><strong title={title}>{title}</strong>
        <small>{folder.count} 个文件{generated>0&&uploaded>0?" · 生成 "+generated+" · 上传 "+uploaded:""}
          {count>0&&<b>已选 {count}</b>}
        </small>
      </span>
      <span className="ps-size">{fileSize(folder.size)}</span>
      <time dateTime={folder.latest_at} title="最近的文件">{dateFormat.format(new Date(folder.latest_at))}</time>
      <Icon name="chevron"/>
    </button>
    {open&&<FolderFiles folder={folder} query={query} revision={revision} {...actions}/>}
  </section>;
}

export function PersonalSpace({onUse,onDeleted,onUsage,revision,back}:{
  onUse:(files:WorkspaceFile[])=>void;
  onDeleted:(ids:Set<string>)=>void;
  onUsage:(usage:Usage)=>void;
  revision:string;
  back:()=>void;
}) {
  const [search,setSearch]=useState("");
  const [origin,setOrigin]=useState("all");
  const [sort,setSort]=useState("recent");
  const [refresh,setRefresh]=useState(0);
  const [expanded,setExpanded]=useState<Record<string,boolean>>({});
  const [selected,setSelected]=useState<Selection>(new Map());
  const [pending,setPending]=useState<StoredFile[]>([]);
  const [deleting,setDeleting]=useState(false);
  const [error,setError]=useState("");
  const [notice,setNotice]=useState("");
  const modal=useRef<HTMLDialogElement>(null);
  const list=useRef<HTMLDivElement>(null);
  const query=new URLSearchParams({origin,sort,search:search.trim()}).toString();
  const version=revision+"/"+refresh;
  const {page,usage,loading,problem,pager}=useListing<Schema["StorageGroups"]>(
    "/storage/groups?"+query,version,groupsPerPage,search.trim()?180:0,
  );
  useEffect(()=>{if(usage)onUsage(usage);},[usage,onUsage]);
  useEffect(()=>{setSelected(new Map());},[revision]);
  useEffect(()=>{if(pending.length)modal.current?.showModal();},[pending]);
  const checked=Array.from(selected.values(),item=>item.file);
  function select(folder:string,files:StoredFile[],add:boolean){
    setSelected(old=>{
      const next=new Map(old);
      for(const file of files){
        if(add)next.set(file.id,{folder,file});else next.delete(file.id);
      }
      return next;
    });
  }
  function reset(){
    setNotice(""); setError(""); setSelected(new Map());
  }
  function close(){
    setPending([]);setError("");
  }
  async function erase(){
    if(deleting)return;
    setDeleting(true);
    const ids=new Set(pending.map(f=>f.id));
    try {
      await workpalApi("/storage/delete",{file_ids:Array.from(ids)});
      setNotice("已删除 "+ids.size+" 个文件，释放 "+fileSize(pending.reduce((sum,f)=>sum+f.size,0)));
      onDeleted(ids); setSelected(new Map()); close(); setRefresh(n=>n+1);
    }catch(e){setError((e as Error).message);}
    finally{setDeleting(false);}
  }
  return <section className="lib-page ps-space">
    <header className="lib-title"><h2>个人空间</h2>
      <button className="lib-quiet" onClick={back}><Icon name="back"/>返回聊天</button>
    </header>
    {usage&&<Capacity usage={usage}/>}
    <div className="lib-filters">
      <label className="lib-search"><Icon name="search"/>
        <input type="search" aria-label="搜索文件或会话" placeholder="搜索文件或会话" maxLength={256}
          value={search} onChange={e=>{reset();setExpanded({});setSearch(e.target.value);}}/>
      </label>
      <select aria-label="文件排序" value={sort} onChange={e=>{reset();setSort(e.target.value);}}>
        <option value="recent">最新优先</option><option value="size">最大优先</option>
      </select>
    </div>
    <div className="lib-tabs">{categories.map(([id,label])=>
      <button key={id} aria-pressed={origin===id} onClick={()=>{reset();setOrigin(id);}}>{label}</button>
    )}</div>
    {problem}
    {notice&&<p className="ps-notice" role="status">{notice}</p>}
    {!!checked.length&&<div className="ps-batch">
      <span>已选 {checked.length} 项</span>
      <button disabled={loading} onClick={()=>onUse(checked)}>加入对话</button>
      <button disabled={loading} className="ps-danger" onClick={()=>setPending(checked)}>删除所选</button>
      <button className="lib-quiet" aria-label="取消选择" onClick={reset}><Icon name="close"/></button>
    </div>}
    <div aria-busy={loading} ref={list}>
      {!page?.items.length&&!problem&&<div className="ps-empty" role="status"><Icon name="folder"/>
        {loading?"正在加载文件…":search.trim()?"没有匹配的文件或会话":origin==="generated"?"还没有生成文件":
          origin==="uploaded"?"还没有上传文件":"聊天中生成和上传的文件会保存在这里"}</div>}
      {page?.items.map(folder=>{
        const open=expanded[folder.id]??(!!search.trim()&&page.total===1);
        return <ConversationFolder key={folder.id} folder={folder} query={query}
          revision={version} open={open} toggle={()=>setExpanded(old=>({...old,[folder.id]:!open}))}
          selected={selected} onSelect={select} onUse={onUse} onDelete={setPending}/>;
      })}
    </div>
    {pager(()=>{reset();list.current?.scrollIntoView({block:"start"});})}
    {pending.length>0&&<dialog ref={modal} className="of-modal" aria-label="删除文件"
      onCancel={e=>{if(deleting)e.preventDefault();else close();}}>
      <h2>删除文件</h2>
      <p>确定永久删除{pending.length===1?"「"+pending[0].name+"」":"所选的 "+pending.length+" 个文件"}吗？所有对话中的相关文件卡片将一并移除，聊天文字会保留。</p>
      {error&&<p role="alert" className="error">{error}</p>}
      <div className="of-actions"><button disabled={deleting} onClick={close}>取消</button>
        <button className="of-danger" disabled={deleting} onClick={erase}>{deleting?"删除中…":"确认删除"}</button>
      </div>
    </dialog>}
  </section>;
}
