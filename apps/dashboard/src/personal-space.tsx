import {useEffect, useRef, useState} from "react";
import {fileSize, workpalApi, type Schema, type WorkspaceFile} from "./workpal-api";
import {Icon} from "./workpal-chat";
import "./personal-space.css";

type StoredFile = Schema["StoredFile"];
type Usage = Schema["StorageUsage"];
const categories = [["all","全部"],["generated","已生成"],["uploaded","已上传"]] as const;
const pageSize = 50;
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

export function PersonalSpace({onUse,onDeleted,onUsage,revision,back}:{
  onUse:(files:WorkspaceFile[])=>void;
  onDeleted:(ids:Set<string>)=>void;
  onUsage:(usage:Usage)=>void;
  revision:string;
  back:()=>void;
}) {
  const [page,setPage]=useState<Schema["StoragePage"]>();
  const [search,setSearch]=useState("");
  const [origin,setOrigin]=useState("all");
  const [sort,setSort]=useState("recent");
  const [offset,setOffset]=useState(0);
  const [refresh,setRefresh]=useState(0);
  const [loading,setLoading]=useState(true);
  const [selected,setSelected]=useState(new Set<string>());
  const [pending,setPending]=useState<StoredFile[]>([]);
  const [deleting,setDeleting]=useState(false);
  const [error,setError]=useState("");
  const [notice,setNotice]=useState("");
  const modal=useRef<HTMLDialogElement>(null);
  const all=useRef<HTMLInputElement>(null);
  const list=useRef<HTMLDivElement>(null);

  useEffect(()=>{
    let alive=true;
    setLoading(true);
    const timer=setTimeout(async()=>{
      try {
        const params=new URLSearchParams({origin,sort,search,offset:String(offset),limit:String(pageSize)});
        const next=await workpalApi<Schema["StoragePage"]>("/storage/files?"+params);
        if(!alive)return;
        if(offset && offset>=next.total) {
          setOffset(Math.max(0, Math.ceil(next.total/pageSize)-1)*pageSize);
          return;
        }
        setPage(next);
        onUsage(next.usage);
        setSelected(old=>new Set(next.items.filter(f=>old.has(f.id)).map(f=>f.id)));
        setError("");
      }catch(e) {
        if(alive)setError((e as Error).message);
      }finally{if(alive)setLoading(false);}
    },search?180:0);
    return ()=>{alive=false;clearTimeout(timer);};
  },[search,sort,origin,offset,refresh,revision,onUsage]);
  useEffect(()=>{if(pending.length)modal.current?.showModal();},[pending]);

  const items=page?.items??[];
  const checked=items.filter(f=>selected.has(f.id));
  useEffect(()=>{
    if(all.current)all.current.indeterminate=checked.length>0 && checked.length<items.length;
  },[checked.length,items.length]);
  function reset(next=0){
    setNotice(""); setError(""); setSelected(new Set()); setOffset(next);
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
      onDeleted(ids); setSelected(new Set()); close(); setRefresh(n=>n+1);
    }catch(e){setError((e as Error).message);}
    finally{setDeleting(false);}
  }
  function changePage(next:number){
    reset(next);list.current?.scrollIntoView({block:"start"});
  }
  return <section className="lib-page ps-space">
    <header className="lib-title"><h2>个人空间</h2>
      <button className="lib-quiet" onClick={back}><Icon name="back"/>返回聊天</button>
    </header>
    {page&&<Capacity usage={page.usage}/>}
    <div className="lib-filters">
      <label className="lib-search"><Icon name="search"/>
        <input type="search" aria-label="搜索文件" placeholder="搜索文件名" maxLength={256}
          value={search} onChange={e=>{reset();setSearch(e.target.value);}}/>
      </label>
      <select aria-label="文件排序" value={sort} onChange={e=>{reset();setSort(e.target.value);}}>
        <option value="recent">最新优先</option><option value="size">最大优先</option>
      </select>
    </div>
    <div className="lib-tabs">{categories.map(([id,label])=>
      <button key={id} aria-pressed={origin===id} onClick={()=>{reset();setOrigin(id);}}>{label}</button>
    )}</div>
    {error&&!pending.length&&<p className="error" role="alert">{error} <button onClick={()=>setRefresh(n=>n+1)}>刷新</button></p>}
    {notice&&<p className="ps-notice" role="status">{notice}</p>}
    <div aria-busy={loading} ref={list}>
      {!!items.length&&<div className="ps-batch">
        <label><input ref={all} type="checkbox" aria-label="全选本页" disabled={loading}
          checked={checked.length===items.length} onChange={e=>setSelected(new Set(e.target.checked?items.map(f=>f.id):[]))}/>
          {checked.length?"已选 "+checked.length+" 项":"共 "+page?.total+" 项"}</label>
        {checked.length>0&&<><button disabled={loading} onClick={()=>onUse(checked)}>加入对话</button>
          <button disabled={loading} className="ps-danger" onClick={()=>setPending(checked)}>删除所选</button></>}
      </div>}
      {!items.length&&!error&&<div className="ps-empty" role="status"><Icon name="folder"/>
        {loading?"正在加载文件…":search?"没有匹配的文件":origin==="generated"?"还没有生成文件":
          origin==="uploaded"?"还没有上传文件":"聊天中生成和上传的文件会保存在这里"}</div>}
      <ul className="ps-list">{items.map(file=>{
        const ext=file.name.match(/\.([a-zA-Z0-9]{1,5})$/)?.[1].toUpperCase();
        return <li key={file.id}>
          <input aria-label={"选择 "+file.name} type="checkbox" disabled={loading} checked={selected.has(file.id)}
            onChange={e=>{const ids=new Set(selected);if(e.target.checked)ids.add(file.id);else ids.delete(file.id);setSelected(ids);}}/>
          <span className="of-file-icon" data-ext={ext} aria-hidden="true">{ext||<Icon name="file"/>}</span>
          <div className="ps-name"><a href={file.download_url} download title={file.name}>{file.name}</a>
            <small>{file.origin==="generated"?"已生成":"已上传"}{file.conversation_title&&" · "+file.conversation_title}</small>
          </div>
          <span className="ps-size">{fileSize(file.size)}</span>
          <time dateTime={file.created_at}>{dateFormat.format(new Date(file.created_at))}</time>
          <div className="ps-actions">
            <a href={file.download_url} download title="下载" aria-label={"下载 "+file.name}><Icon name="download"/></a>
            <button title="加入对话" aria-label={"加入对话 "+file.name} disabled={loading} onClick={()=>onUse([file])}><Icon name="plus"/></button>
            <button title="删除" className="ps-danger" aria-label={"删除 "+file.name} disabled={loading} onClick={()=>setPending([file])}><Icon name="trash"/></button>
          </div>
        </li>;
      })}</ul>
    </div>
    {page&&page.total>pageSize&&<footer>
      <button disabled={!offset||loading} onClick={()=>changePage(offset-pageSize)}>上一页</button>
      <span>{offset/pageSize+1} / {Math.ceil(page.total/pageSize)}</span>
      <button disabled={offset+pageSize>=page.total||loading} onClick={()=>changePage(offset+pageSize)}>下一页</button>
    </footer>}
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
