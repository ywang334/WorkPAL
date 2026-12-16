import React, {useEffect, useRef, useState} from 'react';
import {workpalApi, type Schema} from './workpal-api';
import './strategy.css';
import './hardware.css';
import './software.css';

type Task=Schema['SoftwareTask']; type Run=Schema['SoftwareRun'];
type Version=Schema['SoftwareVersion']; type Source=Schema['SoftwareSource'];
const prefix='/software';
const roles=[['software-sequence','状态、联锁与降级实现选择'],['software-control','闭环算法实现选择'],['software-review','独立工程与代码审查']] as const;
const stages=[['prepare','冻结设计'],['parallel','并发编码'],['merge','组装源码'],['integration','独立审查'],['audit','定点修复与复审'],['export','交付初版']];
const projectStages=[['prepare','规划项目'],['parallel','生成模块'],['integration','源码审查'],['audit','定向修订与复审'],['export','交付项目']];
const artifactLabels:Record<string,string>={source:'下载控制软件源代码（ZIP）',review:'下载审查记录',json:'下载完整结果（JSON）',handoff:'下载交付说明（Word）',interfaces:'下载接口与闭环状态（Excel）'};
const traceLabels:Record<string,string>={implemented:'已有实现，待验证',partial:'部分实现',review_open:'审查待处理',blocked:'受阻',index_only:'仅有索引',unimplemented:'尚未实现',partial_core_only:'核心功能已定位',located_unverified:'已定位，语义待验证'};
const labels:Record<string,string>={queued:'等待执行',running:'正在执行',completed:'已完成',failed:'执行失败',interrupted:'执行中断',unknown:'结果待确认',pending:'等待开始',cancelled:'已取消'};

export function SoftwareWorkspace(){
  const [tasks,setTasks]=useState<Task[]>([]),[selected,setSelected]=useState<string|null>(()=>location.hash.split('/')[1]||null);
  const [task,setTask]=useState<Task|null>(null),[run,setRun]=useState<Run|null>(null),[versions,setVersions]=useState<Version[]>([]),[versionId,setVersionId]=useState('');
  const [detailTasks,setDetailTasks]=useState<Schema['DetailTask'][]>([]),[detailVersions,setDetailVersions]=useState<Schema['DetailVersion'][]>([]),[detailVersion,setDetailVersion]=useState('');
  const [draft,setDraft]=useState<string|null>(null),[expected,setExpected]=useState<string|null>(null),[source,setSource]=useState<Source|null>(null);
  const [generationMode,setGenerationMode]=useState<NonNullable<Schema['SoftwareStart']['generation_mode']>>('project');
  const [project,setProject]=useState(''),[information,setInformation]=useState(''),[dialect,setDialect]=useState<Schema['SoftwareStart']['dialect']>('generic'),[repair,setRepair]=useState(true);
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[connected,setConnected]=useState(true),[tab,setTab]=useState('code'),[path,setPath]=useState('');
  const submission=useRef<{body:string;key:string}|null>(null);
  const version=versions.find(v=>v.version_id===versionId)||versions[0],result=version?.result;
  const isProject=run?.request?.generation_mode==='project';
  const active=!!run&&['queued','running'].includes(run.status);
  const refresh=async()=>setTasks((await workpalApi<Schema['SoftwareTasks']>(prefix+'/tasks')).items);
  useEffect(()=>{void refresh().catch(e=>setError(e.message));void workpalApi<Schema['DetailTasks']>('/detail/tasks').then(v=>setDetailTasks(v.items)).catch(()=>{})},[]);
  useEffect(()=>{
    if(!selected){setTask(null);setRun(null);setVersions([]);return}
    let alive=true,loading=false,loaded:string|null|undefined;
    const load=async()=>{if(loading)return;loading=true;try{
      const t=await workpalApi<Task>(`${prefix}/tasks/${selected}`);if(!alive)return;
      const r=t.current_run_id?await workpalApi<Run>(`${prefix}/runs/${t.current_run_id}`):null;if(!alive)return;
      const latest=r?.version_id||t.current_version_id||null;
      if(loaded!==latest){const vs=await workpalApi<Schema['SoftwareVersions']>(`${prefix}/tasks/${selected}/versions`);if(!alive)return;loaded=latest;setVersions(vs.items)}
      setTask(t);setRun(r);setConnected(true);
    }catch(e){if(alive){setConnected(false);setError((e as Error).message)}}finally{loading=false}};
    void load();const timer=setInterval(load,1200);window.addEventListener('focus',load);
    return()=>{alive=false;clearInterval(timer);window.removeEventListener('focus',load)};
  },[selected]);
  const choose=(id:string)=>{setVersions([]);setTask(null);setRun(null);setSelected(id);setVersionId('');setPath('');setError('');history.replaceState(null,'','#software/'+id)};
  function newForm(){setSelected(null);setDraft(null);setExpected(null);setSource(null);setProject('');setInformation('');setGenerationMode('project');setError('');submission.current=null;history.replaceState(null,'','#software')}
  function revise(){if(!task||!run?.request)return;setDraft(task.task_id);setExpected(task.current_version_id||null);setSource(task.sources.find(s=>run.request?.source_ids.includes(s.source_id))||null);setProject(task.project);setInformation(run.request.information||'');setDialect(run.request.dialect);setRepair(run.request.auto_repair??true);setGenerationMode(run.request.generation_mode||'core');setSelected(null);submission.current=null;history.replaceState(null,'','#software')}
  async function ensureDraft(){if(draft)return draft;if(!project.trim())throw new Error('请先填写项目名称。');const t=await workpalApi<Task>(prefix+'/tasks',{schema_version:'1.0',project:project.trim()});setDraft(t.task_id);return t.task_id}
  async function upload(file:File){setBusy(true);setError('');try{const id=await ensureDraft();const form=new FormData();form.append('files',file);form.append('kind','design');setSource(await workpalApi<Source>(`${prefix}/tasks/${id}/sources`,form));await refresh()}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  async function importDetail(){if(!detailVersion)return;setBusy(true);setError('');try{const id=await ensureDraft();setSource(await workpalApi<Source>(`${prefix}/tasks/${id}/from-detail`,{schema_version:'1.0',version_id:detailVersion}));await refresh()}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  async function start(e:React.FormEvent){e.preventDefault();if(!source)return;setBusy(true);setError('');try{const id=await ensureDraft();const body={schema_version:'1.0',source_ids:[source.source_id],expected_version_id:expected,information,dialect,auto_repair:repair,generation_mode:generationMode};const text=JSON.stringify(body);if(submission.current?.body!==text)submission.current={body:text,key:crypto.randomUUID?.()||String(Date.now())};const r=await workpalApi<Run>(`${prefix}/tasks/${id}/runs`,body,'POST',submission.current.key);submission.current=null;choose(id);setRun(r);await refresh()}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  async function command(action:'recover'|'cancel'){if(!run)return;setBusy(true);try{setRun(await workpalApi<Run>(`${prefix}/runs/${run.run_id}/${action}`,{schema_version:'1.0'}));setError('')}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  const currentPath=result&&(path in result.files)?path:Object.keys(result?.files||{})[0]||'';
  return <div className="cs-workspace sw-workspace">
    <header className="cs-intro"><span className="cs-eyebrow">工程工作流 · 第五阶段</span><h2>控制软件编码</h2><p>从详细设计规划模块，生成候选 ST 项目、接口清单和验证计划。</p></header>
    <div className="cs-layout"><aside className="cs-history"><button className="of-primary" onClick={newForm}>＋ 新建编码任务</button>{tasks.map(t=><button className={selected===t.task_id?'selected':''} key={t.task_id} onClick={()=>choose(t.task_id)}>{t.project}<small>{t.current_version_id?'已有源码初版':'查看输入与执行'}</small></button>)}</aside>
      <main className="cs-main">{error&&<p className="error" role="alert">{error}</p>}
      {!selected?<form className="cs-panel sw-form" onSubmit={start}><h3>准备编码依据</h3><label>项目名称<input required maxLength={100} disabled={!!draft} value={project} onChange={e=>setProject(e.target.value)}/></label>
        {detailTasks.some(t=>t.current_version_id)&&<details><summary>使用已有详细设计</summary><label>第四阶段任务<select defaultValue="" onChange={e=>{setDetailVersion('');setDetailVersions([]);const id=e.target.value;if(id)void workpalApi<Schema['DetailVersions']>(`/detail/tasks/${id}/versions`).then(v=>{setDetailVersions(v.items);setDetailVersion(v.items[0]?.version_id||'')}).catch(e=>setError(e.message))}}><option value="">请选择详细设计任务</option>{detailTasks.filter(t=>t.current_version_id).map(t=><option key={t.task_id} value={t.task_id}>{t.project}</option>)}</select></label>{detailVersions.length>0&&<label>生成时间<select value={detailVersion} onChange={e=>setDetailVersion(e.target.value)}>{detailVersions.map(v=><option key={v.version_id} value={v.version_id}>{v.created_at?new Date(v.created_at).toLocaleString('zh-CN'):'生成记录 '+v.number}</option>)}</select></label>}<button type="button" disabled={busy||!detailVersion} onClick={()=>void importDetail()}>导入设计文档</button><p className="sw-note">按实际Word读取；缺少编码所需的完整定义时，请上传完整版。</p></details>}
        <label className="sw-upload">上传测控系统详细设计方案<input type="file" accept=".docx" disabled={busy} onChange={e=>{const f=e.target.files?.[0];if(f)void upload(f);e.target.value=''}}/></label>
        {source&&<p className="sw-source">{source.name}<small>已读取 {source.count} 个{generationMode==='project'?'工作项':'控制用例'} · 原件已冻结</small></p>}
        <label>生成范围<select aria-label="生成范围" value={generationMode} onChange={e=>setGenerationMode(e.target.value as typeof generationMode)}><option value="project">按详细设计生成项目</option><option value="full">按约定表格生成完整工程</option><option value="core">给水样例核心模块</option></select></label>
        {generationMode==='core'&&<p className="sw-note">生成测量选择、PI核心和门控；完整设备顺序、独立保护及平台适配仍待实现。</p>}
        <label>目标平台<select aria-label="目标平台" value={dialect} onChange={e=>setDialect(e.target.value as typeof dialect)}><option value="generic">通用 ST · 原生适配待完成</option><option value="codesys">CODESYS · 原生适配待完成</option><option value="siemens">Siemens SCL · 原生适配待完成</option><option value="twincat">TwinCAT ST · 原生适配待完成</option></select></label>
        <label>补充工程约束（选填）<textarea rows={3} maxLength={4000} value={information} onChange={e=>setInformation(e.target.value)}/></label>
        <label className="sw-checkbox"><input type="checkbox" checked={repair} onChange={e=>setRepair(e.target.checked)}/>{generationMode==='project'?'允许定向纠正与源码复审':'阶段返回格式、引用或结构有误时，允许纠正一次'}</label>
        <button className="of-primary" disabled={busy||!source}>开始控制软件编码 →</button><p className="sw-note">{generationMode==='project'?'按设计规模分配功能块，逐模块显示编码及审查进度。':'请提供含约定表格的详细设计文档。'}</p>
      </form>:<>
        <section className="cs-panel sw-execution" data-run-id={run?.run_id}><div className="cs-title-row"><div><span className="cs-eyebrow">执行过程</span><h3>{task?.project||'正在读取任务'}</h3><p>{run?labels[run.status]:'读取中'}{run?.created_at&&' · 开始于 '+new Date(run.created_at).toLocaleString('zh-CN')}</p></div><div className="cs-actions">{!active&&run?.request&&<button disabled={busy} onClick={revise}>补充后重新编码</button>}{(active||run?.recoverable)&&<button disabled={busy} onClick={()=>void command('cancel')}>取消执行</button>}{run?.recoverable&&<button disabled={busy} onClick={()=>void command('recover')}>继续原执行</button>}</div></div>
          {!connected&&<p role="status">正在重新连接，执行记录已保存。</p>}
          <ol className="cs-stages">{(isProject?projectStages:stages).map(([key,title],i)=><li key={key} className={key==='audit'&&!run?.steps.some(s=>s.role==='software-repair')?(run?.status==='completed'?'sw-skipped':''):run?.status==='completed'?'done':run?.stage===key?(run?.status==='failed'?'sw-failed':'current'):''}><span>{i+1}</span>{key==='audit'&&run?.status==='completed'&&!run.steps.some(s=>s.role==='software-repair')?'未触发修复':title}</li>)}</ol>
          <div className="cs-agents">{roles.map(([role,title])=>{const matches=(run?.steps||[]).filter(s=>s.role===role);const s=matches.find(s=>s.status==='failed')||matches.find(s=>s.status==='running'||s.status==='unknown')||matches.at(-1);const stopped=!s&&role==='software-review'&&run?.stage==='integration'&&run.status==='failed';return <article key={role}><span className="cs-agent-label">{isProject?(role==='software-sequence'?'项目架构':role==='software-control'?'功能块编码':'模块源码审查'):run?.request?.generation_mode==='full'&&role==='software-sequence'?'状态机、联锁与故障降级编码':run?.request?.generation_mode==='full'&&role==='software-control'?'闭环算法与调节编码':title}</span><strong>{s?labels[s.status]:stopped?'发送前检查失败':'等待开始'}</strong><p>{s?.activity||(role==='software-review'?'等待模块源码':'读取冻结设计')}</p>{(isProject||role==='software-review')&&matches.length>1&&<small>{matches.filter(s=>s.status==='completed').length}/{matches.length} 项已完成</small>}{s?.status==='running'&&s.started_at&&<small>已等待 {Math.max(0,Math.floor((Date.now()-Date.parse(s.started_at))/1000))} 秒</small>}{s?.summary&&<p>{s.summary}</p>}{!!s?.characters&&<small>已接收 {s.characters} 字</small>}</article>})}</div>
          <details className="cs-record"><summary>查看执行记录</summary>{run?.events.map((e,i)=><div key={i}><time>{new Date(e.at||Date.now()).toLocaleTimeString('zh-CN')}</time><span><strong>{e.title}</strong><p>{e.detail}</p></span></div>)}{run?.steps.filter(s=>s.role==='software-review'||isProject&&s.role==='software-control').map(s=><p key={s.key}>{s.title}：{labels[s.status]} · {s.summary||s.activity}</p>)}{run?.steps.filter(s=>s.role==='software-repair').map(s=><p key={s.key}>定点修复：{labels[s.status]} · {s.summary||s.activity}</p>)}</details>
          {run?.error&&<p className="error" role="alert">{run.error}</p>}
        </section>
        {result&&version&&<section className="cs-panel cs-result"><div className="cs-title-row"><div><span className="cs-eyebrow">控制软件源代码初版</span><h3>{result.delivery_state==='draft'?'源码草稿 · 存在待处理事项':'源码初版 · 待工程复核'}</h3><p>独立模型审查{result.review.verdict==='pass'?'已返回':'未通过'}，逐条意见待工程核实。</p></div><div className="hw-downloads">{version.artifacts.map(a=><a className={a.key==='source'?'of-primary':''} key={a.key} href={a.download_url} download>{artifactLabels[a.key]||a.name} ↓</a>)}</div></div>
          {versions.length>1&&<label>生成时间<select value={version.version_id} onChange={e=>setVersionId(e.target.value)}>{versions.map(v=><option key={v.version_id} value={v.version_id}>{v.created_at?new Date(v.created_at).toLocaleString('zh-CN'):'生成记录 '+v.number}</option>)}</select></label>}
          {result.contract.generation_method==='source_bound_template_library'&&<p className="sw-note">当前交付核心模块；完整顺序控制、独立保护矩阵及平台适配尚未完成。</p>}<p className="sw-note">人工复核待完成 · 目标编译未执行 · 动态及现场验证待执行</p>
          <div className="cs-tabs">{[['code','源码'],['review','审查与问题'],['trace','设计追溯'],['checks','校验与来源']].map(([key,title])=><button aria-pressed={tab===key} className={tab===key?'selected':''} key={key} onClick={()=>setTab(key)}>{title}</button>)}</div>
          {tab==='code'&&<div className="sw-code"><label>源代码文件<select value={currentPath} onChange={e=>setPath(e.target.value)}>{Object.keys(result.files).map(p=><option key={p}>{p}</option>)}</select></label><pre><code>{result.files[currentPath]}</code></pre></div>}
          {tab==='review'&&<>{result.findings.map((f,i)=><article className="cs-detail" key={f.id+i}><h4>{f.id}<span className="cs-badge">{f.severity}</span></h4><p>{f.description}</p>{f.path&&<code>{f.path}:{f.line_start}–{f.line_end}</code>}<p>{f.suggestion}</p></article>)}</>}
          {tab==='trace'&&<div className="cs-table"><table><thead><tr><th>设计用例</th><th>实现模块</th><th>状态</th></tr></thead><tbody>{result.trace.map((t,i)=><tr key={i}><td>{String(t.design_id)}</td><td>{Array.isArray(t.paths)?t.paths.join('、'):''}</td><td>{traceLabels[String(t.status)]||String(t.status)}{typeof t.line==='number'&&t.line>0&&<small> · 第 {t.line} 行</small>}{typeof t.explanation==='string'&&<p>{t.explanation}</p>}</td></tr>)}</tbody></table></div>}
          {tab==='checks'&&<><p>来源：{String(result.contract.source_name)}</p><code className="hw-hash">{String(result.contract.source_sha256)}</code><p>审查源码哈希：<code className="hw-hash">{result.source_sha256}</code></p>{result.checks.map((c,i)=><p key={i}>{String(c.name)} · {String(c.path)} · {String(c.status)}<small>{String(c.detail)}</small></p>)}</>}
        </section>}
      </>}
      </main></div>
  </div>;
}
