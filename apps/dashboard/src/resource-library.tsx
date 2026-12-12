import {useLayoutEffect, useRef} from "react";
import type {ReactNode} from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type {Agent, Resource, Skill, Tool} from "./office-api";
import {Icon} from "./workpal-chat";

export function Mark({icon,large=false}:{icon:string;large?:boolean}) {
  return <span aria-hidden="true" className={"lib-mark mark-"+icon+(large?" large":"")}><Icon name={icon}/></span>;
}
export function CatalogSearch({value,change,label,hint}:{value:string;change:(v:string)=>void;label:string;hint:string}) {
  return <label className="lib-search"><Icon name="search"/><input type="search" aria-label={label} placeholder={hint} value={value} onChange={e=>change(e.target.value)}/></label>;
}
export function resourceIcon(r:Resource) {
  const name=r.content.title;
  if(/表格|统计|数据/.test(name)) return "table";
  if(/校验|评审|检查|安全/.test(name)) return "shield";
  if(/周报|写作|文稿/.test(name)) return "pencil";
  if(r.category==="automatic-control") return "stack";
  return r.kind==="agent"?"agents":"skills";
}
function metadata(r:Resource){
  return [r.archived?"已归档":r.published_version?"":"草稿",r.builtin?"平台内置":r.visibility==="public"?"公共":"仅自己可见"].filter(Boolean).join(" · ");
}
type LibraryProps={
  skill:boolean; control:boolean; items:Resource[]; filter:string; search:string;
  onFilter:(v:string)=>void; onSearch:(v:string)=>void; category:(control:boolean)=>void;
  create:()=>void; open:(v:Resource)=>void; use:(v:Resource)=>void; busy:boolean;
};
export function ResourceLibrary(p:LibraryProps){
  const title=p.skill?"Skill 中心":"智能体中心", noun=p.skill?"Skill":"智能体";
  const primary=(r:Resource)=>p.skill?"创建智能体":"开始对话";
  const first=!p.skill&&!p.control&&!p.search.trim()&&p.filter==="all"?p.items.find(r=>r.id==="builtin-agent-general-assistant"):undefined;
  return <section className="lib-page" aria-label={title}>
    <header className="lib-title"><div><h2>{title}</h2></div>
      <button className="lib-primary" onClick={p.create}><Icon name="plus"/>创建{p.skill?" Skill":"智能体"}</button></header>
    <div className="lib-filters"><CatalogSearch label="搜索资源" hint={"搜索"+noun+"名称或用途"} value={p.search} change={p.onSearch}/>
      <select aria-label="资源范围" value={p.filter} onChange={e=>p.onFilter(e.target.value)}>{[["all","全部来源"],["mine","我的"],["public","公共"],["builtin","平台内置"],["archived","已归档"]].map(([v,t])=><option value={v} key={v}>{t}</option>)}</select></div>
    {!p.skill&&<nav className="lib-tabs" aria-label="智能体分类">{["常用智能体","自动控制"].map((s,i)=><button key={s} aria-current={p.control===Boolean(i)?"page":undefined} onClick={()=>p.category(Boolean(i))}>{s}</button>)}</nav>}
    {first&&<article className="lib-feature" data-resource={first.id}><div className="lib-feature-info"><Mark icon="agents" large/><div><h3><button onClick={()=>p.open(first)}>{first.content.title}</button></h3><p>{first.content.description}</p></div></div>
      <div className="lib-actions"><button className="lib-primary" disabled={p.busy} onClick={()=>p.use(first)}>开始对话<Icon name="arrow"/></button><button className="lib-quiet" onClick={()=>p.open(first)}>查看详情</button></div></article>}
    {p.items.some(r=>r!==first)&&<><h3 className="lib-group-title">{p.search.trim()?"搜索结果":p.control?"自动控制助手":p.skill?"工作方法":"专用助手"}</h3><div className="lib-grid">{p.items.filter(r=>r!==first).map(r=><article key={r.id} data-resource={r.id} className="lib-item">
      <button className="lib-item-main" aria-label={"查看详情："+r.content.title} onClick={()=>p.open(r)}><Mark icon={resourceIcon(r)}/><span><strong>{r.content.title}</strong><span className="lib-summary">{r.content.description}</span></span></button>
      <div className="lib-item-foot"><small>{metadata(r)}</small>{r.published_version&&!r.archived?<button className="lib-inline" disabled={p.busy} onClick={()=>p.use(r)}>{primary(r)}<Icon name="arrow"/></button>:<button className="lib-inline" onClick={()=>p.open(r)}>查看详情<Icon name="arrow"/></button>}</div>
    </article>)}</div></>}
    {!p.items.length&&<div className="lib-empty"><Mark icon="search"/><h3>没有匹配的{noun}</h3>{(p.filter!=="all"||p.search)&&<button onClick={()=>{p.onFilter("all");p.onSearch("");}}>清除筛选</button>}</div>}
  </section>;
}

function Section({title,children}:{title:string;children:ReactNode}){return <section className="lib-section"><h3>{title}</h3>{children}</section>;}
export function ResourceProfile({r,skills,tools,busy,back,use,edit,change,remove}:{r:Resource;skills:Resource[];tools:Tool[];busy:boolean;back:()=>void;use:()=>void;edit:()=>void;change:(v:unknown)=>void;remove:()=>void}){
  const agent=r.kind==="agent"?r.content as Agent:null;
  const skill=!agent?r.content as Skill:r.category==="automatic-control"?skills.find(s=>s.id===agent.skills[0]?.id)?.content as Skill|undefined:undefined;
  const heading=useRef<HTMLHeadingElement>(null);
  const toolList=<ul className="lib-tags">{r.content.tools.map(id=><li key={id}>{tools.find(t=>t.id===id)?.title??id}</li>)}</ul>;
  useLayoutEffect(()=>{heading.current?.closest(".of-content")?.scrollTo({top:0});heading.current?.focus({preventScroll:true});},[r.id]);
  return <article className="lib-profile" aria-label={r.kind==="agent"?"智能体详情":"Skill 详情"}>
    <button className="lib-back" onClick={back}><Icon name="back"/>返回{agent?"智能体中心":"Skill 中心"}</button>
    <header className="lib-profile-title"><Mark icon={resourceIcon(r)} large/><div><small>{metadata(r)}</small><h2 tabIndex={-1} ref={heading}>{r.content.title}</h2><p>{r.content.description}</p></div>
      <div className="lib-actions"><button className="lib-primary" disabled={busy||r.archived||!r.published_version} onClick={use}>{agent?"开始对话":"用此 Skill 创建智能体"}<Icon name="arrow"/></button>
        {r.editable&&!r.archived&&<button onClick={edit}>编辑草稿</button>}</div>
    </header>
    {r.archived&&<p role="status" className="lib-notice">此资源已归档，可在资源管理中恢复。</p>}
    {skill?.applicability&&<Section title="适用条件"><p>{skill.applicability}</p></Section>}
    {skill?.inputs&&<Section title="输入要求"><p>{skill.inputs}</p></Section>}
    {!!(skill?.instructions||r.content.instructions)&&<Section title={agent?"工作要求":"执行步骤"}><div className="lib-prose"><Markdown remarkPlugins={[remarkGfm]} components={{img:()=>null}}>{skill?.instructions||r.content.instructions}</Markdown></div></Section>}
    {skill?.output_format&&<Section title="输出要求"><p>{skill.output_format}</p></Section>}
    {skill?.exceptions&&<Section title="异常处理"><p>{skill.exceptions}</p></Section>}
    {!!agent?.examples.length&&<Section title="示例问题"><ul className="lib-examples">{agent.examples.map((x,i)=><li key={i}>{x}</li>)}</ul></Section>}
    {!!agent?.skills.length&&<Section title="绑定的 Skill"><ul className="lib-tags">{agent.skills.map(ref=><li key={ref.id}><Icon name="skills"/>{skills.find(s=>s.id===ref.id)?.content.title??"不可用的 Skill"}</li>)}</ul></Section>}
    {r.content.tools.length>0&&<Section title={agent?"搭配工具":"依赖工具"}>{r.content.tools.length>6?<details><summary>查看 {r.content.tools.length} 个工具</summary>{toolList}</details>:toolList}</Section>}
    {r.editable&&<Section title="资源管理"><div className="lib-actions">{!r.archived&&<button onClick={()=>change({visibility:r.visibility==="public"?"private":"public"})}>{r.visibility==="public"?"设为私有":"设为公共"}</button>}
      <button onClick={()=>change({archived:!r.archived})}>{r.archived?"恢复资源":"归档资源"}</button><button className="lib-danger" onClick={remove}>删除资源</button></div></Section>}
  </article>;
}
