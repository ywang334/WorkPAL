import React, {useEffect, useRef, useState} from 'react';
import {workpalApi, type Schema} from './workpal-api';
import './strategy.css';
import './hardware.css';
import './detail.css';

type Task=Schema['DetailTask']; type Run=Schema['DetailRun'];
type Version=Schema['DetailVersion']; type Source=Schema['DetailSource'];
const prefix='/detail';
const inputs=[['card','测控需求','.docx'],['strategy','控制策略方案','.docx'],['io','I/O信号分配表','.xlsx'],['diagram','硬件配置图','.pdf,.xlsx'],['regulations','补充运行规程（选填）','.docx,.pdf,.md,.txt']] as const;
const roles=[['detail-safety','故障安全设计'],['detail-cases','操控功能与控制用例'],['detail-integration','系统集成与全局审查']] as const;
const stages=[['prepare','冻结输入'],['parallel','并行设计'],['merge','汇合与预算'],['integration','全局审查'],['validate','校验与追溯'],['export','生成方案']] as const;
const labels:Record<string,string>={line_break:'信号断线',card_failure:'卡件失效',communication_loss:'通信中断',power_loss:'供电异常',controller_failure:'控制器故障',redundancy_loss:'冗余丧失',actuator_failure:'执行机构故障',output_ownership:'输出归属',priority:'优先关系',entry_boundaries:'进入条件与边界',exit_recovery:'退出与恢复',combined_events:'组合事件',hardware_feasibility:'硬件可行性',queued:'等待执行',running:'正在执行',completed:'已完成',failed:'执行失败',interrupted:'待恢复',cancelled:'已取消',pending:'等待开始',unknown:'待确认',draft:'草稿',ready_for_review:'待工程复核',conditional:'附条件响应',responded:'设计已响应',unresponded:'未响应',not_applicable:'有依据不适用',applicable:'适用',meets:'满足',fails:'不满足',insufficient:'证据不足',reviewed:'已进行语义审查',open:'未解决',exclusive:'互斥',compatible:'可并行',unresolved:'未解决',major:'主要',critical:'严重',minor:'一般',info:'提示'};
function waitTime(start:string){return `${Math.max(0,Math.floor((Date.now()-Date.parse(start))/1000))}秒`}

export function DetailWorkspace(){
  const hash=location.hash.split('/');
  const [selected,setSelected]=useState<string|null>(hash[1]||null),[tasks,setTasks]=useState<Task[]>([]);
  const [task,setTask]=useState<Task|null>(null),[run,setRun]=useState<Run|null>(null),[versions,setVersions]=useState<Version[]>([]);
  const [versionId,setVersionId]=useState(''),[draftId,setDraftId]=useState<string|null>(null),[expected,setExpected]=useState<string|null>(null);
  const [sources,setSources]=useState<Source[]>([]),[project,setProject]=useState(''),[information,setInformation]=useState(''),[strict,setStrict]=useState(false);
  const [hardwareMode,setHardwareMode]=useState<'unified'|'separate'>('unified');
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[connected,setConnected]=useState(true),[tab,setTab]=useState('cases'),[query,setQuery]=useState(''),[onlyOpen,setOnlyOpen]=useState(false);
  const submission=useRef<{body:string;key:string}|null>(null);
  const draftPromise=useRef<Promise<string>|null>(null);
  const version=versions.find(v=>v.version_id===versionId)||versions[0]; const result=version?.result;
  const active=!!run&&['queued','running'].includes(run.status);
  async function refresh(){setTasks((await workpalApi<Schema['DetailTasks']>(prefix+'/tasks')).items)}
  useEffect(()=>{void refresh().catch(e=>setError(e.message))},[]);
  useEffect(()=>{
    if(!selected){setTask(null);setRun(null);setVersions([]);return}
    let alive=true,loading=false,loaded:string|null|undefined=undefined;
    const load=async()=>{
      if(loading)return; loading=true;
      try{
        const t=await workpalApi<Task>(`${prefix}/tasks/${selected}`);
        if(!alive)return;
        const r=t.current_run_id?await workpalApi<Run>(`${prefix}/runs/${t.current_run_id}`):null;
        if(!alive)return;
        const latest=r?.version_id||t.current_version_id||null;
        if(loaded!==latest){const v=await workpalApi<Schema['DetailVersions']>(`${prefix}/tasks/${selected}/versions`);if(!alive)return;loaded=latest;setVersions(v.items);if(latest)void refresh().catch(()=>{})}
        setTask(t);setRun(r);setConnected(true);
      }catch(e){if(alive){setConnected(false);setError((e as Error).message)}}finally{loading=false}
    };void load();const timer=setInterval(load,1200);window.addEventListener('focus',load);return()=>{alive=false;clearInterval(timer);window.removeEventListener('focus',load)};
  },[selected]);
  function choose(id:string){setSelected(id);setVersionId('');setQuery('');setTab('cases');setError('');history.replaceState(null,'','#detail/'+id)}
  function newForm(){setSelected(null);setDraftId(null);draftPromise.current=null;setExpected(null);setSources([]);setProject('');setInformation('');setStrict(false);setHardwareMode('unified');setError('');submission.current=null;history.replaceState(null,'','#detail')}
  function revise(){if(!task||!run?.request)return;setSelected(null);setDraftId(task.task_id);setExpected(task.current_version_id||null);const chosen=task.sources.filter(s=>run.request?.source_ids.includes(s.source_id));setSources(chosen);const io=chosen.find(s=>s.kind==='io'),diagram=chosen.find(s=>s.kind==='diagram');setHardwareMode(io&&(!diagram||io.sha256===diagram.sha256)&&io.name.endsWith('.xlsx')?'unified':'separate');setProject(task.project);setInformation(run.request.information||'');setStrict(run.request.review_mode==='strict');submission.current=null;history.replaceState(null,'','#detail')}
  async function ensureDraft(){if(draftId)return draftId;if(draftPromise.current)return draftPromise.current;if(!project.trim())throw new Error('请先填写项目名称。');draftPromise.current=workpalApi<Task>(prefix+'/tasks',{schema_version:'1.0',project:project.trim()}).then(t=>{setDraftId(t.task_id);return t.task_id}).catch(error=>{draftPromise.current=null;throw error});return draftPromise.current}
  async function upload(file:File,kind:Source['kind']){setBusy(true);setError('');try{const id=await ensureDraft();const body=new FormData();body.append('files',file);body.append('kind',kind);const s=await workpalApi<Source>(`${prefix}/tasks/${id}/sources`,body);setSources(old=>[...old.filter(v=>v.kind!==kind),s]);await refresh()}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  function changeHardwareMode(mode:'unified'|'separate'){if(mode!==hardwareMode){setHardwareMode(mode);setSources(old=>old.filter(s=>!['io','diagram'].includes(s.kind)))}}
  async function start(e:React.FormEvent){e.preventDefault();setBusy(true);setError('');try{const id=await ensureDraft();const body={schema_version:'1.0',source_ids:sources.map(s=>s.source_id),information,review_mode:strict?'strict':'basic',expected_version_id:expected};const serialized=JSON.stringify(body);if(submission.current?.body!==serialized)submission.current={body:serialized,key:crypto.randomUUID?.()||String(Date.now())};const r=await workpalApi<Run>(`${prefix}/tasks/${id}/runs`,body,'POST',submission.current.key);submission.current=null;choose(id);setRun(r);await refresh()}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  async function command(action:'recover'|'cancel'){if(!run)return;setBusy(true);try{setRun(await workpalApi<Run>(`${prefix}/runs/${run.run_id}/${action}`,{schema_version:'1.0'}));setError('')}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  const designSteps=run?.steps.filter(step=>step.key.startsWith('doc-'))||[];
  const stage=run?.stage==='audit'?'validate':run?.stage;
  const filteredCases=result?.cases.filter(c=>!query||`${c.id} ${c.title} ${c.entry} ${c.logic}`.toLowerCase().includes(query.toLowerCase()))||[];
  const filteredTrace=result?.trace.filter(t=>(!onlyOpen||t.status!=='responded')&&(!query||`${t.requirement_id} ${t.title} ${t.criteria}`.toLowerCase().includes(query.toLowerCase())))||[];
  return <div className="cs-workspace hw-workspace dd-workspace">
    <section className="cs-intro"><div><span className="cs-eyebrow">控制工程 · 第四阶段</span><h2>测控系统详细设计</h2><p>融合需求、策略与硬件边界，形成逐工况用例、需求追溯及预期效果评估。</p></div><button disabled={busy} onClick={newForm}>＋ 新建设计</button></section>
    {error&&<div className="error" role="alert">{error}<button onClick={()=>setError('')}>关闭</button></div>}
    <div className="cs-columns"><aside className="cs-history"><h3>设计记录</h3>{tasks.length?tasks.map(t=><button key={t.task_id} className={selected===t.task_id?'selected':''} onClick={()=>choose(t.task_id)}>{t.project}<small>{t.current_version_id?'查看方案与追溯':'查看输入与执行过程'}</small></button>):<p>选择需求、策略和第三阶段硬件设计资料。</p>}</aside><main className="cs-main">
      {!selected?<form className="cs-panel" onSubmit={start}><h3>设计输入</h3><fieldset disabled={busy}>
        <label>项目名称<input required maxLength={100} value={project} onChange={e=>setProject(e.target.value)} placeholder="例如：AP1000主给水系统"/></label>
        <div className="hw-input-mode" role="group" aria-label="硬件资料格式"><button type="button" aria-pressed={hardwareMode==='unified'} onClick={()=>changeHardwareMode('unified')}>统一Excel</button><button type="button" aria-pressed={hardwareMode==='separate'} onClick={()=>changeHardwareMode('separate')}>分别上传文件</button></div>
        <div className="dd-inputs">{inputs.filter(([kind])=>hardwareMode==='separate'||!(['io','diagram'].includes(kind))).map(([kind,title,accept])=>{const source=sources.find(s=>s.kind===kind);return <div key={kind}><label>{title}<input aria-label={'上传'+title} type="file" accept={accept} onChange={e=>{if(e.target.files?.[0])void upload(e.target.files[0],kind);e.target.value=''}}/></label>{source&&<p><strong>{source.name}</strong><small>{source.count}项已读取 · <a href={source.download_url} download>查看原件</a></small></p>}</div>})}</div>
        {hardwareMode==='unified'&&<div className="hw-unified-upload"><label>物理接口与硬件设计（统一Excel）<input aria-label="上传统一硬件设计工作簿" type="file" accept=".xlsx" onChange={e=>{if(e.target.files?.[0])void upload(e.target.files[0],'io');e.target.value=''}}/></label>{sources.find(s=>s.kind==='io')&&<p><strong>{sources.find(s=>s.kind==='io')!.name}</strong> · 工作簿已读取</p>}</div>}

        <label>设计补充说明<textarea rows={3} maxLength={8000} value={information} onChange={e=>setInformation(e.target.value)} placeholder="补充运行边界、安全约束和已确认的设计变更。"/></label>
        <label className="cs-review"><input type="checkbox" checked={strict} onChange={e=>setStrict(e.target.checked)}/>展开跨章节工程复核</label>
        <div className="cs-method"><span>章节与用例并行设计</span><b>→</b><span>一致性复核</span><b>→</b><span>追溯与导出</span></div>
        <p className="cs-boundary">保留上游假设与未决事项；预期评估和已执行验证分别记录。</p>
        <button className="of-primary" type="submit" disabled={busy||inputs.slice(0,hardwareMode==='unified'?3:4).some(([kind])=>!sources.some(s=>s.kind===kind))}>{busy?'正在读取资料…':'开始测控系统详细设计 →'}</button>
      </fieldset></form>:<>
        <section className="cs-panel dd-execution" data-run-id={run?.run_id}><div className="cs-title-row"><div><h3>{task?.project||'测控系统详细设计'}</h3><p>{run?labels[run.status]:'读取记录中'}{run?.cancel_requested&&run.status!=='cancelled'?' · 正在确认取消':''}</p>{run?.created_at&&<small>本次执行开始：{new Date(run.created_at).toLocaleString('zh-CN',{hour12:false})}</small>}</div><div className="cs-actions">{!active&&run?.request&&<button disabled={busy} onClick={revise}>补充后重新设计</button>}{(active||run?.recoverable)&&!run?.cancel_requested&&<button disabled={busy} onClick={()=>void command('cancel')}>取消执行</button>}{run?.recoverable&&<button disabled={busy} onClick={()=>void command('recover')}>{run.cancel_requested?'继续确认取消':'继续原执行'}</button>}</div></div>
          {!connected&&<p role="status">正在重新连接；执行记录已保存。</p>}
          <ol className="cs-stages">{stages.map(([key,title],i)=><li key={key} className={run?.status==='completed'?'done':stage===key?(run?.status==='failed'?'failed':'current'):stages.findIndex(s=>s[0]===stage)>i?'done':''}><span>{i+1}</span>{title}{stage===key&&run?.status==='failed'?' · 已停止':''}</li>)}</ol>
          {designSteps.length>0?<details className="cs-record" open>
            <summary>章节与用例进度 · {designSteps.filter(step=>step.status==='completed').length}/{designSteps.length} 批已完成</summary>
            <div className="cs-agents">{designSteps.map(step=><article key={step.key} className={step.status==='failed'?'hw-agent-failed':''}><span className="cs-agent-label">{step.title}</span><strong>{labels[step.status]}</strong><p>{step.activity}</p>{step.status==='running'&&step.characters>0&&<small>已接收 {step.characters} 字</small>}</article>)}</div>
          </details>:<div className="cs-agents">{roles.map(([role,title])=>{const s=run?.steps.find(s=>s.role===role);const stoppedBeforeSend=!s&&role==='detail-integration'&&run?.stage==='integration'&&run.status==='failed'&&run.error_code==='STRATEGY_CONTEXT_BUDGET';return <article key={role} className={s?.status==='failed'||stoppedBeforeSend?'hw-agent-failed':''}><span className="cs-agent-label">{title}</span><strong>{s?labels[s.status]:stoppedBeforeSend?'发送前检查失败':'等待开始'}</strong><p>{s?.activity||(stoppedBeforeSend?'集成请求尚未发送，已保留前两路结果':role==='detail-integration'?'等待两路设计汇合':'读取同一版设计输入')}</p>{s?.status==='running'&&s.started_at&&<small>已等待 {waitTime(s.started_at)}</small>}{s?.summary&&<p className="cs-summary">{s.summary}</p>}{s?.status==='running'&&s.characters>0&&<small>已接收 {s.characters} 字</small>}</article>})}</div>}
          {run&&<><div className="cs-latest" role="status"><strong>{run.events.at(-1)?.title}</strong><p>{run.events.at(-1)?.detail}</p></div><details className="cs-record"><summary>查看执行记录</summary>{run.events.map((e,i)=><div key={i}><time>{new Date(e.at||Date.now()).toLocaleTimeString('zh-CN')}</time><span><strong>{e.title}</strong><p>{e.detail}</p></span></div>)}{run.steps.filter(s=>s.role==='detail-audit').map(s=><p key={s.key}>独立复审：{labels[s.status]} · {s.summary||s.activity}</p>)}</details></>}
          {run?.error&&<p className="error" role="alert">{run.error}</p>}
        </section>
        {result&&version&&<section className="cs-panel cs-result"><div className="cs-title-row"><div><span className="cs-eyebrow">详细设计</span><h3>{result.delivery_state==='draft'?'详细设计草稿 · 存在待确认事项':'详细设计已整理 · 待工程复核'}</h3><p>{result.integration.summary}</p></div><div className="hw-downloads">{version.artifacts.map(a=><a className={a.key==='word'?'of-primary':''} key={a.key} href={a.download_url} download>{a.key==='word'?'下载详细设计方案（Word）':a.key==='trace'?'下载需求追溯矩阵（Excel）':'下载结构化设计（JSON）'} ↓</a>)}</div></div>
          {versions.length>1&&<label>生成时间<select value={version.version_id} onChange={e=>setVersionId(e.target.value)}>{versions.map(v=><option key={v.version_id} value={v.version_id}>{v.created_at?new Date(v.created_at).toLocaleString('zh-CN'):'生成记录 '+v.number}</option>)}</select></label>}
          <div className="hw-metrics">{['原始需求','控制用例','未响应需求','未决共享输出关系'].map(k=><span key={k}><strong>{result.metrics[k]}</strong>{k}</span>)}</div>
          <nav className="cs-tabs" aria-label="详细设计结果">{[...(result.document?[['design','方案正文']]:[]),['cases','控制用例'],['safety','故障安全'],['logic','全局逻辑审查'],['trace','需求追溯'],['effects','预期效果'],['issues',`未决事项 ${result.checks.length}`],['sources','输入追溯']].map(([key,title])=><button key={key} className={tab===key?'selected':''} onClick={()=>{setTab(key);setQuery('')}}>{title}</button>)}</nav>
          {tab==='design'&&result.document&&Object.entries(result.document.chapters).map(([title, chapter])=><details className="dd-case" key={title}>
            <summary>{title}</summary>
            {chapter.blocks.map((block,i)=><article className="cs-detail" key={i}>
              <h4>{block.title}</h4>
              {block.text.split('\n').filter(Boolean).map((line,j)=><p key={j}>{line}</p>)}
              {!!block.rows?.length&&<div className="cs-table"><table><thead><tr>{block.columns?.map((col,j)=><th key={j}>{col}</th>)}</tr></thead><tbody>{block.rows.map((row,j)=><tr key={j}>{row.map((cell,k)=><td key={k}>{cell}</td>)}</tr>)}</tbody></table></div>}
            </article>)}
          </details>)}
          {(tab==='cases'||tab==='trace')&&<div className="hw-filter"><input aria-label="筛选详细设计条目" value={query} onChange={e=>setQuery(e.target.value)} placeholder="搜索编号、对象或条件"/>{tab==='trace'&&<label><input type="checkbox" checked={onlyOpen} onChange={e=>setOnlyOpen(e.target.checked)}/>仅看未闭合项</label>}</div>}
          {tab==='cases'&&<><p>共 {filteredCases.length} 个用例。展开查看进入、退出、逻辑及控制输出。</p>{filteredCases.map(c=><details className="dd-case" key={c.id}><summary><strong>{c.id}</strong> {c.title}</summary><dl>{[['适用工况',c.scenario_ids.join('、')||'见故障范围与适用矩阵'],['进入条件',c.entry],['控制逻辑',c.logic],['控制输出',c.outputs],['输出信号',c.targets.join('、')],['反馈确认',c.feedback||'待核定'],['超时与失败',c.timeout||'待核定'],['退出条件',c.exit],['恢复与复归',c.recovery],['详细设计增补',c.supplements.join('；')],['依据',c.refs.join('、')]].map(([k,v])=><React.Fragment key={k}><dt>{k}</dt><dd>{v||'无直接输出或待关联'}</dd></React.Fragment>)}</dl></details>)}</>}
          {tab==='safety'&&<>{result.safety.rules.map(r=><article className="cs-detail" key={r.id}><h4>{r.id} · {labels[r.category]||r.category}<span className="cs-badge">{labels[r.status]||r.status}</span></h4><p>识别：{r.detection}</p><p>安全动作：{r.safe_action}</p><p>冗余切换：{r.switching}</p><p>恢复：{r.recovery}</p><small>{r.refs.join('、')}</small></article>)}</>}
          {tab==='logic'&&<>{result.integration.logic_checks.map(r=><article className="cs-detail" key={r.topic}><h4>{labels[r.topic]||r.topic}<span className="cs-badge">{labels[r.status]}</span></h4><p>{r.conclusion}</p><small>{r.refs.join('、')}</small></article>)}{result.integration.arbitrations.map(r=><article className="cs-detail" key={r.id}><h4>{r.id} · {labels[r.relation]}</h4><p>{r.rule}</p><p>{r.case_ids.join('、')}</p>{r.winner_ids.length>0&&<p>优先用例：{r.winner_ids.join('、')}</p>}</article>)}</>}
          {tab==='trace'&&<><p>显示 {filteredTrace.length} 条；验证状态均为计划验证，附条件项保留在统计中。</p><div className="cs-table"><table><thead><tr><th>需求</th><th>用例 / 实现依据</th><th>响应</th><th>验证</th></tr></thead><tbody>{filteredTrace.map(t=><tr key={t.requirement_id}><td><strong>{t.requirement_id}</strong><p>{t.title}</p><details><summary>查看要求与判据</summary>{t.criteria}</details></td><td>{t.case_ids.join('、')||t.design_refs.join('、')||'待落实'}<p>{t.signal_ids.join('、')}</p></td><td>{labels[t.status]}<p>{t.reason}</p></td><td>{t.verification_id}<p>计划验证 / 未执行</p></td></tr>)}</tbody></table></div></>}
          {tab==='effects'&&<>{result.assessments.map(a=><article className="cs-detail" key={a.id}><h4>{a.metric}<span className="cs-badge">{labels[a.conclusion]}</span></h4><p>预期：{a.expected==null?'证据不足，待评估':`${a.expected} ${a.unit}`}{a.target!=null?` · 目标 ${a.target} ${a.unit}`:''}{a.margin!=null?` · 裕量 ${a.margin} ${a.unit}`:''}</p><p>{a.formula}</p><p>{a.assumptions}</p><p>{a.limitation}</p><small>{a.refs.join('、')} · 计划验证</small></article>)}</>}
          {tab==='issues'&&<>{result.audit&&<p>独立复审：{result.audit.verdict} · {result.audit.summary}</p>}{result.checks.map((f,i)=><article className="cs-detail" key={f.id+i}><h4>{f.id}<span className="cs-badge">{labels[f.severity]}</span></h4><p>{f.description}</p><p>下一步：{f.next_action}</p><small>{f.refs.join('、')}</small></article>)}</>}
          {tab==='sources'&&<>{result.input.sources.map(s=><article className="cs-detail" key={s.source_id}><h4>{s.name}</h4><code className="hw-hash">{s.sha256}</code><a href={s.download_url} download>下载冻结原件 ↓</a></article>)}<p>全部原文、工作表和逐点依据保存在结构化设计文件中。</p></>}
        </section>}
      </>}
    </main></div>
  </div>;
}
