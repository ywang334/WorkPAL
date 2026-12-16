import {RequirementsDocument} from './requirements-document';
import React, {useEffect, useRef, useState} from 'react';
import {workpalApi, type Schema} from './workpal-api';
import './requirements.css';
import {RequirementsRun} from './requirements-run';
import {RequirementsFeedback} from './requirements-feedback';

type Task=Schema['CardTask']; type Run=Schema['CardRun']; type Version=Schema['CardVersion'];
type Baseline=Schema['CardBaseline']; type Source=Schema['CardSourceInfo']; type Issue=Schema['CardIssue'];
const prefix='/requirements';
const categories=[['control_functions','控制功能'],['operating_modes','控制模式'],['performance_metrics','控制指标'],['protection_requirements','保护定值'],['measurement_requirements','测控配置']] as const;
const verdicts:Record<string,string>={pass:'审核通过',pass_with_open_items:'审核通过（有建议）',fail:'审核未通过'};
const evidenceStates:Record<string,string>={direct:'直接来源',derived:'推导',estimate:'估算',reference_only:'参考资料',source_gap:'资料缺口',conflict:'资料冲突'};
const roleNames:Record<string,string>={'requirements-control':'主控汇总','requirements-source':'资料解析','requirements-function':'控制功能','requirements-mode':'控制模式','requirements-performance':'控制指标','requirements-protection':'保护定值','requirements-measurement':'测控配置','requirements-auditor':'独立审核'};
const severityLabels:Record<string,string>={critical:'严重',major:'主要',minor:'一般',info:'提示'};
const issueStates:Record<string,string>={open:'待处理',unresolved:'未闭环',resolved:'已关闭',not_applicable:'不适用'};
const active=(run:Run|null)=>!!run&&['queued','running'].includes(run.status);

function AuditPieces({pieces}:{pieces:Schema['CardAuditStage'][]}){
  if(!pieces.length)return null;
  return <details className="rq-audit-pieces"><summary>查看 {pieces.length} 个审核分片的完整记录</summary>{pieces.map((piece,index)=><article className="rq-audit-piece" key={index}><strong>分片 {index+1} · {verdicts[piece.verdict]}</strong><p>{piece.summary}</p>{piece.checks.map((check,i)=><p key={i}><b>{check.name}</b>：{check.text}</p>)}</article>)}</details>;
}

export function RequirementsWorkspace({onStrategy}:{onStrategy?:(versionId:string)=>void}={}){
  const [tasks,setTasks]=useState<Task[]>([]),[cards,setCards]=useState<Schema['CardChoice'][]>([]),[ready,setReady]=useState<boolean|null>(null);
  const [selected,setSelected]=useState<string|null>(()=>location.hash.split('/')[1]||null),[task,setTask]=useState<Task|null>(null);
  const [run,setRun]=useState<Run|null>(null),[versions,setVersions]=useState<Version[]>([]),[versionId,setVersionId]=useState('');
  const [project,setProject]=useState('');
  const [attachmentsOpen,setAttachmentsOpen]=useState(false);
  const [information,setInformation]=useState(''),[baseline,setBaseline]=useState<Baseline|null>(null),[baselineName,setBaselineName]=useState('');
  const [draftId,setDraftId]=useState<string|null>(null),[sources,setSources]=useState<Source[]>([]);
  const [tab,setTab]=useState('card'),[filter,setFilter]=useState('open'),[roleFilter,setRoleFilter]=useState('all'),[query,setQuery]=useState(''),[issueQuery,setIssueQuery]=useState(''),[evidenceQuery,setEvidenceQuery]=useState('');
  const [issue,setIssue]=useState<Issue|null>(null),[error,setError]=useState(''),[notice,setNotice]=useState(''),[busy,setBusy]=useState(false),[connected,setConnected]=useState(true);
  const [recovering,setRecovering]=useState(false);
  const recoveryAttempt=useRef<{runId:string;updatedAt:string}|null>(null);
  const [focusIds,setFocusIds]=useState<string[]>([]);
  const [cancelOpen,setCancelOpen]=useState(false);
  const [feedbackOpen,setFeedbackOpen]=useState(false),[feedbackFocus,setFeedbackFocus]=useState<string|null>(null);
  const submission=useRef<{body:string;key:string}|null>(null); const selectedRef=useRef(selected);selectedRef.current=selected;
  const detailVersion=versions.find(v=>v.version_id===versionId)||versions[0];
  const result=detailVersion?.result;
  const openIssues=result?.issues.filter(i=>['open','unresolved'].includes(i.status))||[];
  const reusable=baseline?.kind==='generated_card'&&!information.trim()&&!focusIds.length&&!sources.some(source=>source.role==='design_source'&&!source.detached);

  async function refresh(){
    const [t,c,m]=await Promise.all([workpalApi<Schema['CardTasks']>(prefix+'/tasks'),workpalApi<Schema['CardChoices']>(prefix+'/cards'),workpalApi<Schema['AvailableModels']>('/models')]);
    setTasks(t.items);setCards(c.items);setReady(m.items.some(x=>x.ready));
  }
  useEffect(()=>{void refresh().catch(e=>setError(e.message));const timer=setInterval(()=>void refresh().catch(()=>{}),5000);return()=>clearInterval(timer)},[]);
  useEffect(()=>{
    if(!selected){setTask(null);setRun(null);setVersions([]);return}
    let alive=true, loading=false, currentRunId:string|null=null, loadedVersion:string|null=null;
    const load=async()=>{
      if(loading)return;
      loading=true;
      try{
        if(!currentRunId){
          const [t,v]=await Promise.all([workpalApi<Task>(prefix+'/tasks/'+selected),workpalApi<Schema['CardVersions']>(prefix+'/tasks/'+selected+'/versions')]);
          currentRunId=t.current_run_id||null;
          if(alive){setTask(t);setVersions(v.items);loadedVersion=v.items[0]?.version_id||null}
        }
        const r=currentRunId?await workpalApi<Run>(prefix+'/runs/'+currentRunId):null;
        if(r?.version_id&&r.version_id!==loadedVersion){
          const [t,v]=await Promise.all([workpalApi<Task>(prefix+'/tasks/'+selected),workpalApi<Schema['CardVersions']>(prefix+'/tasks/'+selected+'/versions')]);
          if(alive){setTask(t);setVersions(v.items);loadedVersion=r.version_id}
        }
        if(alive){setRun(r);setConnected(true)}
      }catch(e){if(alive){setConnected(false);setError((e as Error).message)}}finally{loading=false}
    };
    void load();const timer=setInterval(load,1000);return()=>{alive=false;clearInterval(timer)};
  },[selected,run?.run_id]);
  useEffect(()=>{setFeedbackOpen(false);setFeedbackFocus(null)},[detailVersion?.version_id]);
  useEffect(()=>{
    const attempt=recoveryAttempt.current;
    if(!run||!attempt||run.run_id!==attempt.runId||run.updated_at===attempt.updatedAt)return;
    if(run.status==='completed'){setNotice('原执行已恢复完成，可以下载本次测控需求。');recoveryAttempt.current=null}
    else if(run.status==='failed'){setNotice('恢复后再次停止：'+(run.error||'请查看执行错误。'));recoveryAttempt.current=null}
    else if(run.status==='result_unknown'){setNotice('原请求仍待确认，已保存成果保留，可稍后再次查询。');recoveryAttempt.current=null}
  },[run?.run_id,run?.status,run?.updated_at]);
  useEffect(()=>{
    if(!issue&&!cancelOpen)return;
    const dialog=document.querySelector<HTMLElement>('.rq-overlay [role$="dialog"]');
    const listener=(event:KeyboardEvent)=>{
      if(event.key==='Escape'){setIssue(null);setCancelOpen(false)}
      if(event.key==='Tab'&&dialog){const list=Array.from(dialog.querySelectorAll<HTMLElement>('button:not(:disabled),a[href],select,input,textarea'));const first=list[0],last=list[list.length-1];if(event.shiftKey&&document.activeElement===first){event.preventDefault();last?.focus()}else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus()}}
    };window.addEventListener('keydown',listener);return()=>window.removeEventListener('keydown',listener);
  },[issue,cancelOpen]);

  function choose(id:string){setSelected(id);setVersionId('');setIssue(null);setError('');setTab('card');history.replaceState(null,'','#requirements/'+id)}
  function newForm(base?:Version,focus?:Issue){
    setSelected(null);setDraftId(null);setSources([]);setFocusIds(focus?[focus.id]:[]);setInformation(focus?'请结合补充材料复核 '+focus.id+'：'+focus.description+'。所需资料：'+focus.required_material+'。':'');setError('');setNotice('');setIssue(null);submission.current=null;
    setProject(base?.result.module.module_name||'');setAttachmentsOpen(false);
    setBaseline(base?{kind:'generated_card',task_id:base.task_id,version_id:base.version_id,source_id:null}:null);
    setBaselineName(base?base.artifact.name:'');history.replaceState(null,'','#requirements');
  }
  function restoreDraft(t:Task){newForm();setDraftId(t.task_id);setProject(t.module_name);setSources(t.sources||[]);setNotice('已恢复资料草稿。')}
  async function ensureDraft(){
    if(draftId)return draftId;
    if(!project.trim())throw new Error('请先填写项目名称。');
    const t=await workpalApi<Task>(prefix+'/tasks',{schema_version:'1.0',module_name:project.trim(),project:project.trim()});
    setDraftId(t.task_id);return t.task_id;
  }
  async function upload(files:File[],kind:'design_source'|'baseline_card'){
    setBusy(true);setError('');setNotice('');
    try{
      const id=await ensureDraft();const data=new FormData();files.forEach(file=>data.append('files',file));data.append('role',kind);
      data.append('metadata',JSON.stringify({schema_version:'1.0',approval:'unknown'}));
      const value=await workpalApi<Schema['CardUpload']>(`${prefix}/tasks/${id}/sources`,data);
      if(kind==='baseline_card'&&value.items[0]){setBaseline({kind:'uploaded_card',source_id:value.items[0].source_id,task_id:null,version_id:null});setBaselineName(value.items[0].name);setFocusIds([])}
      setSources(old=>[...old.filter(s=>!value.items.some(n=>n.source_id===s.source_id)),...value.items]);
      if(value.errors.length)setError(value.errors.map(e=>e.name+'：'+e.text).join('；'));
      if(value.items.length)setNotice(`已接收 ${value.items.length} 个文件。`);
    }catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  async function start(event:React.FormEvent){
    event.preventDefault();setBusy(true);setError('');setNotice('');
    try{
      const id=await ensureDraft();
      const body={schema_version:'1.0',workflow_version:'document-v3',review_mode:'strict',operation:'generate',baseline,current_information:information,issue_ids:baseline?focusIds:[],source_ids:sources.filter(s=>s.role==='design_source'&&!s.detached).map(s=>s.source_id)};
      const serialized=JSON.stringify({body,project});
      if(submission.current?.body!==serialized){
        await workpalApi<Task>(`${prefix}/tasks/${id}`,{schema_version:'1.0',module_name:project.trim(),project:project.trim()},'PATCH');
        submission.current={body:serialized,key:crypto.randomUUID?.()||String(Date.now())};
      }
      const value=await workpalApi<Run>(`${prefix}/tasks/${id}/runs`,body,'POST',submission.current.key);
      submission.current=null;choose(id);setRun(value);await refresh();
    }catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  async function command(action:'recover'|'cancel'|'audit'|'export'){
    if(!selected)return;setBusy(true);setError('');
    if(action==='recover'){setRecovering(true);setNotice('正在提交恢复请求…');if(run)recoveryAttempt.current={runId:run.run_id,updatedAt:run.updated_at}}
    try{
      if(action==='recover'||action==='cancel'){
        if(!run)return;const value=await workpalApi<Run>(`${prefix}/runs/${run.run_id}/${action}`,{schema_version:'1.0'});if(selectedRef.current===value.task_id){setRun(value);if(action==='recover')setNotice('恢复请求已提交，继续处理原执行，已完成的分析会保留。')}
      }else if(detailVersion){
        if(action==='audit')setRun(await workpalApi<Run>(`${prefix}/tasks/${selected}/runs`,{schema_version:'1.0',workflow_version:result?.document?'document-v3':'parallel-v2',review_mode:result?.document?'strict':'basic',operation:'audit',version_id:detailVersion.version_id}));
        else{const v=await workpalApi<Version>(`${prefix}/tasks/${selected}/versions/${detailVersion.version_id}/exports`,{schema_version:'1.0'});setVersions(old=>old.map(x=>x.version_id===v.version_id?v:x));setNotice('已根据本版主数据重新生成 Word，需求含义与审核记录未改变。')}
      }
    }catch(e){setError((e as Error).message);if(action==='recover'){setNotice('');recoveryAttempt.current=null}}finally{setBusy(false);setRecovering(false);setCancelOpen(false)}
  }
  async function removeSource(source:Source){setBusy(true);try{await workpalApi(`${prefix}/tasks/${draftId}/sources/${source.source_id}`,{schema_version:'1.0',revision:source.revision,approval:source.approval,detached:true},'PATCH');setSources(old=>old.filter(s=>s.source_id!==source.source_id));if(baseline?.source_id===source.source_id){setBaseline(null);setBaselineName('');setFocusIds([])}}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  const hasInput=!!information.trim()||sources.some(s=>s.role==='design_source'&&['readable','partial'].includes(s.status))||!!baseline;
  const visibleIssues=(result?.issues||[]).filter(i=>(filter==='all'||filter==='open'&&['open','unresolved'].includes(i.status)||i.status===filter)&&(roleFilter==='all'||i.owner_role===roleFilter)&&(!issueQuery||(i.description+i.id+i.required_material).includes(issueQuery)));

  return <div className="rq-workspace">
    <section className="rq-intro"><div><h2>测控需求</h2><p>上传相关资料，描述需要分析的测控需求。</p></div><button onClick={()=>newForm()} disabled={busy}>＋ 新建测控需求</button></section>
    {error&&<p className="error" role="alert">{error}<button onClick={()=>setError('')}>关闭</button></p>}
    {notice&&<p className="rq-notice" role="status">{notice}</p>}
    {ready===false&&<p className="of-callout">{active(run)?'新任务就绪检查暂未通过；本次已受理任务的进展以执行记录为准。':'模型暂未就绪，仍可准备资料、查看历史及下载已有需求。'}</p>}
    <div className="rq-layout">
      <aside className="rq-history rq-panel"><h3>我的测控需求</h3><input type="search" aria-label="搜索测控需求任务" placeholder="搜索项目" value={query} onChange={e=>setQuery(e.target.value)}/>{tasks.filter(t=>!query||t.module_name.includes(query)).map(t=><button className={selected===t.task_id?'selected':''} key={t.task_id} onClick={()=>t.current_run_id?choose(t.task_id):restoreDraft(t)}><strong>{t.module_name}</strong><small>{t.current_version_id?'已有需求':t.current_run_id?'查看执行':'资料草稿'} · {new Date(t.updated_at||t.created_at||Date.now()).toLocaleDateString('zh-CN')}</small></button>)}{!tasks.length&&<p>暂无任务。从右侧填写本次需求。</p>}</aside>
      <div className="rq-main">
      {!selected?<form className="rq-panel rq-form" onSubmit={start}><fieldset disabled={busy}>
        <label className="rq-project-name">项目名称<input required maxLength={100} value={project} onChange={e=>setProject(e.target.value)} placeholder="例如：AP1000主给水系统"/></label>
        <div className="rq-composer" onDragOver={e=>e.preventDefault()} onDrop={e=>{e.preventDefault();if(!busy&&e.dataTransfer.files.length)void upload(Array.from(e.dataTransfer.files),'design_source')}}>
          <label className="rq-composer-label" htmlFor="rq-request">需求与资料</label>
          <textarea id="rq-request" aria-label="本次需求" rows={7} maxLength={20000} value={information} onChange={e=>setInformation(e.target.value)} placeholder="描述需要生成或完善的内容，添加相关资料；也可以附上已有测控需求。"/>
          {(baseline||sources.some(s=>!s.detached))&&<div className="rq-attachments" aria-label="本次附件">
            {baseline?.kind==='generated_card'&&<div className="rq-attachment"><span className="rq-attachment-icon" aria-hidden="true">▤</span><span><strong>{baselineName}</strong><small>已有测控需求</small></span><button type="button" aria-label="移除已有需求" onClick={()=>{setBaseline(null);setBaselineName('');setFocusIds([])}}>×</button></div>}
            {sources.filter(s=>!s.detached).map(s=><div className={'rq-attachment '+(!['readable','partial'].includes(s.status)?'rq-attachment-error':'')} key={s.source_id}><span className="rq-attachment-icon" aria-hidden="true">▤</span><span><strong>{s.name}</strong><small>{s.role==='baseline_card'?'已有测控需求':'参考资料'}{s.status==='partial'?' · 部分可读':!['readable','partial'].includes(s.status)?' · 无法读取':''}</small>{s.warnings.map((warning,index)=><small className="rq-warning" key={index}>{warning}</small>)}</span><button type="button" aria-label={'移除附件 '+s.name} onClick={()=>void removeSource(s)}>×</button></div>)}
          </div>}
          {baseline&&focusIds.length>0&&<p className="rq-focus">聚焦 {focusIds.join('、')} <button type="button" onClick={()=>setFocusIds([])}>取消聚焦</button></p>}
          <div className="rq-composer-toolbar"><div className="rq-add-attachment"><button type="button" className="rq-attach-trigger" aria-expanded={attachmentsOpen} onClick={()=>setAttachmentsOpen(value=>!value)}>＋ 添加附件</button>
            {attachmentsOpen&&<div className="rq-attachment-menu">
              <label>上传资料<input type="file" multiple aria-label="上传测控资料" accept=".pdf,.docx,.xlsx,.pptx,.csv,.txt,.md,.json" onChange={e=>{const files=Array.from(e.target.files||[]);if(files.length)void upload(files,'design_source');setAttachmentsOpen(false);e.target.value=''}}/></label>
              <label>上传已有需求<input type="file" aria-label="上传已有测控需求" accept=".docx" onChange={e=>{const files=Array.from(e.target.files||[]);if(files.length)void upload(files,'baseline_card');setAttachmentsOpen(false);e.target.value=''}}/></label>
              {cards.length>0&&<label className="rq-history-card-label">选择历史需求<select aria-label="选择历史测控需求" value={baseline?.kind==='generated_card'?baseline.version_id||'':''} onChange={e=>{const card=cards.find(c=>c.version_id===e.target.value);setBaseline(card?{kind:'generated_card',task_id:card.task_id,version_id:card.version_id,source_id:null}:null);setBaselineName(card?.artifact_name||'');setFocusIds([]);setAttachmentsOpen(false)}}><option value="">选择一份已有需求</option>{cards.map(c=><option key={c.version_id} value={c.version_id}>{c.module_name} · {new Date(c.created_at).toLocaleString('zh-CN')}</option>)}</select></label>}
            </div>}
          </div><button className="of-primary" disabled={busy||(ready!==true&&!reusable)||!project.trim()||!hasInput}>{busy?'正在提交…':baseline?'完善测控需求':'生成测控需求'} <span aria-hidden="true">↑</span></button></div>
        </div>
      </fieldset></form>:<div className="rq-detail">
        <section className="rq-panel"><div className="rq-row"><div><h3>{task?.module_name||'正在读取任务…'}</h3><p>{detailVersion?`测控需求 · ${detailVersion.result.generation_mode==='fresh'?'从头生成':'基于所选需求完善'}`:'尚未生成需求'}</p></div>{versions.length>1&&<label>生成时间<select aria-label="选择需求生成时间" value={detailVersion?.version_id||''} onChange={e=>setVersionId(e.target.value)}>{versions.map(v=><option key={v.version_id} value={v.version_id}>{new Date(v.created_at).toLocaleString('zh-CN')}</option>)}</select></label>}</div>
          {!connected&&<p className="of-callout">连接中断，状态待查询。连接恢复后继续查询原执行及已保存成果。</p>}
          {run&&<><div className="rq-buttons rq-execution-actions">{['queued','running','result_unknown','interrupted'].includes(run.status)&&<button disabled={busy} onClick={()=>run.cancel_requested?void command('cancel'):setCancelOpen(true)}>{run.cancel_requested?'查询取消状态':'取消分析'}</button>}</div><RequirementsRun run={run} connected={connected} disabled={busy} recovering={recovering} onRecover={()=>void command('recover')}/></>}
          {result&&<div className={'rq-result-status '+(result.audit.verdict==='fail'?'needs-material':'')}><div><strong>{result.review_mode==='basic'?({pass:'基础审核通过',pass_with_open_items:'基础审核通过（有建议）',fail:'基础审核未通过'}[result.audit.verdict]):verdicts[result.audit.verdict]}</strong><p>{result.version.delivery_state==='draft'?'待补充草稿 / 半成品':'测控需求已生成'} · {result.audit.verdict==='fail'?'遗留':'建议'} {openIssues.length} 项。{result.audit.summary}</p></div><div className="rq-buttons"><a className="of-primary" href={detailVersion.artifact.download_url} download>下载测控需求（Word） ↓</a>{openIssues.length>0&&<button className="of-primary" onClick={()=>{setTab('issues');setFeedbackOpen(true);setFeedbackFocus(null)}}>处理审核问题</button>}<button disabled={busy} onClick={()=>newForm(detailVersion)}>基于此需求完善</button>{onStrategy&&<button onClick={()=>onStrategy(detailVersion.version_id)}>继续控制策略设计 →</button>}</div></div>}
          {!!task?.sources?.length&&<details><summary>查看本次资料与原件（{task.sources.length}）</summary>{task.sources.map(s=><p key={s.source_id}>{s.name} · 修订 {s.revision||'未确认'} · {s.approval==='approved_design'?'项目批准资料':s.approval==='reference_only'?'公开参考':'批准状态未确认'} · {s.status==='readable'?'可读取':s.status==='partial'?'部分可读取':'不可读取'} <a href={s.download_url} download>下载原件</a></p>)}</details>}
          {run?.scope_note&&<p className="rq-notice">{run.scope_note}</p>}{run?.audit&&<p className="rq-notice">本次独立审核：{verdicts[run.audit.verdict]} · {run.audit.summary}；原需求初次审核记录保持不变。</p>}{run?.audit&&<AuditPieces pieces={run.audit_pieces||[]}/>}
        </section>
        {result&&<section className="rq-panel"><div className="rq-tabs" role="tablist" aria-label="测控需求结果视图">{[['card','需求内容'],['evidence','证据表'],['issues',`遗留问题 (${openIssues.length})`],['history','审核记录']].map(([id,label])=><button key={id} role="tab" aria-selected={tab===id} onClick={()=>setTab(id)}>{label}</button>)}</div>
          <div role="tabpanel">
          {tab==='card'&&result.document&&<RequirementsDocument result={result}/>}
          {tab==='card'&&!result.document&&categories.map(([field,label])=><section className="rq-category" key={field}><h3>{label}</h3>{result[field].map(r=><article className="rq-requirement" key={r.id}><h4>{r.id} · {r.title}<small>{evidenceStates[r.evidence_status]}</small></h4><p>{r.statement}</p><dl><dt>对象 / 变量</dt><dd>{r.controlled_object} / {r.variable}</dd>{r.details.map((d,i)=><React.Fragment key={i}><dt>{d.name.replace(/^旧卡实际内容：/,'历史需求内容：')}</dt><dd>{d.text}</dd></React.Fragment>)}{r.values.map((v,i)=><React.Fragment key={'n'+i}><dt>{v.name}</dt><dd>{v.value===null?'当前资料未提供'+(v.unit?'（单位：'+v.unit+'）':'（单位待确认）'):v.value+' '+v.unit} · {evidenceStates[v.evidence_status]}{v.evidence_status==='estimate'&&<span>；方法：{v.method}；假设：{v.assumptions}；不确定性：{v.uncertainty}；验证：{v.verification}</span>}</dd></React.Fragment>)}</dl><p className="rq-refs">证据：{r.evidence_ids.join('、')||'待补充'} · 问题：{r.issue_ids.join('、')||'无关联问题'}</p></article>)}
          {field==='operating_modes'&&result.scenarios.length>0&&<details className="rq-inventory"><summary>工况与恢复路径（{result.scenarios.length}）</summary>{result.scenarios.map(s=><article key={s.id} className="rq-requirement"><h4>{s.id} · {s.name}</h4><dl>{[['生命周期',s.lifecycle],['进入条件',s.entry_conditions],['控制目标',s.objectives],['动作设备',s.actuator_ids.join('、')],['退出条件',s.exit_conditions],['响应策略',s.response],['恢复路径',s.recovery]].map(([key,value])=><React.Fragment key={key}><dt>{key}</dt><dd>{value||'当前资料未提供'}</dd></React.Fragment>)}</dl><p className="rq-refs">证据：{s.evidence_ids.join('、')||'待补充'}</p></article>)}</details>}
          {field==='measurement_requirements'&&<details className="rq-inventory"><summary>测点、执行机构及接口配置</summary>{[...result.measurement_points,...result.actuators,...result.equipment,...result.interfaces].map(e=><article key={e.id} className="rq-requirement"><h4>{e.id} · {e.name}</h4><p>项目位号：{e.tag||'待确认'} · 用途：{e.purpose}</p>{e.values.map((v,i)=><p key={i}>{v.name}：{v.value===null?'当前资料未提供':v.value+' '+v.unit} · {evidenceStates[v.evidence_status]} · {v.approved?'批准设计值':'未标为批准设计值'}{v.evidence_status==='estimate'&&<span>；方法：{v.method}；假设：{v.assumptions}；不确定性：{v.uncertainty}；验证：{v.verification}</span>}</p>)}<p className="rq-refs">证据：{e.evidence_ids.join('、')||'待补充'}</p></article>)}</details>}
          </section>)}
          {tab==='evidence'&&<div className="rq-evidence"><label>检索证据<input type="search" aria-label="检索证据" placeholder="文件、定位或原文" value={evidenceQuery} onChange={e=>setEvidenceQuery(e.target.value)}/></label>{result.evidence_records.filter(e=>!evidenceQuery||(e.source_file+e.locator+e.excerpt+e.evidence_id).includes(evidenceQuery)).map(e=><article key={e.evidence_id}><div className="rq-row"><h4>{e.source_file}</h4><small>{evidenceStates[e.evidence_status]}</small></div><p>{e.evidence_id} · {e.locator} · 修订：{e.revision||'未确认'}</p><blockquote>{e.excerpt}</blockquote></article>)}{!result.evidence_records.length&&<p>当前没有可登记证据，请查看资料缺口。</p>}</div>}
          {tab==='issues'&&<>{feedbackOpen?<><button className="rq-feedback-back" onClick={()=>setFeedbackOpen(false)}>← 返回问题清单</button><RequirementsFeedback version={detailVersion} sources={task?.sources||[]} blocked={busy||active(run)||ready!==true} focus={feedbackFocus} onRun={value=>{setRun(value);setFeedbackOpen(false);setFeedbackFocus(null);setTab('card');setNotice('补充内容已提交，正在重新整理并审核。');void refresh()}}/></>:openIssues.length>0&&<button className="of-primary rq-feedback-entry" onClick={()=>{setFeedbackOpen(true);setFeedbackFocus(null)}}>选择建议并完善需求</button>}{!feedbackOpen&&<><div className="rq-filters"><label>检索问题<input type="search" aria-label="检索遗留问题" value={issueQuery} onChange={e=>setIssueQuery(e.target.value)}/></label><label>处理状态<select aria-label="筛选问题状态" value={filter} onChange={e=>setFilter(e.target.value)}><option value="open">未闭环</option><option value="all">全部</option><option value="resolved">已关闭</option><option value="not_applicable">不适用</option></select></label><label>责任专业<select aria-label="筛选问题专业" value={roleFilter} onChange={e=>setRoleFilter(e.target.value)}><option value="all">全部专业</option>{Object.entries(roleNames).map(([id,label])=><option key={id} value={id}>{label}</option>)}</select></label></div><div className="rq-issues">{visibleIssues.map(i=><button key={i.id} className="rq-issue" onClick={()=>setIssue(i)}><span><strong><em className={i.severity}>{severityLabels[i.severity]}</em>{i.description}</strong><small>{i.id} · {roleNames[i.owner_role]} · {issueStates[i.status]}</small><small>所需资料：{i.required_material}</small></span><span>查看详情 →</span></button>)}{!visibleIssues.length&&<p>当前筛选下没有问题。请结合资料范围与审核结论判断。</p>}</div></>}</>}
          {tab==='history'&&<><div className="rq-rounds">{result.round_records.map(r=><article key={r.round}><h4>{result.round_records.length===1?'统一审核':`第 ${r.round} 轮`} · {verdicts[r.audit.verdict]}</h4><p>{r.goal}</p>{r.audit.checks.map((c,i)=><p key={i}>{c.name}：{c.text}</p>)}<AuditPieces pieces={r.audit_pieces||[]}/>{r.prior_audits?.length>0&&<details><summary>引用修复前的审核记录</summary>{r.prior_audits.map((a,j)=><p key={j}>{verdicts[a.verdict]}：{a.summary}</p>)}</details>}</article>)}</div>{detailVersion.audits?.length>0&&<><h3>后续独立审核记录</h3>{detailVersion.audits.map((a,index)=><article className="rq-requirement" key={index}><h4>复核 {index+1} · {verdicts[a.verdict]}</h4><p>{a.summary}</p>{a.checks.map((c,i)=><p key={i}>{c.name}：{c.text}</p>)}{a.issues.map(i=><p key={i.id}>{i.id} · {i.description} · 所需资料：{i.required_material}</p>)}</article>)}</>}<div className="rq-buttons"><button disabled={busy||active(run)||!ready} onClick={()=>void command('audit')}>重新审核覆盖</button><button disabled={busy} onClick={()=>void command('export')}>重新生成 Word</button></div></>}
          </div>
        </section>}
        {!result&&!active(run)&&<section className="rq-panel"><p>还没有有效需求结果。可查看错误与资料，或新建需求；历史输入及阶段记录已保留。</p><button onClick={()=>newForm()}>新建测控需求</button></section>}
      </div>}
      </div>
    </div>
    {issue&&<div className="rq-overlay" onClick={e=>{if(e.target===e.currentTarget)setIssue(null)}}><section className="rq-drawer" role="dialog" aria-modal="true" aria-label="遗留问题详情"><button autoFocus className="rq-close" onClick={()=>setIssue(null)}>关闭 ×</button><small>{issue.id} · {severityLabels[issue.severity]} · {issueStates[issue.status]}</small><h3>{issue.description}</h3><dl><dt>责任专业</dt><dd>{roleNames[issue.owner_role]}</dd><dt>影响</dt><dd>{issue.impact}</dd><dt>所需资料</dt><dd>{issue.required_material}</dd><dt>建议动作</dt><dd>{issue.next_action}</dd><dt>关联需求 / 证据</dt><dd>{[...issue.requirement_ids,...issue.evidence_ids].join('、')||'待补充'}</dd><dt>关闭依据</dt><dd>{issue.closure_reason||'补充资料后由责任专业与独立审核确认，上传成功不等于问题关闭。'}</dd></dl><div className="rq-buttons"><button className="of-primary" onClick={()=>{setFeedbackFocus(issue.id);setFeedbackOpen(true);setTab('issues');setIssue(null)}}>选择建议或填写内容</button><button className="of-primary" onClick={()=>{if(detailVersion)newForm(detailVersion,issue)}}>基于此需求完善</button></div></section></div>}

    {cancelOpen&&<div className="rq-overlay"><section className="rq-confirm" role="alertdialog" aria-label="取消测控需求分析"><h3>取消本次分析？</h3><p>已生成的历史需求会保留；取消需等后端确认。</p><div className="rq-buttons"><button autoFocus onClick={()=>setCancelOpen(false)}>继续等待</button><button disabled={busy} onClick={()=>void command('cancel')}>确认取消</button></div></section></div>}
  </div>;
}
