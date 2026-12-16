import React from 'react';
import type {Schema} from './workpal-api';
type Run=Schema['HardwareRun'];
const labels:Record<string,string>={pending:'等待开始',running:'正在执行',completed:'已完成',failed:'执行失败',unknown:'结果待确认',cancelled:'已取消'};
const phases=[['plan','范围规划'],['author','并发展开'],['topology','硬件规划'],['review','审查与修订'],['export','工作簿导出']] as const;
function phase(key:string){return key.includes('/author/')?'author':key.includes('/topology')?'topology':key.includes('/review')||key.includes('/repair')?'review':key.includes('/plan')?'plan':'author'}
function duration(start?:string|null,end?:string|null){if(!start)return '';const seconds=Math.max(0,Math.floor(((end?Date.parse(end):Date.now())-Date.parse(start))/1000));return seconds<60?`${seconds}秒`:`${Math.floor(seconds/60)}分${seconds%60}秒`}
export function isWorkbookRun(run:Run|null){return !!run&&(run.steps.some(s=>s.key.startsWith('workbook/'))||!run.steps.length&&run.request?.workflow==='hardware-workbook-v2')}
export function HardwareProgress({run}:{run:Run}){
  const active=['queued','running'].includes(run.status);
  const current=run.steps.filter(s=>['running','failed','unknown'].includes(s.status));
  const completed=run.steps.filter(s=>s.status==='completed').length;
  const activePhase=current.length?phase(current[current.length-1].key):run.stage==='export'?'export':run.stage==='parallel'?'author':run.stage==='design'?'topology':run.stage==='audit'?'review':'plan';
  return <div className="hw-progress" data-run-id={run.run_id}>
    <ol className="cs-stages">{phases.map(([key,title],i)=>{const items=run.steps.filter(s=>phase(s.key)===key);const here=activePhase===key;const done=run.status==='completed'||items.length>0&&items.every(s=>s.status==='completed');return <li key={key} aria-current={here&&active?'step':undefined} className={here&&run.status==='failed'?'failed':here&&run.status==='interrupted'?'waiting':here&&active?'current':done?'done':''}><span>{i+1}</span>{title}{here&&run.status==='failed'?' · 已停止':here&&run.status==='interrupted'?' · 待确认':''}</li>})}</ol>
    <p className="hw-caption">已完成 {completed} / {run.steps.length} 个步骤 · 接口展开最多4路并发{run.created_at?` · 本次已用时 ${duration(run.created_at,active?null:run.updated_at)}`:''}</p>
    <div className="cs-agents">{current.length?current.map(s=><article key={s.key} className={s.status==='failed'?'hw-agent-failed':''}><span className="cs-agent-label">{s.title}</span><strong>{labels[s.status]}</strong><p>{s.activity||s.summary}</p>{s.started_at&&<small>已等待 {duration(s.started_at,active?null:run.updated_at)}</small>}{s.characters>0&&<p>已接收 {s.characters} 字</p>}</article>):active?<article><span className="cs-agent-label">{phases.find(([k])=>k===activePhase)?.[1]}</span><strong>{run.status==='queued'?'等待执行':'正在整理结果'}</strong></article>:<p className="hw-caption">{run.status==='completed'?'执行已完成，工作簿可下载。':run.status==='cancelled'?'执行已取消。':'执行已停止，原有步骤和结果已保留。'}</p>}</div>
    {run.steps.length>0&&<details className="cs-record hw-step-history"><summary>查看全部步骤（{run.steps.length}）</summary>{run.steps.map(s=><div key={s.key}><span><strong>{s.title} · {labels[s.status]}</strong><p>{s.summary||s.activity}</p>{s.started_at&&<small>{duration(s.started_at,s.finished_at||(!active?run.updated_at:null))}</small>}</span></div>)}</details>}
  </div>;
}
