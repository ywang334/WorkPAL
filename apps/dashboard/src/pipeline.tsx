import React, {useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState} from 'react';
import {isTransientReadError, workpalApi, type Schema} from './workpal-api';
import {AgentFeed, feedFromCardRun, feedFromSteps, isPaused, type FeedRun} from './pipeline-feed';
import {
  DetailResult, HardwareResult, RequirementsResult, SoftwareResult, StrategyResult,
  detailHead, hardwareHead, requirementsHead, softwareHead, strategyHead, type ResultHead,
} from './pipeline-results';
import './requirements.css';
import './strategy.css';
import './hardware.css';
import './pipeline.css';

export type StageId = 'requirements' | 'strategy' | 'hardware' | 'detail' | 'software';
const STAGES: {id: StageId; label: string; short: string; action: string; input: string}[] = [
  {id: 'requirements', label: '控制需求分析', short: '需求分析', action: '开始需求分析', input: ''},
  {id: 'strategy', label: '控制策略设计', short: '策略设计', action: '开始策略设计', input: '测控需求'},
  {id: 'hardware', label: '物理接口与硬件设计', short: '硬件设计', action: '开始硬件设计', input: '控制策略方案'},
  {id: 'detail', label: '测控系统详细设计', short: '详细设计', action: '开始详细设计', input: '测控需求、控制策略方案、硬件设计工作簿'},
  {id: 'software', label: '控制软件编码', short: '软件编码', action: '开始软件编码', input: '测控系统详细设计方案'},
];
export const PIPELINE_STAGES = STAGES.map(s => s.id);

type AnyTask = {task_id: string; current_run_id?: string | null; current_run_status?: string | null; current_version_id?: string | null; created_at?: string; updated_at?: string; sources?: unknown[]};
export type Project = {name: string; updated: number; tasks: Partial<Record<StageId, AnyTask>>};
type ProjectAction = {kind: 'rename' | 'delete'; project: Project};
type AnyRun = {run_id: string; status: string; version_id?: string | null};
const live = (run: AnyRun | null | undefined) => !!run && ['queued', 'running'].includes(run.status);
const time = (t: AnyTask) => Date.parse(t.updated_at || t.created_at || '') || 0;
const newKey = () => crypto.randomUUID?.() || String(Date.now()) + Math.random();

function projectAnchor(project: Project) {
  const stage = PIPELINE_STAGES.find(s => project.tasks[s]);
  return stage && {stage, taskId: project.tasks[stage]!.task_id};
}

/* ---------- data ---------- */
export async function loadPipelineProjects(): Promise<Project[]> {
  const {items} = await workpalApi<Schema['PipelineTasks']>('/pipeline/tasks');
  const map = new Map<string, Project>();
  for (const t of items) {
    const p = map.get(t.name) || {name: t.name, updated: 0, tasks: {}};
    const prior = p.tasks[t.stage];
    // Prefer the most recent task that has actually been run; drafts only when nothing else exists.
    const better = !prior || (!!t.current_run_id !== !!prior.current_run_id ? !!t.current_run_id : time(t) > time(prior));
    if (better) p.tasks[t.stage] = t;
    p.updated = Math.max(p.updated, time(t));
    map.set(t.name, p);
  }
  return [...map.values()].sort((a, b) => b.updated - a.updated);
}

function useStageRead<T>(path: string | null, revision: string, visible: boolean, poll?: (value: T) => boolean) {
  const [result, setResult] = useState<{path: string; value: T} | null>(null);
  const [failure, setFailure] = useState<{path: string; message: string} | null>(null);
  const visibleRef = useRef(visible);
  useEffect(() => { visibleRef.current = visible; }, [visible]);
  useEffect(() => {
    if (!path) return;
    let alive = true, timer = 0, failures = 0;
    const schedule = (delay: number) => {
      timer = window.setTimeout(() => {
        if (visibleRef.current) void load();
        else schedule(delay);
      }, delay);
    };
    const load = async () => {
      try {
        const value = await workpalApi<T>(path);
        if (!alive) return;
        setResult({path, value});
        setFailure(null);
        failures = 0;
        if (poll?.(value)) schedule(1500);
      } catch (e) {
        if (!alive) return;
        if (isTransientReadError(e)) failures = 0;
        else if (++failures >= 3) setFailure({path, message: (e as Error).message});
        schedule(4000);
      }
    };
    void load();
    return () => { alive = false; clearTimeout(timer); };
  }, [path, revision, poll]);
  return {
    value: path && result?.path === path ? result.value : null,
    error: path && failure?.path === path ? failure.message : '',
  };
}

async function upstreamFile(url: string, name: string) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`读取上一步成果「${name}」失败`);
  return new File([await res.blob()], name);
}

/* ---------- shared UI ---------- */
function StartCard({title, inherited, children, after, more, info, setInfo, infoLabel, busy, disabled, action, onSubmit, onCancel}: {
  title: string; inherited: string[]; children?: React.ReactNode; after?: React.ReactNode; more?: React.ReactNode; info: string; setInfo: (v: string) => void;
  infoLabel?: string; busy: boolean; disabled?: boolean; action: string; onSubmit: () => void; onCancel?: () => void;
}) {
  return <form className="ap-card ap-start" onSubmit={e => { e.preventDefault(); onSubmit(); }}>
    <h3>{title}</h3>
    {inherited.length > 0 && <ul className="ap-inherit">{inherited.map(i => <li key={i}><span aria-hidden="true">✓</span>{i}</li>)}</ul>}
    <fieldset disabled={busy}>
      {children}
      <textarea rows={infoLabel ? 5 : 3} maxLength={8000} value={info} onChange={e => setInfo(e.target.value)} aria-label={infoLabel || '补充说明'}
        placeholder={infoLabel || '补充说明（选填）：设计边界、关注重点或已确认的约束'}/>
      {after}
      {more && <details className="ap-options"><summary>更多选项</summary><div>{more}</div></details>}
    </fieldset>
    <div className="ap-start-foot">
      {onCancel && <button type="button" className="ap-ghost" onClick={onCancel} disabled={busy}>取消</button>}
      <button type="submit" className="ap-primary" disabled={busy || disabled}>{busy ? '正在提交…' : action}</button>
    </div>
  </form>;
}

function FilePick({label, accept, multiple, onFiles}: {label: string; accept: string; multiple?: boolean; onFiles: (f: File[]) => void}) {
  return <label className="ap-file">{label}<input type="file" accept={accept} multiple={multiple}
    onChange={e => { const f = Array.from(e.target.files || []); if (f.length) onFiles(f); e.target.value = ''; }}/></label>;
}
function Chips({items, onRemove}: {items: {id: string; name: string; note?: string}[]; onRemove?: (id: string) => void}) {
  if (!items.length) return null;
  return <ul className="ap-chips">{items.map(i => <li key={i.id}><span>{i.name}</span>{i.note && <small>{i.note}</small>}
    {onRemove && <button type="button" aria-label={'移除 ' + i.name} onClick={() => onRemove(i.id)}>×</button>}</li>)}</ul>;
}

/* ---------- stage panel ---------- */
type StageProps = {stage: StageId; project: Project | null; onStarted: (stage: StageId, task: AnyTask, name: string) => void;
  onChanged: () => void; onWriteChange: (delta: number) => void; onNext: (s: StageId) => void; names: string[]};

function StagePanel({stage, project, onStarted, onChanged, onWriteChange, onNext, names, visible}: StageProps & {visible: boolean}) {
  const meta = STAGES.find(s => s.id === stage)!;
  const index = PIPELINE_STAGES.indexOf(stage);
  const task = project?.tasks[stage] || null;
  const [revision, setRevision] = useState(0);
  const runData = useStageRead<AnyRun & Record<string, any>>(
    task?.current_run_id ? `/${stage}/runs/${task.current_run_id}` : null,
    `${task?.current_run_status}|${revision}`, visible, live,
  );
  const run = runData.value;
  const versionId = run?.version_id || task?.current_version_id;
  const versionData = useStageRead<{version_id: string} & Record<string, any>>(
    task && versionId ? `/${stage}/tasks/${task.task_id}/versions/${versionId}` : null, '', visible,
  );
  const taskData = useStageRead<AnyTask>(
    task && stage === 'requirements' ? `/requirements/tasks/${task.task_id}` : null,
    `${task?.updated_at}|${revision}`, visible,
  );
  const fullTask = stage === 'requirements' ? taskData.value && {...taskData.value, ...task} : task;
  const [editing, setEditing] = useState(false), [busy, setBusy] = useState(false), [error, setError] = useState('');
  const [info, setInfo] = useState('');
  const version = versionData.value;
  const readError = runData.error || versionData.error || taskData.error;
  const loading = !!task && ((!run && !!task.current_run_id) || (!version && !!versionId) || !fullTask);
  const upstream = index > 0 ? project?.tasks[PIPELINE_STAGES[index - 1]] : null;
  const ready = index === 0 || !!upstream?.current_version_id;
  const fresh = !run && !version;
  const showForm = !loading && (editing || (fresh && !!fullTask) || !task) && ready && !live(run);

  useEffect(() => {
    if (run && (run.status !== task?.current_run_status || (run.version_id && run.version_id !== task?.current_version_id))) onChanged();
  }, [run?.run_id, run?.status, run?.version_id]); // eslint-disable-line react-hooks/exhaustive-deps

  async function act(fn: () => Promise<void>) {
    onWriteChange(1);
    setBusy(true); setError('');
    try { await fn(); } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); onWriteChange(-1); }
  }
  async function ensureTask(body: Record<string, unknown>) {
    if (task) return task;
    const created = await workpalApi<AnyTask>(`/${stage}/tasks`, {schema_version: '1.0', ...body});
    return created;
  }
  const launched = (t: AnyTask, name: string, next: AnyRun) => {
    setEditing(false); setInfo('');
    onStarted(stage, {...t, current_run_id: next.run_id, current_run_status: next.status}, name);
  };
  const command = (action: 'pause' | 'cancel' | 'recover') => act(async () => {
    if (!run) return;
    await workpalApi(`/${stage}/runs/${run.run_id}/${action}`, {schema_version: '1.0'});
    setRevision(n => n + 1);
    onChanged();
  });

  const feed: FeedRun | null = useMemo(() => run ? (stage === 'requirements' ? feedFromCardRun(run as unknown as Schema['CardRun']) : feedFromSteps(stage, run as never)) : null, [run, stage]);
  let head: ResultHead | null = null, body: React.ReactNode = null;
  if (version) {
    if (stage === 'requirements') {
      const v = version as unknown as Schema['CardVersion'];
      head = requirementsHead(v);
      body = <RequirementsResult version={v} sources={((fullTask?.sources || []) as Schema['CardSourceInfo'][])} blocked={busy || live(run) || !fullTask}
        onRun={next => { if (task) launched(task, project!.name, next); }}/>;
    } else if (stage === 'strategy') { const v = version as unknown as Schema['StrategyVersion']; head = strategyHead(v); body = <StrategyResult version={v}/>; }
    else if (stage === 'hardware') { const v = version as unknown as Schema['HardwareVersion']; head = hardwareHead(v); body = <HardwareResult version={v}/>; }
    else if (stage === 'detail') { const v = version as unknown as Schema['DetailVersion']; head = detailHead(v); body = <DetailResult version={v}/>; }
    else { const v = version as unknown as Schema['SoftwareVersion']; head = softwareHead(v); body = <SoftwareResult version={v}/>; }
  }
  const paused = !!feed && isPaused(feed);
  const status = live(run) ? '进行中' : paused ? '已暂停' : version ? (head?.tone === 'warn' ? '待确认' : '已完成') : loading ? '读取中' : run?.status === 'failed' || run?.status === 'interrupted' ? '未完成' : '待开始';
  const formProps = {project, task: fullTask, version, info, setInfo, busy, act, ensureTask, launched, names,
    revise: !!version, onCancel: version || run ? () => setEditing(false) : undefined};

  return <div className="ap-stage">
    <header className="ap-stage-head">
      <h2><span className="ap-step-no">第 {index + 1} 步</span>{meta.label}</h2>
      <span className={'ap-pill ' + (status === '进行中' ? 'live' : status === '已完成' ? 'ok' : (status === '待确认' || status === '已暂停') ? 'warn' : status === '未完成' ? 'bad' : '')}>{status}</span>
    </header>
    {(error || readError) && <p className="ap-error" role="alert">{error || readError}<button type="button" onClick={() => setError('')}>×</button></p>}
    {loading && !version && !readError && <p className="ap-muted ap-loading" role="status">正在读取步骤成果…</p>}
    {!loading && !ready && !version && !run && <div className="ap-card ap-locked"><p>需要先完成上一步「{STAGES[index - 1].label}」，这里会自动使用它的成果。</p>
      <button type="button" className="ap-primary" onClick={() => onNext(PIPELINE_STAGES[index - 1])}>前往{STAGES[index - 1].label}</button></div>}
    {showForm && (stage === 'requirements' ? <RequirementsStart {...formProps}/>
      : stage === 'strategy' ? <StrategyStart {...formProps}/>
      : stage === 'hardware' ? <HardwareStart {...formProps}/>
      : stage === 'detail' ? <DetailStart {...formProps}/>
      : <SoftwareStart {...formProps}/>)}
    {feed && run && <AgentFeed key={run.run_id} feed={feed} stage={stage} runId={run.run_id} visible={visible} busy={busy} onPause={() => void command('pause')} onCancel={() => void command('cancel')} onRecover={() => void command('recover')}/>}
    {!loading && !showForm && !live(run) && !paused && run && !version && <div className="ap-card ap-locked"><p>本次执行没有生成成果，可以调整输入后重新开始。</p>
      <button type="button" className="ap-primary" onClick={() => setEditing(true)}>重新开始</button></div>}
    {head && <section className="ap-card ap-result">
      <div className="ap-result-head">
        <div><h3 className={head.tone}>{head.title}</h3>{head.text && <p>{head.text}</p>}</div>
        <div className="ap-result-actions">
          {head.downloads.map(d => <a key={d.url} className={d.primary ? 'ap-primary' : 'ap-ghost'} href={d.url} download>{d.label}</a>)}
          {!loading && !live(run) && !showForm && <button type="button" className="ap-ghost" onClick={() => setEditing(true)}>重新生成</button>}
        </div>
      </div>
      <div className="ap-result-body">{body}</div>
      {index < STAGES.length - 1 && <footer className="ap-next"><span>下一步会自动使用本步成果</span>
        <button type="button" className="ap-primary" onClick={() => onNext(PIPELINE_STAGES[index + 1])}>继续{STAGES[index + 1].label} →</button></footer>}
    </section>}
  </div>;
}

type FormProps = {
  project: Project | null; task: (AnyTask & {sources?: unknown[]}) | null; version: Record<string, any> | null;
  info: string; setInfo: (v: string) => void; busy: boolean; act: (fn: () => Promise<void>) => Promise<void>;
  ensureTask: (body: Record<string, unknown>) => Promise<AnyTask>; launched: (t: AnyTask, name: string, run: AnyRun) => void;
  revise: boolean; onCancel?: () => void; names: string[];
};

/* ---------- 1. 控制需求分析 ---------- */
function RequirementsStart({project, task, version, info, setInfo, busy, act, ensureTask, launched, revise, onCancel, names}: FormProps) {
  const [name, setName] = useState(project?.name || ''), [files, setFiles] = useState<File[]>([]), [baselineFile, setBaselineFile] = useState<File | null>(null);
  const saved = ((task?.sources || []) as Schema['CardSourceInfo'][]).filter(s => !s.detached && s.role === 'design_source');
  const [kept, setKept] = useState<string[]>(revise ? [] : saved.map(s => s.source_id));
  useEffect(() => { if (!revise) setKept(saved.map(s => s.source_id)); }, [task?.task_id]); // eslint-disable-line react-hooks/exhaustive-deps
  const projectName = project?.name || name.trim();
  const hasInput = !!info.trim() || files.length > 0 || kept.length > 0 || !!baselineFile || revise;
  const submit = () => act(async () => {
    if (!project && names.includes(projectName)) throw new Error('已有同名项目，请在左侧项目列表中选择它。');
    const t = await ensureTask({module_name: projectName, project: projectName});
    const upload = async (list: File[], role: 'design_source' | 'baseline_card') => {
      const form = new FormData(); list.forEach(f => form.append('files', f)); form.append('role', role);
      form.append('metadata', JSON.stringify({schema_version: '1.0', approval: 'unknown'}));
      const value = await workpalApi<Schema['CardUpload']>(`/requirements/tasks/${t.task_id}/sources`, form);
      if (value.errors.length && !value.items.length) throw new Error(value.errors.map(e => e.name + '：' + e.text).join('；'));
      return value.items;
    };
    const added = files.length ? await upload(files, 'design_source') : [];
    const base = baselineFile ? (await upload([baselineFile], 'baseline_card'))[0] : null;
    const baseline = base ? {kind: 'uploaded_card', source_id: base.source_id, task_id: null, version_id: null}
      : revise && version ? {kind: 'generated_card', task_id: t.task_id, version_id: version.version_id, source_id: null} : null;
    const run = await workpalApi<AnyRun>(`/requirements/tasks/${t.task_id}/runs`, {schema_version: '1.0', workflow_version: 'document-v3', review_mode: 'strict',
      operation: 'generate', baseline, current_information: info, issue_ids: [], source_ids: [...kept, ...added.map(s => s.source_id)]}, 'POST', newKey());
    launched(t, projectName, run);
  });
  const attach = <div className="ap-attach">
    <FilePick label="＋ 添加资料" multiple accept=".pdf,.docx,.xlsx,.pptx,.csv,.txt,.md,.json" onFiles={f => setFiles(old => [...old, ...f])}/>
    <Chips items={[...saved.filter(s => kept.includes(s.source_id)).map(s => ({id: s.source_id, name: s.name})), ...files.map((f, i) => ({id: 'new' + i, name: f.name}))]}
      onRemove={id => id.startsWith('new') ? setFiles(old => old.filter((_, i) => 'new' + i !== id)) : setKept(old => old.filter(v => v !== id))}/>
  </div>;
  return <StartCard title={revise ? '完善测控需求' : project ? '开始控制需求分析' : '新建项目'} busy={busy}
    inherited={revise ? ['以当前测控需求为基础完善'] : []} info={info} setInfo={setInfo} after={attach}
    infoLabel={revise ? '说明需要补充或修改的内容' : '描述控制系统的需求：被控对象、控制目标、运行工况等'}
    action={revise ? '开始完善' : '开始需求分析'} disabled={!projectName || !hasInput} onSubmit={() => void submit()} onCancel={onCancel}
    more={<FilePick label={baselineFile ? `已选择已有测控需求：${baselineFile.name}` : '基于已有测控需求（Word）'} accept=".docx" onFiles={f => setBaselineFile(f[0])}/>}>
    {!project && <input className="ap-name" required maxLength={100} value={name} onChange={e => setName(e.target.value)} placeholder="项目名称，例如：AP1000 主给水系统" aria-label="项目名称" autoFocus/>}
  </StartCard>;
}

/* ---------- 2. 控制策略设计 ---------- */
function StrategyStart({project, task, info, setInfo, busy, act, ensureTask, launched, revise, onCancel}: FormProps) {
  const [strict, setStrict] = useState(false);
  const card = project?.tasks.requirements?.current_version_id;
  const submit = () => act(async () => {
    const t = await ensureTask({project: project!.name});
    const run = await workpalApi<AnyRun>(`/strategy/tasks/${t.task_id}/runs`, {schema_version: '1.0', source_id: null, card_version_id: card, information: info,
      review_mode: strict ? 'strict' : 'basic', expected_version_id: task?.current_version_id || null}, 'POST', newKey());
    launched(t, project!.name, run);
  });
  return <StartCard title={revise ? '重新设计控制策略' : '开始控制策略设计'} inherited={[`项目：${project?.name}`, '测控需求（来自上一步）']}
    info={info} setInfo={setInfo} busy={busy} action={revise ? '重新设计' : '开始策略设计'} onSubmit={() => void submit()} onCancel={onCancel}
    more={<label className="ap-check"><input type="checkbox" checked={strict} onChange={e => setStrict(e.target.checked)}/>加严工程内容核对</label>}/>;
}

/* ---------- 3. 物理接口与硬件设计 ---------- */
function HardwareStart({project, task, info, setInfo, busy, act, ensureTask, launched, revise, onCancel}: FormProps) {
  const [platform, setPlatform] = useState(''), [spare, setSpare] = useState(''), [width, setWidth] = useState(''), [strict, setStrict] = useState(false);
  const [supplements, setSupplements] = useState<Schema['HardwareSource'][]>([]);
  const strategy = project?.tasks.strategy?.current_version_id;
  const addSupplement = (file: File, kind: 'interfaces' | 'catalog') => act(async () => {
    const t = await ensureTask({project: project!.name});
    const form = new FormData(); form.append('files', file); form.append('kind', kind);
    const s = await workpalApi<Schema['HardwareSource']>(`/hardware/tasks/${t.task_id}/sources`, form);
    setSupplements(old => [...old.filter(v => v.kind !== kind), s]);
  });
  const submit = () => act(async () => {
    const t = await ensureTask({project: project!.name});
    const run = await workpalApi<AnyRun>(`/hardware/tasks/${t.task_id}/runs`, {schema_version: '1.0', workflow: 'hardware-workbook-v2', source_id: null, strategy_version_id: strategy,
      supplement_ids: supplements.map(s => s.source_id), information: platform.trim() ? `控制平台：${platform.trim()}\n${info}` : info,
      spare_percent: spare === '' ? null : Number(spare), cabinet_width_mm: width === '' ? null : Number(width),
      review_mode: strict ? 'strict' : 'basic', expected_version_id: task?.current_version_id || null}, 'POST', newKey());
    launched(t, project!.name, run);
  });
  return <StartCard title={revise ? '重新设计物理接口与硬件' : '开始物理接口与硬件设计'} inherited={[`项目：${project?.name}`, '控制策略方案（来自上一步）']}
    info={info} setInfo={setInfo} busy={busy} action={revise ? '重新设计' : '开始硬件设计'} onSubmit={() => void submit()} onCancel={onCancel}
    more={<>
      <div className="ap-grid">
        <label>控制平台<input value={platform} maxLength={160} onChange={e => setPlatform(e.target.value)} placeholder="已确定的平台或型号"/></label>
        <label>备用通道比例（%）<input type="number" min={0} max={100} value={spare} onChange={e => setSpare(e.target.value)}/></label>
        <label>柜内可用宽度（mm）<input type="number" min={1} value={width} onChange={e => setWidth(e.target.value)}/></label>
      </div>
      <div className="ap-grid">
        <FilePick label="工艺物理接口提资" accept=".xlsx,.json" onFiles={f => void addSupplement(f[0], 'interfaces')}/>
        <FilePick label="硬件目录与兼容关系" accept=".xlsx,.json" onFiles={f => void addSupplement(f[0], 'catalog')}/>
      </div>
      <Chips items={supplements.map(s => ({id: s.source_id, name: s.name, note: `${s.count} 项`}))} onRemove={id => setSupplements(old => old.filter(s => s.source_id !== id))}/>
      <label className="ap-check"><input type="checkbox" checked={strict} onChange={e => setStrict(e.target.checked)}/>严格复核</label>
    </>}/>;
}

/* ---------- 4. 测控系统详细设计 ---------- */
function DetailStart({project, task, info, setInfo, busy, act, ensureTask, launched, revise, onCancel}: FormProps) {
  const [strict, setStrict] = useState(false), [rules, setRules] = useState<File | null>(null), [phase, setPhase] = useState('');
  const submit = () => act(async () => {
    const tasks = project!.tasks;
    const t = await ensureTask({project: project!.name});
    setPhase('正在读取前三步成果…');
    try {
      const [req, str, hw] = await Promise.all([
        workpalApi<Schema['CardVersion']>(`/requirements/tasks/${tasks.requirements!.task_id}/versions/${tasks.requirements!.current_version_id}`),
        workpalApi<Schema['StrategyVersion']>(`/strategy/tasks/${tasks.strategy!.task_id}/versions/${tasks.strategy!.current_version_id}`),
        workpalApi<Schema['HardwareVersion']>(`/hardware/tasks/${tasks.hardware!.task_id}/versions/${tasks.hardware!.current_version_id}`)]);
      const io = hw.artifacts.find(a => a.key === 'io');
      if (!io) throw new Error('硬件设计没有可用的工作簿，请先重新生成硬件设计。');
      const files: [File, string][] = [
        [await upstreamFile(req.artifact.download_url, req.artifact.name), 'card'],
        [await upstreamFile(str.artifact.download_url, str.artifact.name), 'strategy'],
        [await upstreamFile(io.download_url, io.name), 'io'],
        ...(rules ? [[rules, 'regulations'] as [File, string]] : [])];
      const ids: string[] = [];
      for (const [file, kind] of files) {
        const form = new FormData(); form.append('files', file); form.append('kind', kind);
        ids.push((await workpalApi<Schema['DetailSource']>(`/detail/tasks/${t.task_id}/sources`, form)).source_id);
      }
      setPhase('');
      const run = await workpalApi<AnyRun>(`/detail/tasks/${t.task_id}/runs`, {schema_version: '1.0', source_ids: ids, information: info,
        review_mode: strict ? 'strict' : 'basic', expected_version_id: task?.current_version_id || null}, 'POST', newKey());
      launched(t, project!.name, run);
    } finally { setPhase(''); }
  });
  return <StartCard title={revise ? '重新进行详细设计' : '开始测控系统详细设计'}
    inherited={[`项目：${project?.name}`, '测控需求', '控制策略方案', '硬件设计工作簿']}
    info={info} setInfo={setInfo} busy={busy} action={phase || (revise ? '重新设计' : '开始详细设计')} onSubmit={() => void submit()} onCancel={onCancel}
    more={<>
      <FilePick label={rules ? `运行规程：${rules.name}` : '补充运行规程'} accept=".docx,.pdf,.md,.txt" onFiles={f => setRules(f[0])}/>
      <label className="ap-check"><input type="checkbox" checked={strict} onChange={e => setStrict(e.target.checked)}/>跨章节工程复核</label>
    </>}/>;
}

/* ---------- 5. 控制软件编码 ---------- */
function SoftwareStart({project, task, info, setInfo, busy, act, ensureTask, launched, revise, onCancel}: FormProps) {
  const [dialect, setDialect] = useState<Schema['SoftwareStart']['dialect']>('generic');
  const submit = () => act(async () => {
    const t = await ensureTask({project: project!.name});
    const source = await workpalApi<Schema['SoftwareSource']>(`/software/tasks/${t.task_id}/from-detail`, {schema_version: '1.0', version_id: project!.tasks.detail!.current_version_id});
    const run = await workpalApi<AnyRun>(`/software/tasks/${t.task_id}/runs`, {schema_version: '1.0', source_ids: [source.source_id], expected_version_id: task?.current_version_id || null,
      information: info, dialect, auto_repair: true, generation_mode: 'project'}, 'POST', newKey());
    launched(t, project!.name, run);
  });
  return <StartCard title={revise ? '重新生成控制软件' : '开始控制软件编码'} inherited={[`项目：${project?.name}`, '测控系统详细设计方案（来自上一步）']}
    info={info} setInfo={setInfo} busy={busy} action={revise ? '重新编码' : '开始软件编码'} onSubmit={() => void submit()} onCancel={onCancel}
    more={<label>目标平台<select value={dialect} onChange={e => setDialect(e.target.value as typeof dialect)}>
      <option value="generic">通用 ST</option><option value="codesys">CODESYS</option><option value="siemens">Siemens SCL</option><option value="twincat">TwinCAT ST</option></select></label>}/>;
}

/* ---------- workspace ---------- */
function ProjectStages({stage, ...props}: StageProps) {
  const [visited, setVisited] = useState<StageId[]>([stage]);
  useEffect(() => { setVisited(old => old.includes(stage) ? old : [...old, stage]); }, [stage]);
  return PIPELINE_STAGES.filter(s => s === stage || visited.includes(s)).map(s =>
    <div key={s} hidden={s !== stage}>
      <StagePanel {...props} stage={s} visible={s === stage}/>
    </div>
  );
}

function ProjectActions({name, disabled, onAction}: {
  name: string; disabled: boolean; onAction: (kind: ProjectAction['kind'], trigger: HTMLButtonElement) => void;
}) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    if (!open) return;
    if (disabled) { setOpen(false); return; }
    const trigger = triggerRef.current!;
    const menu = menuRef.current!;
    const anchor = trigger.getBoundingClientRect();
    const {width, height} = menu.getBoundingClientRect();
    const edge = 8, gap = 4;
    const below = anchor.bottom + gap;
    const top = below + height > window.innerHeight - edge ? anchor.top - height - gap : below;
    menu.style.left = `${Math.max(edge, Math.min(anchor.right - width, window.innerWidth - width - edge))}px`;
    menu.style.top = `${Math.max(edge, top)}px`;
    menu.querySelector('button')?.focus({preventScroll: true});

    const dismiss = () => setOpen(false);
    const dismissOutside = ({target}: Event) => {
      if (target instanceof Node && !trigger.contains(target) && !menu.contains(target)) dismiss();
    };
    document.addEventListener('pointerdown', dismissOutside);
    document.addEventListener('focusin', dismissOutside);
    document.addEventListener('scroll', dismiss, true);
    window.addEventListener('resize', dismiss);
    return () => {
      document.removeEventListener('pointerdown', dismissOutside);
      document.removeEventListener('focusin', dismissOutside);
      document.removeEventListener('scroll', dismiss, true);
      window.removeEventListener('resize', dismiss);
    };
  }, [open, disabled]);

  function closeAndFocus() {
    triggerRef.current?.focus({preventScroll: true});
    setOpen(false);
  }
  function select(kind: ProjectAction['kind']) {
    closeAndFocus();
    onAction(kind, triggerRef.current!);
  }
  function onMenuKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    const items = event.currentTarget.querySelectorAll('button');
    const first = items[0], last = items[items.length - 1];
    switch (event.key) {
      case 'Escape':
        event.preventDefault();
        event.stopPropagation();
        closeAndFocus();
        break;
      case 'Tab':
        closeAndFocus();
        break;
      case 'ArrowDown':
      case 'ArrowUp':
        event.preventDefault();
        (event.target === first ? last : first).focus();
        break;
      case 'Home':
      case 'End':
        event.preventDefault();
        (event.key === 'Home' ? first : last).focus();
        break;
    }
  }

  const expanded = open && !disabled;
  return <>
    <button type="button" ref={triggerRef} className="ap-project-more" aria-label={'更多操作：' + name}
      title="更多操作" aria-haspopup="menu" aria-expanded={expanded} disabled={disabled}
      onClick={() => setOpen(value => !value)} onKeyDown={event => {
        if (event.key === 'ArrowDown') { event.preventDefault(); setOpen(true); }
      }}>
      <svg viewBox="0 0 20 20" width="18" height="18" fill="currentColor" aria-hidden="true">
        <circle cx="4" cy="10" r="1.5"/><circle cx="10" cy="10" r="1.5"/><circle cx="16" cy="10" r="1.5"/>
      </svg>
    </button>
    {expanded && <div ref={menuRef} className="ap-project-menu" role="menu" aria-label={name} onKeyDown={onMenuKeyDown}>
      <button type="button" role="menuitem" tabIndex={-1} onClick={() => select('rename')}>
        <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M13.5 6.5l4 4M4 20l1-5 10-10a2.8 2.8 0 0 1 4 4L9 19l-5 1z"/>
        </svg>
        重命名
      </button>
      <button type="button" role="menuitem" tabIndex={-1} className="ap-project-delete" onClick={() => select('delete')}>
        <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5m4-5v5"/>
        </svg>
        删除
      </button>
    </div>}
  </>;
}

function parseHash() {
  const [, a, b] = location.hash.slice(1).split('/');
  return {name: a ? decodeURIComponent(a) : null, stage: (PIPELINE_STAGES as string[]).includes(b) ? b as StageId : null};
}

export function ControlPipeline() {
  const [projects, setProjects] = useState<Project[] | null>(null), [error, setError] = useState('');
  const initial = useMemo(() => {
    const parts = location.hash.slice(1).split('/');
    // Old per-stage links (#strategy/<task>) resolve to the owning project once lists load.
    if ((PIPELINE_STAGES as string[]).includes(parts[0])) return {legacy: {stage: parts[0] as StageId, task: parts[1]}, name: null, stage: parts[0] as StageId};
    return {legacy: null, ...parseHash()};
  }, []);
  const [name, setName] = useState<string | null>(initial.name), [stage, setStage] = useState<StageId>(initial.stage || 'requirements');
  const [query, setQuery] = useState('');
  const [projectAction, setProjectAction] = useState<ProjectAction | null>(null);
  const [renameDraft, setRenameDraft] = useState('');
  const [saving, setSaving] = useState(false), [actionError, setActionError] = useState('');
  const [stageWrites, setStageWrites] = useState(0);
  const actionDialog = useRef<HTMLDialogElement>(null);
  const actionReturnFocus = useRef<HTMLButtonElement>(null);
  const actionKey = useRef('');
  const refreshSequence = useRef(0);
  const legacy = useRef(initial.legacy);
  const pendingOpen = useRef(initial.name && !initial.stage ? initial.name : null);

  useEffect(() => {
    const dialog = actionDialog.current;
    if (projectAction && dialog && !dialog.open) dialog.showModal();
  }, [projectAction]);

  const refresh = useCallback(async () => {
    const sequence = ++refreshSequence.current;
    const list = await loadPipelineProjects();
    if (sequence !== refreshSequence.current) return;
    setProjects(list);
    if (pendingOpen.current) {
      const found = list.find(p => p.name === pendingOpen.current);
      pendingOpen.current = null;
      if (found) open(found);
    }
    if (legacy.current) {
      const {stage: st, task: id} = legacy.current; legacy.current = null;
      const found = list.find(p => Object.values(p.tasks).some(t => t?.task_id === id)) || null;
      if (found) { setName(found.name); setStage(st); }
    }
  }, []);
  useEffect(() => {
    void refresh().catch(e => { if (!isTransientReadError(e)) setError(e.message); });
    const timer = setInterval(() => void refresh().catch(() => {}), 8000);
    return () => clearInterval(timer);
  }, [refresh]);

  const project = projects?.find(p => p.name === name) || null;
  useEffect(() => { history.replaceState(null, '', '#pipeline' + (name ? '/' + encodeURIComponent(name) + '/' + stage : '')); }, [name, stage]);

  function open(p: Project) {
    setName(p.name);
    const furthest = [...PIPELINE_STAGES].reverse().find(s => p.tasks[s]?.current_run_id);
    setStage(furthest || 'requirements');
  }
  function editProject(kind: ProjectAction['kind'], project: Project, trigger: HTMLButtonElement) {
    actionReturnFocus.current = trigger;
    actionKey.current = newKey();
    setActionError('');
    setRenameDraft(project.name);
    setProjectAction({kind, project});
  }
  const newName = renameDraft.trim();
  async function saveProjectAction() {
    if (!projectAction || saving) return;
    const {kind, project: target} = projectAction;
    const anchor = projectAnchor(target);
    if (!anchor || (kind === 'rename' && (!newName || newName === target.name))) return;
    const path = `/pipeline/projects/${anchor.stage}/${anchor.taskId}`;
    setSaving(true);
    setActionError('');
    try {
      if (kind === 'rename') {
        const body: Schema['PipelineProjectRename'] = {schema_version: '1.0', name: newName};
        await workpalApi(path, body, 'PATCH', actionKey.current);
      } else {
        await workpalApi(path, undefined, 'DELETE');
      }
      refreshSequence.current++;
      const matches = (p: Project) => p.tasks[anchor.stage]?.task_id === anchor.taskId;
      if (kind === 'rename') {
        setProjects(list => list?.map(p => matches(p) ? {...p, name: newName} : p) ?? null);
        if (name === target.name) setName(newName);
      } else {
        actionReturnFocus.current = null;
        setProjects(list => list?.filter(p => !matches(p)) ?? null);
        if (name === target.name) { setName(null); setStage('requirements'); }
      }
      actionDialog.current?.close();
      void refresh().catch(() => {});
    } catch (e) {
      setActionError(isTransientReadError(e) ? '暂时无法确认操作结果，可以重试。' : (e as Error).message);
    } finally {
      setSaving(false);
    }
  }
  function onStarted(st: StageId, task: AnyTask, projectName: string) {
    setProjects(old => {
      const list = old ? [...old] : [];
      const i = list.findIndex(p => p.name === projectName);
      const p = i >= 0 ? {...list[i], tasks: {...list[i].tasks}} : {name: projectName, updated: Date.now(), tasks: {}};
      p.tasks[st] = task;
      if (i >= 0) list[i] = p; else list.unshift(p);
      return list;
    });
    setName(projectName); setStage(st);
    void refresh().catch(() => {});
  }
  const stepState = (s: StageId) => {
    const t = project?.tasks[s];
    return t?.current_version_id ? 'done' : t?.current_run_id ? 'started' : 'todo';
  };
  const filtered = (projects || []).filter(p => !query || p.name.toLowerCase().includes(query.toLowerCase()));

  return <div className="ap">
    <aside className="ap-projects">
      <button type="button" className="ap-primary ap-new" onClick={() => { setName(null); setStage('requirements'); }}>＋ 新建项目</button>
      {(query || (projects?.length || 0) > 8) && <input type="search" className="ap-search" value={query} onChange={e => setQuery(e.target.value)} placeholder="搜索项目" aria-label="搜索项目"/>}
      <ul>{filtered.map(p => {
        const done = PIPELINE_STAGES.filter(s => p.tasks[s]?.current_version_id).length;
        return <li key={projectAnchor(p)?.taskId || p.name} className={p.name === name ? 'selected' : ''}>
          <button type="button" className="ap-project-open" aria-current={p.name === name} title={p.name} onClick={() => open(p)}>
            <strong>{p.name}</strong>
            <span className="ap-mini" aria-label={`已完成 ${done}/5 步`}>{PIPELINE_STAGES.map(s => <i key={s} className={p.tasks[s]?.current_version_id ? 'done' : p.tasks[s]?.current_run_id ? 'started' : ''}/>)}</span>
          </button>
          <ProjectActions name={p.name} disabled={stageWrites > 0} onAction={(kind, trigger) => editProject(kind, p, trigger)}/>
        </li>;
      })}</ul>
      {projects && !projects.length && <p className="ap-muted">还没有项目</p>}
    </aside>
    <main className="ap-main">
      <header className="ap-head">
        <h1 className="ap-title" title={project?.name || '新建项目'}>{project?.name || '新建项目'}</h1>
        <ol className="ap-stepper">{STAGES.map((s, i) => {
          const st = stepState(s.id);
          return <li key={s.id} className={st + (s.id === stage ? ' current' : '')}>
            <button type="button" title={s.label} disabled={!project && i > 0} onClick={() => setStage(s.id)} aria-current={s.id === stage ? 'step' : undefined}>
              <span className="ap-node">{st === 'done' ? '✓' : i + 1}</span><span className="ap-label">{s.short}</span>
            </button></li>;
        })}</ol>
      </header>
      {error && <p className="ap-error" role="alert">{error}<button type="button" onClick={() => setError('')}>×</button></p>}
      {projects === null ? <p className="ap-muted ap-loading">正在加载项目…</p>
        : <ProjectStages key={project ? projectAnchor(project)?.taskId || project.name : 'new'} stage={project ? stage : 'requirements'} project={project}
            names={projects.map(p => p.name)} onStarted={onStarted} onChanged={() => void refresh().catch(() => {})}
            onWriteChange={delta => setStageWrites(n => n + delta)} onNext={setStage}/>}
    </main>
    {projectAction && <dialog ref={actionDialog} className="of-modal ap-project-dialog"
      role={projectAction.kind === 'delete' ? 'alertdialog' : undefined}
      aria-labelledby="ap-project-action-title"
      aria-describedby={projectAction.kind === 'delete' ? 'ap-delete-description' : undefined}
      onCancel={e => { if (saving) e.preventDefault(); }} onClose={() => {
        actionReturnFocus.current?.focus({preventScroll: true});
        actionReturnFocus.current = null;
        setProjectAction(null);
      }}>
      <h2 id="ap-project-action-title">{projectAction.kind === 'rename' ? '重命名项目' : '删除项目'}</h2>
      <form onSubmit={e => { e.preventDefault(); if (projectAction.kind === 'rename') void saveProjectAction(); }}>
        {projectAction.kind === 'rename'
          ? <label>项目名称<input required maxLength={100} value={renameDraft} disabled={saving}
              onChange={e => { actionKey.current = newKey(); setRenameDraft(e.target.value); setActionError(''); }}/></label>
          : <p id="ap-delete-description">确认删除「{projectAction.project.name}」？该项目的各阶段记录和成果将从工作台移除。</p>}
        {actionError && <p className="ap-error" role="alert">{actionError}</p>}
        <div className="of-actions">
          <button type="button" disabled={saving} onClick={() => actionDialog.current?.close()}>取消</button>
          {projectAction.kind === 'rename'
            ? <button type="submit" className="of-primary" disabled={saving || !newName || newName === projectAction.project.name}>
                {saving ? '正在保存…' : '保存'}
              </button>
            : <button type="button" className="of-danger" disabled={saving} onClick={() => void saveProjectAction()}>
                {saving ? '正在删除…' : '确认删除'}
              </button>}
        </div>
      </form>
    </dialog>}
  </div>;
}
