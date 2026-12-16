import React, {useEffect, useRef, useState} from 'react';
import {workpalApi, type Schema} from './workpal-api';
import './strategy.css';
import './hardware.css';
import {HardwareWorkbookView} from './hardware-workbook';
import {HardwareProgress,isWorkbookRun} from './hardware-progress';

type Task=Schema['HardwareTask'];
type Run=Schema['HardwareRun'];
type Version=Schema['HardwareVersion'];
type Source=Schema['HardwareSource'];
const prefix='/hardware';
const labels:Record<string,string>={queued:'等待执行',running:'正在执行',completed:'已完成',failed:'执行失败',interrupted:'执行待恢复',cancelled:'已取消',pending:'待补充',unknown:'待确认',allocated:'已分配',nonwired:'通信 / 软件',eligible:'可选',conditional:'有限制',blocked:'不可选',major:'主要',critical:'严重',minor:'一般',info:'提示'};
function elapsed(start:string,end?:string|null){const seconds=Math.max(0,Math.floor(((end?Date.parse(end):Date.now())-Date.parse(start))/1000));return seconds<60?`${seconds}秒`:`${Math.floor(seconds/60)}分${seconds%60}秒`}
const roles=[['hardware-interface','工艺接口核查'],['hardware-capability','硬件能力预审'],['hardware-design','硬件配置设计']] as const;
const stages=[['prepare','整理输入'],['parallel','并发接口展开'],['design','配置设计'],['allocate','分配与校验'],['export','生成交付物']] as const;

export function HardwareWorkspace(){
  const initial=location.hash.split('/');
  const [selected,setSelected]=useState<string|null>(initial[1]&&initial[1]!=='new'?initial[1]:null);
  const [tasks,setTasks]=useState<Task[]>([]),[strategies,setStrategies]=useState<Schema['StrategyTask'][]>([]);
  const [task,setTask]=useState<Task|null>(null),[run,setRun]=useState<Run|null>(null);
  const [versions,setVersions]=useState<Version[]>([]),[versionId,setVersionId]=useState('');
  const [draftId,setDraftId]=useState<string|null>(null),[expected,setExpected]=useState<string|null>(null);
  const [project,setProject]=useState(''),[information,setInformation]=useState(''),[platform,setPlatform]=useState('');
  const [source,setSource]=useState<Source|null>(null),[supplements,setSupplements]=useState<Source[]>([]);
  const [strategyId,setStrategyId]=useState(initial[1]==='new'?initial[2]||'':'');
  const [spare,setSpare]=useState(''),[width,setWidth]=useState(''),[strict,setStrict]=useState(false);
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[connected,setConnected]=useState(true);
  const [tab,setTab]=useState('io'),[query,setQuery]=useState(''),[onlyPending,setOnlyPending]=useState(false),[diagramKey,setDiagramKey]=useState('overview');
  const submission=useRef<{body:string;key:string}|null>(null);
  const draftPromise=useRef<Promise<string>|null>(null);
  const version=versions.find(v=>v.version_id===versionId)||versions[0];
  const result=version?.result;
  const active=!!run&&['queued','running'].includes(run.status);

  async function refresh(){
    const [a,b]=await Promise.all([workpalApi<Schema['HardwareTasks']>(prefix+'/tasks'),workpalApi<Schema['StrategyTasks']>('/strategy/tasks')]);
    setTasks(a.items);setStrategies(b.items);
    const upstream=b.items.find(t=>t.current_version_id===strategyId);
    if(upstream&&!project)setProject(upstream.project);
  }
  useEffect(()=>{void refresh().catch(e=>setError(e.message))},[]);
  useEffect(()=>{
    if(!selected){setTask(null);setRun(null);setVersions([]);return}
    let alive=true,loading=false,loaded:string|null|undefined=undefined;
    const load=async()=>{
      if(loading)return;loading=true;
      try{
        const t=await workpalApi<Task>(`${prefix}/tasks/${selected}`);
        if(!alive)return;
        const r=t.current_run_id?await workpalApi<Run>(`${prefix}/runs/${t.current_run_id}`):null;
        if(!alive)return;
        const latest=r?.version_id||t.current_version_id||null;
        if(loaded!==latest){const v=await workpalApi<Schema['HardwareVersions']>(`${prefix}/tasks/${selected}/versions`);if(!alive)return;loaded=latest;setVersions(v.items);if(latest)void refresh().catch(()=>{})}
        setTask(t);setRun(r);setConnected(true);
      }catch(e){if(alive){setConnected(false);setError((e as Error).message)}}finally{loading=false}
    };
    void load();const timer=setInterval(load,1200);window.addEventListener('focus',load);return()=>{alive=false;clearInterval(timer);window.removeEventListener('focus',load)};
  },[selected]);
  function choose(id:string){setSelected(id);setVersionId('');setTab('io');setError('');history.replaceState(null,'','#hardware/'+id)}
  function newForm(){setSelected(null);setDraftId(null);draftPromise.current=null;setExpected(null);setSource(null);setSupplements([]);setProject('');setInformation('');setPlatform('');setStrategyId('');setSpare('');setWidth('');setStrict(false);setError('');submission.current=null;history.replaceState(null,'','#hardware')}
  function revise(){
    if(!task||!run?.request)return;
    const req=run.request;setSelected(null);setDraftId(task.task_id);setExpected(task.current_version_id||null);setProject(task.project);
    setSource(task.sources.find(s=>s.source_id===req.source_id)||null);setStrategyId(req.strategy_version_id||'');
    setSupplements(task.sources.filter(s=>req.supplement_ids?.includes(s.source_id)));
    const match=(req.information||'').match(/^控制平台：([^\n]*)\n?/);setPlatform(match?.[1]||'');setInformation(match?(req.information||'').slice(match[0].length):req.information||'');setSpare(req.spare_percent==null?'':String(req.spare_percent));setWidth(req.cabinet_width_mm==null?'':String(req.cabinet_width_mm));setStrict(req.review_mode==='strict');submission.current=null;
  }
  async function ensureDraft(){
    if(draftId)return draftId;
    if(draftPromise.current)return draftPromise.current;
    if(!project.trim())throw new Error('请先填写项目名称。');
    draftPromise.current=workpalApi<Task>(prefix+'/tasks',{schema_version:'1.0',project:project.trim()}).then(value=>{setDraftId(value.task_id);return value.task_id}).catch(error=>{draftPromise.current=null;throw error});return draftPromise.current;
  }
  async function upload(file:File,kind:'strategy'|'interfaces'|'catalog'){
    setBusy(true);setError('');
    try{
      const id=await ensureDraft();const body=new FormData();body.append('files',file);body.append('kind',kind);
      const value=await workpalApi<Source>(`${prefix}/tasks/${id}/sources`,body);
      if(kind==='strategy'){setSource(value);setStrategyId('')}else setSupplements(old=>[...old.filter(s=>s.kind!==kind),value]);
      await refresh();
    }catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  async function start(event:React.FormEvent){
    event.preventDefault();setBusy(true);setError('');
    try{
      const id=await ensureDraft();
      const body={schema_version:'1.0',source_id:source?.source_id||null,strategy_version_id:strategyId||null,
        supplement_ids:supplements.map(s=>s.source_id),workflow:'hardware-workbook-v2',information:platform.trim()?`控制平台：${platform.trim()}\n${information}`:information,spare_percent:spare===''?null:Number(spare),
        cabinet_width_mm:width===''?null:Number(width),review_mode:strict?'strict':'basic',expected_version_id:expected};
      const serialized=JSON.stringify(body);
      if(submission.current?.body!==serialized)submission.current={body:serialized,key:crypto.randomUUID?.()||String(Date.now())};
      const value=await workpalApi<Run>(`${prefix}/tasks/${id}/runs`,body,'POST',submission.current.key);
      submission.current=null;choose(id);setRun(value);await refresh();
    }catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  async function command(action:'recover'|'cancel'){
    if(!run)return;setBusy(true);setError('');
    try{setRun(await workpalApi<Run>(`${prefix}/runs/${run.run_id}/${action}`,{schema_version:'1.0'}))}
    catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  const stage=run?.stage==='validate'||run?.stage==='audit'?'allocate':run?.stage;
  const signals=new Map(result?.input.signals.map(s=>[s.id,s]));
  const filtered=result?.allocations.filter(r=>(!onlyPending||r.status==='pending')&&(!query||`${r.tag} ${r.physical_address} ${signals.get(r.signal_id)?.object}`.toLowerCase().includes(query.toLowerCase())))||[];
  const diagrams=version?.artifacts.filter(a=>a.name.endsWith('.svg'))||[];
  const diagram=diagrams.find(a=>a.key===diagramKey)||diagrams[0];
  return <div className="cs-workspace hw-workspace">
    <section className="cs-intro"><div><span className="cs-eyebrow">控制工程 · 第三阶段</span><h2>物理接口与硬件设计</h2><p>承接控制策略，将信号与设备映射到可追溯的硬件配置。</p></div><button disabled={busy} onClick={newForm}>＋ 新建设计</button></section>
    {error&&<div className="error" role="alert">{error}<button onClick={()=>setError('')}>关闭</button></div>}
    <div className="cs-columns"><aside className="cs-history"><h3>设计记录</h3>{tasks.length?tasks.map(t=><button className={selected===t.task_id?'selected':''} key={t.task_id} onClick={()=>choose(t.task_id)}>{t.project}<small>{t.current_version_id?'查看设计工作簿':'查看执行过程'}</small></button>):<p>从一份控制策略开始。</p>}</aside>
      <main className="cs-main">{!selected?<form className="cs-panel cs-form" onSubmit={start}><h3>设计输入</h3><fieldset disabled={busy}>
        <label>项目名称<input required maxLength={100} value={project} onChange={e=>setProject(e.target.value)} placeholder="填写系统或项目名称"/></label>
        <label>选择第二阶段方案<select value={strategyId} onChange={e=>{setStrategyId(e.target.value);setSource(null);const t=strategies.find(t=>t.current_version_id===e.target.value);if(t)setProject(t.project)}}><option value="">上传控制策略Word，或选择历史方案</option>{strategies.filter(t=>t.current_version_id).map(t=><option key={t.task_id} value={t.current_version_id!}>{t.project}</option>)}</select></label>
        <label className="cs-upload">上传控制策略方案（Word）<input aria-label="上传控制策略方案" type="file" accept=".docx" onChange={e=>{if(e.target.files?.[0])void upload(e.target.files[0],'strategy');e.target.value=''}}/></label>
        {source&&<div className="cs-source"><strong>{source.name}</strong><span>{source.count?`${source.count} 个逻辑信号`:'完整Word已读取，接口将在生成时展开'}</span><a href={source.download_url} download>查看原件 ↓</a></div>}
        <label>控制平台（选填）<input aria-label="控制平台" value={platform} maxLength={160} onChange={e=>setPlatform(e.target.value)} placeholder="填写已确定的平台或型号；未指定时采用功能规格"/></label>
        <details className="hw-advanced"><summary>补充接口与硬件目录（选填）</summary><div className="hw-supplements">{(['interfaces','catalog'] as const).map(kind=><div key={kind}><label>{kind==='interfaces'?'工艺物理接口提资':'硬件目录与兼容关系'}<input aria-label={kind==='interfaces'?'上传物理接口提资':'上传硬件目录'} type="file" accept=".xlsx,.json" onChange={e=>{if(e.target.files?.[0])void upload(e.target.files[0],kind);e.target.value=''}}/></label><a href={kind==='interfaces'&&source&&draftId?`/api/v1/hardware/tasks/${draftId}/sources/${source.source_id}/interfaces-template`:`/api/v1/hardware/templates/${kind}`} download>下载填写模板 ↓</a>{supplements.filter(s=>s.kind===kind).map(s=><p key={s.source_id}>{s.name} · {s.count} 项 <button type="button" onClick={()=>setSupplements(old=>old.filter(v=>v.source_id!==s.source_id))}>移除</button></p>)}</div>)}</div></details>
        <p className="cs-boundary">输出一份Excel，包含I/O、通信与内部变量、保护接口及硬件配置。未指定平台或目录时，给出功能规格建议和待确认项。</p>
        <label>设计补充说明<textarea rows={3} maxLength={Math.max(0,8000-(platform.trim()?platform.trim().length+6:0))} value={information} onChange={e=>setInformation(e.target.value)} placeholder="补充冗余要求、保护边界、厂家限制及机柜条件。"/></label>
        <details className="hw-advanced"><summary>高级设计约束（选填）</summary><p>按项目规范或机柜资料填写，未明确时留空。</p><div className="hw-settings"><label>备用通道比例（%）<input type="number" min={0} max={100} value={spare} onChange={e=>setSpare(e.target.value)} placeholder="按项目要求填写"/></label><label>柜内可用安装宽度（mm）<input type="number" min={1} value={width} onChange={e=>setWidth(e.target.value)} placeholder="按机柜资料填写"/></label></div></details>
        <label className="cs-review"><input type="checkbox" checked={strict} onChange={e=>setStrict(e.target.checked)}/><span>严格复核模式（新流程已包含独立内容审查）</span></label>
        <div className="cs-method"><span>接口并发展开</span><b>→</b><span>硬件规划与程序分配</span><b>→</b><span>独立审查 · Excel交付</span></div>
        <button className="of-primary" disabled={busy||(!source&&!strategyId)} type="submit">{busy?'正在准备…':'开始物理接口与硬件设计 →'}</button>
      </fieldset></form>:<>
        <section className="cs-panel"><div className="cs-title-row"><div><h3>{task?.project||'物理接口与硬件设计'}</h3><p>{run?labels[run.status]:'正在读取记录'}{run?.cancel_requested&&run.status!=='cancelled'?' · 正在确认取消':''}</p></div><div className="cs-actions">{!active&&run?.request&&<button disabled={busy} onClick={revise}>补充后重新设计</button>}{(active||run?.recoverable)&&!run?.cancel_requested&&<button disabled={busy} onClick={()=>void command('cancel')}>取消执行</button>}{run?.recoverable&&<button disabled={busy} onClick={()=>void command('recover')}>{run.cancel_requested?'继续确认取消':'继续原执行'}</button>}</div></div>
          {!connected&&<p role="status">连接中断，正在重新读取执行记录。</p>}
          {run&&isWorkbookRun(run)?<HardwareProgress run={run}/>:<>
          <ol className="cs-stages">{stages.map(([key,name],i)=><li key={key} className={run?.status==='completed'?'done':key===stage?(run?.status==='failed'?'failed':'current'):stages.findIndex(s=>s[0]===stage)>i?'done':''}><span>{i+1}</span>{name}{run?.status==='failed'&&key===stage?' · 已停止':''}</li>)}</ol>
          <div className="cs-agents">{(run?.request?.workflow==='hardware-workbook-v2' ? (run.steps.length?run.steps.map(s=>[s.key,s.title]):[['workbook/plan','接口分工与边界规划']]) : roles).map(([role,title])=>{const s=run?.steps.find(s=>s.key===role||s.role===role);return <article key={role} className={s?.status==='failed'?'hw-agent-failed':''}><span className="cs-agent-label">{title}</span><strong>{s?labels[s.status]:'等待开始'}</strong><p>{s?.activity||(role==='hardware-design'?'等待两路核查汇合':'读取已选材料')}</p>{s?.status==='running'&&s.started_at&&<small>已等待 {elapsed(s.started_at,active?null:run?.updated_at)}</small>}{s?.summary&&<p className="cs-summary">{s.summary}</p>}{s?.status==='running'&&s.characters>0&&<small>已接收 {s.characters} 字</small>}</article>})}</div>
          </>}
          {run&&<><div className="cs-latest" role="status"><strong>{run.events.at(-1)?.title}</strong><p>{run.events.at(-1)?.detail}</p></div><details className="cs-record"><summary>查看执行记录</summary>{run.events.map((e,i)=><div key={i}><time>{new Date(e.at||Date.now()).toLocaleTimeString('zh-CN')}</time><span><strong>{e.title}</strong><p>{e.detail}</p></span></div>)}{run.steps.filter(s=>s.role==='hardware-audit').map(s=><p key={s.key}>独立复审：{labels[s.status]} · {s.summary||s.activity}</p>)}</details></>}
          {run?.error&&<p className="error" role="alert">{run.error}</p>}
        </section>
        {result&&version&&<section className="cs-panel cs-result"><div className="cs-title-row"><div><span className="cs-eyebrow">物理接口与硬件设计</span><h3>{result.workbook?(result.workbook.review.verdict==='pass'?'物理设计已整理 · 待工程确认':'物理设计需修订 · 查看审查意见'):result.delivery_state==='draft'?'设计草稿 · 有待补充事项':'物理设计已整理 · 待工程复核'}</h3><p>{result.decision.summary}</p></div><div className="hw-downloads">{version.artifacts.filter(a=>['io','configuration'].includes(a.key)).map(a=><a className="of-primary" key={a.key} href={a.download_url} download>{a.key==='io'?(result.workbook?'下载物理接口与硬件设计（Excel）':'下载I/O信号分配表（Excel）'):'下载硬件配置图（PDF）'} ↓</a>)}</div></div>
          {versions.length>1&&<label>生成时间<select value={version.version_id} onChange={e=>{setVersionId(e.target.value);setDiagramKey('overview')}}>{versions.map(v=><option key={v.version_id} value={v.version_id}>{v.created_at?new Date(v.created_at).toLocaleString('zh-CN'):'生成记录 '+v.number}</option>)}</select></label>}
          {result.workbook?<HardwareWorkbookView key={version.version_id} workbook={result.workbook} input={result.input}/>:<>
          <div className="hw-metrics"><span><strong>{result.input.signals.length}</strong>逻辑信号</span><span><strong>{result.allocations.filter(r=>r.status==='allocated').length}</strong>{result.workbook?'项目预分配通道':'已分配通道'}</span><span><strong>{result.allocations.filter(r=>r.status==='pending').length}</strong>待明确接口</span><span><strong>{result.modules.length}</strong>I/O卡件</span></div>
          <nav className="cs-tabs" aria-label="硬件设计结果">{[['io','I/O信号分配'],['diagram',result.workbook?'硬件配置':'硬件配置图'],['capability','选型校核'],['issues',`待提资与问题 ${result.checks.length}`],['source','输入追溯']].map(([key,label])=><button key={key} className={tab===key?'selected':''} onClick={()=>setTab(key)}>{label}</button>)}</nav>
          {tab==='io'&&<><div className="hw-filter"><input aria-label="筛选信号" value={query} onChange={e=>setQuery(e.target.value)} placeholder="搜索位号、对象或物理地址"/><label><input type="checkbox" checked={onlyPending} onChange={e=>setOnlyPending(e.target.checked)}/>仅看待补充</label></div><p>显示 {filtered.length} 项。完整参数、接线依据和上游原文可在Excel中查看。{result.workbook&&' 当前通道含条件性及通信互斥备选，基础安装数量见工作簿场景统计。'}</p><div className="cs-table"><table><thead><tr><th>信号 / 对象</th><th>接口制式</th><th>{result.workbook?'端子与项目预地址':'端子与物理地址'}</th><th>状态</th></tr></thead><tbody>{filtered.map(r=>{const s=signals.get(r.signal_id);return <tr key={r.signal_id}><td><strong>{r.tag}</strong><p>{s?.object}</p></td><td>{r.io_type==='unknown'?'接入方式待定':r.io_type}<p>{s?.interface?.signal||'制式待确认'}</p></td><td>{r.physical_address||(r.status==='nonwired'?'通信或软件来源':'待分配')}<p>{s?.interface?.field_terminal||(r.status==='nonwired'?'按来源定义接入':'现场端子待提资')}{r.cabinet_terminal?' → '+r.cabinet_terminal:''}</p></td><td><span className={'cs-badge '+r.status}>{labels[r.status]}</span></td></tr>})}</tbody></table></div></>}
          {tab==='diagram'&&<>{result.workbook&&<p>模块配置、机柜分支槽位、端子电缆和容量统计已合并至Excel的05～10工作表；地址为项目预分配。</p>}<div className="cs-loop-tabs">{diagrams.map((d,i)=><button className={diagram?.key===d.key?'selected':''} key={d.key} onClick={()=>setDiagramKey(d.key)}>{d.key==='overview'?'硬件总览':d.key==='pending'?'待提资范围':`机柜配置 ${i}`}</button>)}</div>{diagram&&<><div className="cs-diagram"><img src={diagram.download_url} alt="硬件配置图"/></div><a href={diagram.download_url} download>下载当前图（SVG） ↓</a></>}</>}
          {tab==='capability'&&<><p>{result.capability.summary}</p>{!result.catalog.length&&<p>硬件目录待补充，尚未确定具体型号。</p>}{result.capability.candidates.map(c=><article className="cs-detail" key={c.catalog_id}><h4>{result.catalog.find(v=>v.id===c.catalog_id)?.name||c.catalog_id}<span className={'cs-badge '+c.status}>{labels[c.status]}</span></h4><p>{c.reason}</p><small>{result.catalog.find(v=>v.id===c.catalog_id)?.basis}</small></article>)}</>}
          {tab==='issues'&&<>{result.audit&&<p>独立复审：{result.audit.verdict==='pass'?'通过':'存在问题'} · {result.audit.summary}</p>}{result.interface_review.proposed_signals.map((s,i)=><article className="cs-detail" key={'proposed'+i}><h4>建议新增接口 · 待工艺确认</h4><p>{s}</p></article>)}{result.checks.map((c,i)=><article className="cs-detail" key={c.id+i}><h4>{c.id}<span className="cs-badge">{labels[c.severity]}</span></h4><p>{c.description}</p><p>下一步：{c.next_action}</p><small>{c.refs.join('、')}</small></article>)}{!result.checks.length&&<p>本次资料校核未发现阻断项，待工程复核。</p>}</>}
          {tab==='source'&&<><p>{result.input.name}</p><code className="hw-hash">{result.input.sha256}</code>{result.input.lineage.map((s,i)=><p key={i}>{s}</p>)}<p>原文定位和全部冻结条目保存在Excel的“上游原文追溯”工作表。</p></>}
          </>}
        </section>}
      </>}</main>
    </div>
  </div>;
}
