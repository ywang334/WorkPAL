import React,{useEffect,useState} from 'react';
import type {Schema} from './workpal-api';

type Version=Schema['StrategyVersion'];
const status:Record<string,string>={derived_design:'本方案推导',candidate:'候选方案',input_conflict:'输入存在冲突',input_required:'需补齐设计输入'};

export function StrategyDocumentPanel({version,versions,onVersion,onHardware}:{version:Version;versions:Version[];onVersion:(id:string)=>void;onHardware?:(id:string)=>void}){
  const [chapter,setChapter]=useState(''),[tab,setTab]=useState('body');
  useEffect(()=>{setChapter('')},[version.version_id]);
  if(!('document' in version.result))return null;
  const result=version.result,doc=result.document;
  const current=doc.sections.find(s=>s.key===chapter)||doc.sections[0];
  const sources=new Map(doc.sources.map(s=>[s.id,s]));
  const base='/api/v1/strategy/tasks/'+version.task_id+'/versions/'+version.version_id+'/diagrams/';
  const decisions=doc.decision_register?.length?doc.decision_register.map(d=>({
    id:d.id,title:d.title,status:d.status,proposal:d.resolution,
    rationale:'关联 '+d.members.join('、'),impact:d.next_action,chapter:'',
  })):doc.sections.flatMap(s=>s.decisions.map((d,i)=>({id:'D-'+s.key+'-'+(i+1),chapter:s.title,...d})));
  return <section className="cs-panel cs-result cs-document">
    <div className="cs-title-row"><div><span className="cs-eyebrow">控制策略方案</span><h3>{doc.title}</h3><p>{result.delivery_state==='draft'?'评审稿 · 有设计输入或内容需确认':'逻辑方案已整理 · 待工程复核'}</p></div><a className="of-primary" href={version.artifact.download_url} download>下载控制策略方案（Word） ↓</a></div>
    {versions.length>1&&<label>生成时间<select value={version.version_id} onChange={e=>onVersion(e.target.value)}>{versions.map(v=><option key={v.version_id} value={v.version_id}>{v.created_at?new Date(v.created_at).toLocaleString('zh-CN'):'生成记录 '+v.number}</option>)}</select></label>}
    <p>{doc.scope}</p><p>{doc.summary}</p>
    <div className="cs-input-summary"><span>{doc.sections.length} 个章节</span><span>{doc.coverage.tables||0} 张内容表格</span><span>{doc.coverage.diagrams||0} 幅逻辑图</span><span>{doc.coverage.referenced_records||0} 段原文关联</span></div>
    {onHardware&&<button className="of-primary" onClick={()=>onHardware(version.version_id)}>继续物理接口与硬件设计 →</button>}
    <nav className="cs-tabs" aria-label="控制策略结果">{[['body','方案正文'],['figures','图表与状态机'],['decisions','设计推导与待确认'],['sources','原文追溯']].map(([key,label])=><button key={key} className={tab===key?'selected':''} onClick={()=>setTab(key)}>{label}</button>)}</nav>
    {tab==='body'&&<div className="cs-document-layout"><nav aria-label="控制策略章节">{doc.sections.map((s,i)=><button className={s.key===current?.key?'selected':''} key={s.key} onClick={()=>setChapter(s.key)}>{i+1}. {s.title}</button>)}</nav><article className="cs-document-content">{current&&<><h3>{current.title}</h3>{current.blocks.map((b,i)=><section key={i}>{b.heading&&(b.level===3?<h5>{b.heading}</h5>:<h4>{b.heading}</h4>)}{b.text&&<p className="cs-prose">{b.text}</p>}{b.kind==='table'&&<div className="cs-table"><table><thead><tr>{b.columns.map((c,j)=><th key={j}>{c}</th>)}</tr></thead><tbody>{b.rows.map((r,j)=><tr key={j}>{r.map((v,k)=><td key={k}>{v}</td>)}</tr>)}</tbody></table></div>}<details className="cs-source-detail"><summary>原文依据 · {b.source_ids.length} 段</summary>{b.source_ids.map(id=><p key={id}><strong>{sources.get(id)?.locator}</strong><br/>{sources.get(id)?.text}</p>)}</details></section>)}</>}</article></div>}
    {tab==='figures'&&<>{doc.sections.flatMap(s=>s.diagrams.map((d,i)=><article className="cs-detail" key={s.key+'-'+i}><h4>{d.title}</h4><p>{d.scope}</p><div className="cs-diagram"><img src={base+'diagram-'+s.key+'-'+(i+1)} alt={d.title}/></div><div className="cs-table"><table><thead><tr><th>连接</th><th>起点 → 终点</th><th>信号 / 转换条件</th></tr></thead><tbody>{d.edges.map((e,j)=><tr key={j}><td>E{j+1}</td><td>{d.nodes.find(n=>n.id===e.source)?.label} → {d.nodes.find(n=>n.id===e.target)?.label}</td><td>{e.label}</td></tr>)}</tbody></table></div></article>))}{!doc.coverage.diagrams&&<p>本方案的状态和逻辑定义见正文表格。</p>}</>}
    {tab==='decisions'&&<><p>候选设计、真实输入缺口和本次核对意见分别列出。待执行的动态验证按方案中的验证要求开展。</p>{decisions.map(d=><article className="cs-detail" key={d.id}><h4>{d.id} · {d.title}<span className="cs-badge">{status[d.status]}</span></h4><p>{d.proposal}</p><p>依据：{d.rationale}</p><p>影响与后续处理：{d.impact}</p><small>{d.chapter}</small></article>)}{result.checks.length>0&&<h4>需处理的输入或内容</h4>}{result.checks.map(i=><article className="cs-detail" key={i.id}><h4>{i.id}</h4><p>{i.description}</p><p>{i.next_action}</p></article>)}<details><summary>查看内容核对说明</summary><p className="cs-prose">{doc.review_summary}</p></details></>}
    {tab==='sources'&&<><p>{result.input.name}</p><code>{result.input.sha256}</code><p>关联编号用于定位原文，覆盖计数不等同于工程批准。</p>{doc.sources.filter(s=>s.context==='engineering').map(s=><details className="cs-source-detail" key={s.id}><summary>S{s.id} · {s.locator}</summary><p className="cs-prose">{s.text}</p></details>)}</>}
  </section>;
}
