import {useEffect, useState, type CSSProperties} from 'react';
import type {Schema} from './workpal-api';

type Run=Schema['CardRun'];
const legacyPhases=['资料准备','专业提取','问题补全','交叉复核','生成 Word'];
const parallelPhases=['资料准备','任务分配','子智能体并行','统一审核','生成 Word'];
const roles:Record<string,string>={
  'requirements-source':'资料整理','requirements-control':'主控',
  'requirements-function':'控制功能','requirements-mode':'控制模式',
  'requirements-performance':'控制指标','requirements-protection':'保护定值',
  'requirements-measurement':'测控配置','requirements-auditor':'审核',
};
const agentIds=['requirements-function','requirements-mode','requirements-performance','requirements-protection','requirements-measurement'];
const statusNames:Record<string,string>={queued:'排队中',running:'分析中',completed:'执行完成',failed:'执行失败',interrupted:'已中断',result_unknown:'结果待确认',cancelled:'已取消'};
const kinds:Record<string,string>={started:'开始执行',progress:'执行动态',completed:'分析摘要',retry:'正在修复',warning:'待复核',failed:'需要处理',recovered:'恢复记录',published:'交付记录'};
const countNames:Record<string,string>={control_functions:'功能',operating_modes:'模式',performance_metrics:'指标',protection_requirements:'保护',measurement_requirements:'测控'};

function duration(seconds:number){
  const value=Math.max(0,Math.floor(seconds));
  return value<60?`${value} 秒`:`${Math.floor(value/60)} 分 ${value%60} 秒`;
}
function phase(run:Run){
  if(['parallel-v2','document-v3'].includes(run.harness_version||''))return ({queued:0,plan:1,analysis:2,editing:2,audit:3,revision:4,export:run.harness_version==='document-v3'?5:4} as Record<string,number>)[run.stage]??0;
  if(run.request.operation==='audit')return 3;
  if(run.stage==='export')return 4;
  const match=run.stage.match(/^r(\d)/);
  return match?Math.min(3,Number(match[1])):0;
}

export function RequirementsRun({run,connected=true,onRecover,recovering=false,disabled=false}:{run:Run;connected?:boolean;onRecover?:()=>void;recovering?:boolean;disabled?:boolean}){
  const [now,setNow]=useState(Date.now());
  const [chosenRole,setChosenRole]=useState<string|null>(null);
  const [showAll,setShowAll]=useState(false);
  const parallel=['parallel-v2','document-v3'].includes(run.harness_version||'');
  const reused=(run.request.review_mode==='basic'||run.harness_version==='document-v3')&&run.request.operation==='generate'&&run.request.baseline?.kind==='generated_card'&&!run.request.source_ids.length&&!run.request.current_information.trim()&&!run.request.issue_ids.length&&!run.request.rebuild_from_sources;
  const document=run.harness_version==='document-v3';
  const currentAgentIds=document?Object.keys(run.stage_totals||{}).filter(id=>roles[id]):agentIds;
  const phases=reused?['校验已有需求','生成 Word']:document?['资料准备','结构规划','编写与整理','全文核对','定向修订','生成 Word']:parallel&&run.request.review_mode==='basic'?['资料准备','任务分配','子智能体并行','基础审核','生成 Word']:parallel?parallelPhases:legacyPhases;
  const activeStages=run.active_stages||[];
  const running=connected&&['queued','running'].includes(run.status);
  useEffect(()=>{setChosenRole(null);setShowAll(false)},[run.run_id]);
  useEffect(()=>{if(!running)return;const timer=setInterval(()=>setNow(Date.now()),1000);return()=>clearInterval(timer)},[running]);
  const role=chosenRole??(parallel&&run.stage==='analysis'?(currentAgentIds[0]||'requirements-function'):'all');
  const events=run.events||[];
  const selected=[...events].reverse().filter(event=>role==='all'||event.role===role);
  const visible=showAll?selected:selected.slice(0,8);
  const current=reused?(run.stage==='export'?1:0):phase(run);
  const activeStep=[...events].reverse().find(event=>event.stage===run.stage&&event.kind==='started');
  const end=running?now:Date.parse(run.updated_at);
  const elapsed=(end-Date.parse(run.created_at))/1000;
  const stepElapsed=activeStep?(now-Date.parse(activeStep.at))/1000:0;
  const waiting=running&&activeStep&&stepElapsed>=45;
  const title=activeStep?.role?roles[activeStep.role]:phases[current];
  const batches=run.stage.match(/batch-(\d+)/);
  const totals=Object.entries(document?{document_parts:'编写部分',document_blocks:'正文与表格'}:countNames).map(([key,label])=>({label,count:run.draft_counts?.[key]||0}));
  const hasDraft=totals.some(item=>item.count>0);
  const partial=!!run.incomplete_stages?.length;
  const hasAgents=parallel&&events.some(event=>event.stage.startsWith('analysis/'));
  const focusedActive=[...activeStages].filter(step=>role==='all'||step.role===role).sort((a,b)=>Date.parse(b.started_at)-Date.parse(a.started_at))[0];
  const selectRole=(value:string)=>{setChosenRole(value);setShowAll(false)};
  const recoverButton=onRecover&&run.recoverable!==false?<button className="rq-recover-inline" type="button" disabled={disabled||recovering} onClick={onRecover}>{recovering?'正在恢复…':run.status==='result_unknown'?'查询原执行结果':'继续原执行'}</button>:null;

  return <section className="rq-execution" aria-label="分析执行过程">
    <div className="rq-status" role="status">
      <strong className={running?'rq-live-status':''}>{connected?statusNames[run.status]:'状态待查询'}</strong>
      {parallel&&<span>{phases[current]}{activeStages.length>0?` · ${activeStages.length} 项执行中`:''}</span>}
      {!parallel&&run.round&&<span>第 {run.round} 轮 · {title}{batches?` · 资料批 ${batches[1]}`:''}</span>}
      {!parallel&&<span>已处理 {run.completed_stages} 个执行步骤</span>}
      {run.cancel_requested&&['queued','running','interrupted','result_unknown'].includes(run.status)&&<span>取消处理中</span>}
    </div>
    <ol className="rq-plan" aria-label="分析计划" style={{'--rq-phase-count':phases.length} as CSSProperties}>
      {phases.map((name,index)=>{
        const done=run.status==='completed'||index<current;
        const active=index===current&&run.status!=='completed';
        return <li key={name} className={done?'done':active?'current':''} aria-current={active?'step':undefined}>
          <span>{done?'✓':index+1}</span><strong>{name}</strong>
        </li>;
      })}
    </ol>
    <div className="rq-execution-meta"><span>{reused?'复用已保存结果':run.model_name||'平台配置模型'}</span><span>已用时 <strong>{duration(elapsed)}</strong></span></div>
    {hasAgents&&<div className="rq-parallel-work">
      <div className="rq-parallel-heading"><strong>{document?'章节智能体并行':'五个子智能体并行'}</strong></div>
      <div className="rq-professional-grid" role="tablist" aria-label="子智能体">
        {currentAgentIds.map(id=>{
          const steps=activeStages.filter(step=>step.role===id);
          const done=events.filter(event=>event.role===id&&event.stage.startsWith('analysis/')&&event.kind==='completed').length;
          const blocked=events.some(event=>event.role===id&&event.stage.startsWith('analysis/')&&event.kind==='warning'&&event.title==='任务仍待复核');
          const total=run.stage_totals?.[id];
          const state=steps.length?'执行中':blocked?'待复核':done&&(!total||done>=total)?'已完成':done?'继续分析':'等待执行';
          return <button type="button" role="tab" aria-selected={role===id} aria-controls="rq-agent-activity" key={id} onClick={()=>selectRole(id)} className={'rq-agent-tab '+(role===id?'selected ':'')+(steps.length?'working':blocked?'needs-review':done?'saved':'')}>
            <strong>{roles[id]}</strong><span><i aria-hidden="true"/>{state}</span>
          </button>;
        })}
      </div>
    </div>}
    {running&&parallel&&focusedActive&&<div className="rq-agent-current" role="status" aria-label="当前执行状态">
      <div><span className="rq-work-indicator" aria-hidden="true"/><strong>{focusedActive.activity||focusedActive.title}</strong><time>{duration((now-Date.parse(focusedActive.started_at))/1000)}</time></div>
      {focusedActive.detail&&<p>{focusedActive.detail}</p>}
      {focusedActive.output_characters>0&&<span className="rq-response-count">已接收 {focusedActive.output_characters.toLocaleString('zh-CN')} 字</span>}
    </div>}
    {running&&parallel&&run.stage==='audit'&&!focusedActive&&<p>正在汇总审核结果</p>}
    {running&&!parallel&&<div className="rq-current-work"><span className="rq-work-indicator" aria-hidden="true"/><div><strong>{waiting?'正在等待模型返回':activeStep?.title||'正在准备分析'}</strong>{activeStep?.summary&&<p>{activeStep.summary}</p>}</div></div>}
    {run.status==='failed'&&<div className="of-callout" role="alert"><span>执行已停止，未完成全部分析阶段。{run.recoverable===false?'请保留以下错误信息，修正后重新发起分析。':'可以从已保存的阶段恢复。'}</span>{recoverButton}</div>}
    {run.status==='result_unknown'&&<div className="of-callout" role="status"><span>原请求结果待确认，查询时会保留已保存成果。</span>{recoverButton}</div>}
    {run.status==='interrupted'&&<div className="of-callout" role="status"><span>执行已中断，可以从已保存的阶段恢复。</span>{recoverButton}</div>}
    {partial&&<p className="rq-incomplete" role="status">{run.incomplete_stages.length} 个步骤未形成有效增量，已登记为关键遗留。{run.status==='completed'?'本次生成的是待补充草稿，不能视为已完成全部工程复核。':'其他有效结果继续保留，最终审核会列明缺口。'}</p>}
    {hasDraft&&<div className="rq-saved-results"><strong>已保存的需求</strong>{totals.map(item=><span key={item.label}>{item.label} <b>{item.count}</b></span>)}</div>}
    {events.length>0&&<div className="rq-activity" id="rq-agent-activity">
      <div className="rq-activity-heading"><h4>{role==='all'?'执行动态':roles[role]+' · 执行动态'}</h4>
        {parallel?<button type="button" className={'rq-all-activity '+(role==='all'?'selected':'')} aria-pressed={role==='all'} onClick={()=>selectRole('all')}>全部动态</button>:<label>查看智能体<select aria-label="筛选执行记录专业" value={role} onChange={event=>selectRole(event.target.value)}><option value="all">全部</option>{Object.entries(roles).map(([id,label])=><option key={id} value={id}>{label}</option>)}</select></label>}
      </div>
      <ol className="rq-timeline" aria-label="执行时间线">{visible.map((event,index)=><li key={event.event_id} className={'rq-event-'+event.kind+(index===0?' rq-event-latest':' rq-event-old')} data-event-time={event.at}>
        <span className="rq-event-dot" aria-hidden="true"/>
        <article><div><strong>{event.title}</strong><span className="rq-event-meta">{event.role?roles[event.role]+' · ':''}{kinds[event.kind]}{event.attempt>1?` · 第 ${event.attempt} 次尝试`:''}</span><time dateTime={event.at}>{new Date(event.at).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit'})}</time></div>
          {event.summary&&(event.summary.length>180?<details className="rq-event-summary"><summary>{event.summary.slice(0,120)}… <span>展开</span></summary><p>{event.summary}</p></details>:<p>{event.summary}</p>)}
          {(event.input_records>0||event.duration_seconds!=null)&&<footer>{event.input_records>0&&<span>{event.input_records} 条原文</span>}{event.duration_seconds!=null&&<span>{duration(event.duration_seconds)}</span>}</footer>}
        </article>
      </li>)}</ol>
      {selected.length>8&&<button className="rq-log-toggle" onClick={()=>setShowAll(value=>!value)}>{showAll?'收起':'查看更多记录'}</button>}
      {selected.length===0&&<p>等待此子智能体开始执行。</p>}
    </div>}
    {run.error&&<details className="rq-error-detail" open={run.status==='failed'}><summary>查看执行错误</summary><p>{run.error_code} · {run.error}</p></details>}
  </section>;
}
