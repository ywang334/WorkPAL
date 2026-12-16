import React, {useEffect, useRef, useState} from 'react';
import {workpalApi, type Schema} from './workpal-api';
import './strategy.css';
import {StrategyDocumentPanel} from './strategy-document';

type Task=Schema['StrategyTask']; type Run=Schema['StrategyRun']; type Version=Schema['StrategyVersion'];
const prefix='/strategy';
const labels:Record<string,string>={queued:'等待执行',running:'正在执行',completed:'已完成',failed:'执行失败',interrupted:'执行待恢复',cancelled:'已取消',pending:'等待开始',unknown:'待确认',matched:'匹配（资料校核）',mismatch:'不匹配',covered:'已有覆盖',supplemented:'本次补充',not_applicable:'不适用',proposed:'逻辑方案',conditional:'受限方案',blocked:'待处理',pid:'单回路 PID',cascade:'串级',feedforward_feedback:'前馈—反馈',sequence:'顺序逻辑',switching:'切换逻辑',monitoring:'监视报警',protection_interface:'保护接口',critical:'严重',major:'主要',minor:'一般',info:'提示'};
const topics:Record<string,string>={lifecycle:'生命周期',maintenance:'检修与重新投入',transfer:'路径、主备与控制权交接',manual_auto:'手自动切换',measurement_failure:'测量异常',actuator_failure:'执行机构故障',infrastructure_failure:'控制与供能异常',external_disturbance:'外部扰动',protection_reset:'保护与复归',combined_events:'连续事件与优先级'};
const stages=[['prepare','输入准备'],['parallel','两路并行分析'],['design','策略汇合'],['validate','一致性核验'],['export','生成方案']] as const;

export function StrategyWorkspace({onHardware}:{onHardware?:(versionId:string)=>void}){
  const initial=location.hash.split('/');
  const [selected,setSelected]=useState<string|null>(initial[1]&&initial[1]!=='new'?initial[1]:null);
  const [tasks,setTasks]=useState<Task[]>([]),[cards,setCards]=useState<Schema['CardChoice'][]>([]);
  const [task,setTask]=useState<Task|null>(null),[run,setRun]=useState<Run|null>(null),[versions,setVersions]=useState<Version[]>([]),[versionId,setVersionId]=useState('');
  const [project,setProject]=useState(''),[information,setInformation]=useState(''),[review,setReview]=useState<'basic'|'strict'>('basic');
  const [expectedVersion,setExpectedVersion]=useState<string|null>(null);
  const [draftId,setDraftId]=useState<string|null>(null),[source,setSource]=useState<Schema['StrategySource']|null>(null),[cardId,setCardId]=useState(initial[1]==='new'?initial[2]||'':'');
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[connected,setConnected]=useState(true),[tab,setTab]=useState('requirements'),[loopId,setLoopId]=useState('');
  const submission=useRef<{body:string;key:string}|null>(null);
  const active=!!run&&['queued','running'].includes(run.status);
  const version=versions.find(v=>v.version_id===versionId)||versions[0];
  const result=version?.result;
  const legacyResult=result&&'design' in result?result:null;
  const loop=legacyResult?.design.loops.find(l=>l.id===loopId)||legacyResult?.design.loops[0];
  const documentMode=run?.request?.workflow_version!=='legacy-v8';
  const visibleStages=documentMode?([['prepare','架构与分工'],['parallel','功能域设计'],['audit','核对与修订'],['validate','结构与追溯'],['export','生成方案']] as const):stages;

  async function refresh(){
    const [t,c]=await Promise.all([workpalApi<Schema['StrategyTasks']>(prefix+'/tasks'),workpalApi<Schema['CardChoices']>('/requirements/cards')]);
    setTasks(t.items);setCards(c.items);
    const initialCard=c.items.find(c=>c.version_id===cardId);
    if(initialCard&&!project)setProject(initialCard.module_name);
  }
  useEffect(()=>{void refresh().catch(e=>setError(e.message))},[]);
  useEffect(()=>{
    if(!selected){setTask(null);setRun(null);setVersions([]);return}
    let alive=true,loading=false,current:string|null=null,loaded:string|null=null;
    const load=async()=>{
      if(loading)return;loading=true;
      try{
        if(!current){
          const [t,v]=await Promise.all([workpalApi<Task>(`${prefix}/tasks/${selected}`),workpalApi<Schema['StrategyVersions']>(`${prefix}/tasks/${selected}/versions`)]);
          current=t.current_run_id||null;loaded=v.items[0]?.version_id||null;
          if(alive){setTask(t);setVersions(v.items)}
        }
        const r=current?await workpalApi<Run>(`${prefix}/runs/${current}`):null;
        if(r?.version_id&&r.version_id!==loaded){
          const [t,v]=await Promise.all([workpalApi<Task>(`${prefix}/tasks/${selected}`),workpalApi<Schema['StrategyVersions']>(`${prefix}/tasks/${selected}/versions`)]);
          loaded=r.version_id;if(alive){setTask(t);setVersions(v.items);void refresh().catch(()=>{})}
        }
        if(alive){setRun(r);setConnected(true)}
      }catch(e){if(alive){setConnected(false);setError((e as Error).message)}}finally{loading=false}
    };
    void load();const timer=setInterval(load,1200);return()=>{alive=false;clearInterval(timer)};
  },[selected,run?.run_id]);


  function choose(id:string){setSelected(id);setVersionId('');setTab('requirements');setError('');history.replaceState(null,'','#strategy/'+id)}
  function newForm(){setSelected(null);setExpectedVersion(null);setDraftId(null);setSource(null);setCardId('');setProject('');setInformation('');setError('');submission.current=null;history.replaceState(null,'','#strategy')}
  function revise(){if(!task||!run?.request)return;const request=run.request;setSelected(null);setDraftId(task.task_id);setProject(task.project);setExpectedVersion(task.current_version_id||null);setSource(task.sources.find(s=>s.source_id===request.source_id)||null);setCardId(request.card_version_id||'');setInformation(request.information||'');setReview(request.review_mode||'basic');setError('');submission.current=null;history.replaceState(null,'','#strategy')}
  async function ensureDraft(){
    if(draftId)return draftId;
    if(!project.trim())throw new Error('请先填写项目名称。');
    const value=await workpalApi<Task>(prefix+'/tasks',{schema_version:'1.0',project:project.trim()});setDraftId(value.task_id);return value.task_id;
  }
  async function upload(file:File){
    setBusy(true);setError('');
    try{const id=await ensureDraft();const body=new FormData();body.append('files',file);const s=await workpalApi<Schema['StrategySource']>(`${prefix}/tasks/${id}/sources`,body);setSource(s);setCardId('');await refresh()}
    catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  async function start(event:React.FormEvent){
    event.preventDefault();setBusy(true);setError('');
    try{
      const id=await ensureDraft();
      const body={schema_version:'1.0',source_id:source?.source_id||null,card_version_id:cardId||null,information,review_mode:review,expected_version_id:expectedVersion};
      const serialized=JSON.stringify(body);if(submission.current?.body!==serialized)submission.current={body:serialized,key:crypto.randomUUID?.()||String(Date.now())};
      const value=await workpalApi<Run>(`${prefix}/tasks/${id}/runs`,body,'POST',submission.current.key);
      submission.current=null;choose(id);setRun(value);await refresh();
    }catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  async function command(action:'cancel'|'recover'){
    if(!run)return;setBusy(true);setError('');
    try{setRun(await workpalApi<Run>(`${prefix}/runs/${run.run_id}/${action}`,{schema_version:'1.0'}))}
    catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  const diagramBase=version?`/api/v1/strategy/tasks/${version.task_id}/versions/${version.version_id}/diagrams/`:'';
  const diagram=loop?encodeURIComponent('loop:'+loop.id):'';
  const currentStage=documentMode?(run?.stage==='design'?'audit':run?.stage):(run?.stage==='recheck'?'parallel':run?.stage==='audit'?'validate':run?.stage);

  return <div className="cs-workspace">
    <section className="cs-intro"><div><span className="cs-eyebrow">控制工程 · 第二阶段</span><h2>控制策略设计</h2><p>从测控需求出发，形成可追溯的回路架构与系统运行逻辑。</p></div><button onClick={newForm} disabled={busy}>＋ 新建策略设计</button></section>
    {error&&<div className="error" role="alert">{error}<button onClick={()=>setError('')}>关闭</button></div>}
    <div className="cs-layout"><aside className="cs-panel cs-history"><h3>我的控制策略</h3>{tasks.map(t=><button key={t.task_id} className={selected===t.task_id?'selected':''} onClick={()=>{if(t.current_run_id)choose(t.task_id);else{newForm();setDraftId(t.task_id);setProject(t.project);setSource(t.sources[0]||null)}}}><strong>{t.project}</strong><small>{t.current_version_id?'查看方案':t.current_run_id?'查看执行':'资料已保存'} · {new Date(t.updated_at||t.created_at||Date.now()).toLocaleDateString('zh-CN')}</small></button>)}{!tasks.length&&<p>上传第一阶段的测控需求，开始策略设计。</p>}</aside>
    <main className="cs-main">{!selected?<form className="cs-panel cs-form" onSubmit={start}><fieldset disabled={busy}>
      <label>项目名称<input required maxLength={100} value={project} onChange={e=>{if(draftId){setDraftId(null);setExpectedVersion(null)}setSource(null);setProject(e.target.value)}} placeholder="例如：AP1000主给水系统"/></label>
      <label>测控需求<select aria-label="选择第一阶段测控需求" value={cardId} onChange={e=>{setCardId(e.target.value);setSource(null);const c=cards.find(c=>c.version_id===e.target.value);if(c&&!draftId)setProject(c.module_name)}}><option value="">上传 Word，或选择第一阶段的历史需求</option>{cards.map(c=><option value={c.version_id} key={c.version_id}>{c.module_name} · {new Date(c.created_at).toLocaleString('zh-CN')}</option>)}</select></label>
      <label className="cs-upload"><strong>{source?'已读取测控需求':'＋ 上传测控需求（Word）'}</strong><span>{source?source.name:'直接使用第一阶段导出的 .docx 文件'}</span><input type="file" accept=".docx" aria-label="上传策略设计测控需求" onChange={e=>{if(e.target.files?.[0])void upload(e.target.files[0]);e.target.value=''}}/></label>
      {source&&<div className="cs-input-summary"><span>{source.requirement_count?source.requirement_count+' 条需求':source.source_record_count+' 段原文（含表格）'}</span>{source.scenario_count>0&&<span>{source.scenario_count} 项工况</span>}{source.equipment_count>0&&<span>{source.equipment_count} 项设备与配置</span>}<a href={source.download_url} download>查看原需求 ↓</a></div>}
      <label>本次补充说明（选填）<textarea rows={4} maxLength={20000} value={information} onChange={e=>setInformation(e.target.value)} placeholder="补充设计边界、关注工况或需要复核的设备能力。"/></label>
      <label className="cs-review"><input type="checkbox" checked={review==='strict'} onChange={e=>setReview(e.target.checked?'strict':'basic')}/><span>加严工程内容核对<small>默认核对准确性与跨章一致性，候选条件和真实缺口分别保留。</small></span></label>
      <div className="cs-method"><span>总体架构</span><b>→</b><span>并发策略设计</span><b>→</b><span>核对与定向修订</span></div>
      <button className="of-primary" disabled={busy||(!source&&!cardId)} type="submit">{busy?'正在准备…':'开始控制策略设计 →'}</button>
    </fieldset></form>:<>
      <section className="cs-panel"><div className="cs-title-row"><div><h3>{task?.project||'控制策略设计'}</h3><p>{run?labels[run.status]:'正在读取任务'}{run?.cancel_requested&&run.status!=='cancelled'?' · 正在确认取消':''}</p></div><div className="cs-actions">{run?.request&&!active&&<button disabled={busy} onClick={revise}>补充后重新设计</button>}{(active||run?.recoverable)&&!run?.cancel_requested&&<button disabled={busy} onClick={()=>void command('cancel')}>取消执行</button>}{run?.recoverable&&<button disabled={busy} onClick={()=>void command('recover')}>{run.cancel_requested?'继续确认取消':'继续原执行'}</button>}</div></div>
      {!connected&&<p role="status">连接中断，正在重新读取执行记录。</p>}
      <ol className="cs-stages">{visibleStages.map(([key,name],index)=><li key={key} className={run?.status==='completed'?'done':currentStage===key?'current':visibleStages.findIndex(s=>s[0]===currentStage)>index?'done':''}><span>{index+1}</span>{name}</li>)}</ol>
      {run&&<>{documentMode?<div className="cs-doc-progress">{([['strategy-analysis','总体架构'],['strategy-design','功能域设计'],['strategy-audit','独立内容核对']] as const).map(([role,title])=>{const all=run.steps.filter(s=>s.role===role);const active=all.filter(s=>s.status==='running');return <article key={role}><span className="cs-agent-label">{title}</span><strong>{active.length?'正在执行':all.length&&all.every(s=>s.status==='completed')?'已完成':'等待开始'}</strong><p>{all.filter(s=>s.status==='completed').length} / {all.length} 个任务已完成</p>{active.map(s=><p key={s.key}>{s.title}<br/>{s.activity}{s.characters>0?' · 已接收 '+s.characters+' 字':''}</p>)}<details><summary>查看本组任务</summary>{all.map(s=><p key={s.key}>{s.title} · {labels[s.status]}<small>{s.summary||s.activity}</small></p>)}</details></article>})}</div>:<div className="cs-agents">{(['strategy-analysis','strategy-capability','strategy-design'] as const).map(role=>{const steps=run.steps.filter(s=>s.role===role);return <article key={role}><span className="cs-agent-label">{role==='strategy-analysis'?'需求与工况':role==='strategy-capability'?'测控能力':'控制策略'}</span>{steps.length?steps.map(step=><div key={step.key}>{steps.length>1&&<small>{step.title}</small>}<strong>{labels[step.status]}</strong><p>{step.activity||step.title}</p>{step.summary&&<p className="cs-summary">{step.summary}</p>}{step.characters>0&&step.status==='running'&&<small>已接收 {step.characters} 字</small>}</div>):<><strong>等待开始</strong><p>{role==='strategy-design'?'等待两路分析汇合':'读取同一版测控需求'}</p></>}</article>})}</div>}
      {run.events.length>0&&<div className="cs-latest" role="status"><strong>{run.events[run.events.length-1].title}</strong><p>{run.events[run.events.length-1].detail}</p></div>}
      <details className="cs-record"><summary>查看执行记录</summary>{run.events.map((event,index)=><div key={index}><time>{new Date(event.at||Date.now()).toLocaleTimeString('zh-CN')}</time><span><strong>{event.title}</strong><p>{event.detail}</p></span></div>)}{run.steps.filter(s=>s.role==='strategy-audit').map(s=><p key={s.key}>独立复审：{labels[s.status]} · {s.summary||s.activity}</p>)}</details></>}
      {run?.error&&<p className="error" role="alert">{run.error}</p>}</section>
      {result&&version&&("document" in result?<StrategyDocumentPanel version={version} versions={versions} onVersion={setVersionId} onHardware={onHardware}/>:<section className="cs-panel cs-result"><div className="cs-title-row"><div><span className="cs-eyebrow">控制策略方案</span><h3>{result.delivery_state==='draft'?'方案草稿 · 有待处理事项':'逻辑方案已整理 · 待工程复核'}</h3><p>{result.design.summary}</p></div><a className="of-primary" href={version.artifact.download_url} download>下载控制策略方案（Word） ↓</a></div>
        {versions.length>1&&<label>生成时间<select value={version.version_id} onChange={e=>setVersionId(e.target.value)}>{versions.map(v=><option key={v.version_id} value={v.version_id}>{v.created_at?new Date(v.created_at).toLocaleString('zh-CN'):'生成记录 '+v.number}</option>)}</select></label>}
        <p className="cs-boundary">本次完成逻辑架构设计；动态性能验证要求列在各回路中。</p>
        {onHardware&&<button className="of-primary" onClick={()=>onHardware(version.version_id)}>继续物理接口与硬件设计 →</button>}
        <nav className="cs-tabs" aria-label="控制策略结果">{[['requirements','需求与工况'],['capability','能力校核'],['states','状态机'],['loops','控制回路'],['issues',`未决事项 ${result.checks.length}`]].map(([key,label])=><button key={key} className={tab===key?'selected':''} onClick={()=>setTab(key)}>{label}</button>)}</nav>
        {tab==='requirements'&&<><h4>工况覆盖核查</h4><div className="cs-coverage">{result.analysis.coverage.map(c=><article key={c.topic}><strong>{topics[c.topic]||c.topic}<span className={'cs-badge '+c.status}>{labels[c.status]}</span></strong><p>{c.reason}</p><small>{c.refs.join('、')}</small></article>)}</div>{result.analysis.additions.map(a=><article className="cs-detail" key={a.id}><h4>{a.id} · {a.title}</h4><p>{a.statement}</p><p>进入：{a.entry}；动作：{a.action}；退出：{a.exit}；恢复：{a.recovery}</p><small>{a.confirmed?'补充建议 · 待专业复核':'条件与依据待确认'} · {a.refs.join('、')}</small></article>)}<h4>原需求需求与策略响应</h4><div className="cs-table"><table><thead><tr><th>需求</th><th>原需求内容</th><th>策略响应</th></tr></thead><tbody>{result.input.requirements.map(f=><tr key={f.id}><td><strong>{f.id}</strong><p>{f.title}</p></td><td>{f.text||Object.entries(f.fields).map(([k,v])=>`${k}：${v}`).join('；')}</td><td>{result.design.loops.filter(l=>l.requirement_ids.includes(f.id)).map(l=>l.id).join('、')||(f.kind==='R1'?'待明确':'见工况与校核')}</td></tr>)}</tbody></table></div><details><summary>原需求追溯与遗留</summary><p>{result.input.name}</p><code>{result.input.sha256}</code>{result.input.notes.map((n,i)=><p key={i}>{n}</p>)}</details></>}
        {tab==='capability'&&<><p>{result.capability.summary}</p>{result.capability.checks.map(c=><article className="cs-detail" key={c.id}><h4>{c.id}<span className={'cs-badge '+c.status}>{labels[c.status]}</span></h4><p>{c.basis}</p><p>限制：{c.limitation||'本项未提出额外限制'}</p><p>验证要求：{c.verification}</p><small>需求 {c.requirement_ids.join('、')} · 设备 {c.equipment_ids.join('、')} · 工况 {c.scenario_ids.join('、')}</small></article>)}</>}
        {tab==='states'&&<><div className="cs-diagram"><img src={diagramBase+'states'} alt="系统状态机图"/></div><div className="cs-table"><table><thead><tr><th>状态</th><th>工况</th><th>进入 / 退出动作</th></tr></thead><tbody>{result.design.states.map(s=><tr key={s.id}><td>{s.name}{s.initial?' · 初始':''}<small>{s.id}</small></td><td>{s.scenario_ids.join('、')}</td><td>{s.entry}<p>{s.exit}</p></td></tr>)}</tbody></table></div>{result.design.transitions.map(t=><details className="cs-detail" key={t.id}><summary>{t.id} · {t.source} → {t.target}</summary><p>触发：{t.trigger}</p><p>许可：{t.guard}</p><p>动作：{t.action}</p><p>超时：{t.timeout}</p><p>恢复：{t.recovery}</p><small>优先级 {t.priority} · {t.refs.join('、')}</small>{result.input.scenarios.filter(s=>t.refs.includes(s.id)).map(s=><div className="cs-original-condition" key={s.id}><strong>原需求条件 · {s.id}</strong>{Object.entries(s.fields).filter(([key])=>['进入条件','控制目标','退出条件','恢复路径'].includes(key)).map(([key,value])=><p key={key}>{key}：{value}</p>)}</div>)}</details>)}</>}
        {tab==='loops'&&<><div className="cs-loop-tabs">{result.design.loops.map(l=><button className={loop?.id===l.id?'selected':''} key={l.id} onClick={()=>setLoopId(l.id)}>{l.name}</button>)}</div>{loop&&<article className="cs-detail"><h4>{loop.id} · {loop.name}<span className={'cs-badge '+loop.status}>{labels[loop.status]}</span></h4>{diagram&&<div className="cs-diagram"><img src={diagramBase+diagram} alt={loop.name+'控制回路逻辑框图'}/></div>}<p><strong>{labels[loop.architecture]}</strong> · {loop.rationale}</p><p>逻辑：{loop.logic}</p><details><summary>查看本回路的原需求控制逻辑与参数</summary>{result.input.requirements.filter(f=>loop.requirement_ids.includes(f.id)).map(f=><article className="cs-original-condition" key={f.id}><strong>{f.id} · {f.title}</strong><p>{f.text||Object.entries(f.fields).map(([key,value])=>key+"："+value).join("；")}</p></article>)}</details><p>约束：{loop.constraints}</p><p>降级与恢复：{loop.fallback}</p><p>验证要求：{loop.verification}</p><small>需求 {loop.requirement_ids.join('、')} · 测点 {loop.measurement_ids.join('、')} · 执行机构 {loop.actuator_ids.join('、')} · 校核 {loop.capability_ids.join('、')}</small></article>}</>}
        {tab==='issues'&&<>{result.audit&&<p>独立复审：{result.audit.verdict==='pass'?'通过':'未通过'} · {result.audit.summary}</p>}{result.checks.map(i=><article className="cs-detail" key={i.id}><h4>{i.id}<span className="cs-badge">{labels[i.severity]}</span></h4><p>{i.description}</p><p>下一步：{i.next_action}</p><small>{i.refs.join('、')}</small></article>)}{!result.checks.length&&<p>本次未登记阻断事项，后续按方案开展工程复核与动态验证。</p>}{result.changes.map(c=><article className="cs-detail cs-change" key={c.id}><h4>{c.id} · 执行机构选型变更申请</h4><small>{c.proposer} → {c.recipient} · 待提交草稿</small><p>{c.reason}</p><p>{c.requested_change}</p><p>验证要求：{c.verification}</p></article>)}</>}
      </section>)}
    </>}</main></div>
  </div>;
}
