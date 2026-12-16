import {useEffect, useLayoutEffect, useRef, useState, type CSSProperties} from 'react';
import type {Schema} from './workpal-api';
import type {StageId} from './pipeline';

/** One unit of agent work, normalised across the five pipeline stages. */
export type FeedStep = {
  key: string; agent: string; title: string; status: string;
  activity: string; summary: string; started: string | null; finished: string | null;
};
export type FeedLog = {at: string; title: string; detail: string};
export type FeedRun = {
  status: string; milestones: readonly Milestone[]; currentMilestone: number; created_at: string; updated_at: string;
  elapsedSeconds?: number | null;
  steps: FeedStep[]; logs: FeedLog[]; error: string | null;
  recoverable: boolean; cancel_requested: boolean; code: string | null;
};
export const isPaused = (feed: {status: string; code?: string | null}) => feed.status === 'interrupted' && feed.code === 'PAUSED';

const agentNames: Record<string, string> = {
  'requirements-control': '需求主控智能体', 'requirements-source': '资料解析智能体',
  'requirements-function': '控制功能分析智能体', 'requirements-mode': '控制模式分析智能体',
  'requirements-performance': '控制指标分析智能体', 'requirements-protection': '保护定值分析智能体',
  'requirements-measurement': '测控配置分析智能体', 'requirements-auditor': '需求审核智能体',
  'strategy-analysis': '总体架构智能体', 'strategy-capability': '测控能力校核智能体',
  'strategy-design': '策略设计智能体', 'strategy-audit': '方案审核智能体',
  'hardware-interface': '接口核查智能体', 'hardware-capability': '硬件能力智能体',
  'hardware-design': '硬件配置智能体', 'hardware-audit': '硬件审查智能体',
  'detail-safety': '故障安全设计智能体', 'detail-cases': '控制用例设计智能体',
  'detail-integration': '系统集成智能体', 'detail-audit': '详细设计审核智能体',
  'software-sequence': '项目架构智能体', 'software-control': '功能块编码智能体',
  'software-review': '代码审查智能体', 'software-repair': '代码修复智能体',
};
export const agentName = (role?: string | null) => (role && agentNames[role]) || '平台智能体';

type Milestone = readonly [label: string, phases: readonly string[]];

// A milestone spans any review, repair, and recheck loop within that part of the workflow.
const workflows: Record<StageId, readonly Milestone[]> = {
  requirements: [
    ['整理资料与分工', ['source', 'plan']],
    ['分析与编写', ['analysis', 'editing']],
    ['审核与按需修订', ['audit', 'revision']],
    ['生成需求文档', ['export']],
  ],
  strategy: [
    ['规划总体架构', ['prepare']],
    ['分功能域设计', ['parallel', 'recheck']],
    ['归并、核对与修订', ['design', 'audit', 'validate']],
    ['生成策略方案', ['export']],
  ],
  hardware: [
    ['规划接口范围', ['prepare']],
    ['展开物理接口', ['parallel']],
    ['选型、分配与审查', ['design', 'allocate', 'audit', 'validate']],
    ['生成设计工作簿', ['export']],
  ],
  detail: [
    ['读取上游成果', ['prepare']],
    ['并行详细设计', ['parallel']],
    ['汇合设计', ['merge']],
    ['集成审查与校验', ['integration', 'validate', 'audit']],
    ['生成详细设计方案', ['export']],
  ],
  software: [
    ['规划软件项目', ['prepare']],
    ['编码功能模块', ['parallel', 'merge']],
    ['源码审查与按需修订', ['integration', 'audit']],
    ['交付源码', ['export']],
  ],
};

const legacyRequirements: readonly Milestone[] = [
  ['整理资料', ['source']],
  ['分轮分析与审核', ['r1', 'r2', 'r3']],
  ['生成需求文档', ['export']],
];
const requirementsAudit: readonly Milestone[] = [['追加审核', ['audit']]];

type StepRun = {status: string; stage: string; created_at: string; updated_at: string; error?: string | null; error_code?: string | null; recoverable: boolean; cancel_requested: boolean;
  elapsed_seconds?: Schema['StrategyRun']['elapsed_seconds'];
  steps: Schema['StrategyStep'][]; events: {at?: string | null; title: string; detail: string}[];
  request?: {generation_mode?: string} | null};

function currentMilestone(milestones: readonly Milestone[], phase: string) {
  const key = phase.split('/')[0];
  return milestones.findIndex(([, phases]) => phases.includes(key));
}

export function feedFromSteps(stage: StageId, run: StepRun): FeedRun {
  const milestones = stage === 'software' && ['core', 'full'].includes(run.request?.generation_mode || '')
    ? workflows.software.slice(1) : workflows[stage];
  return {
    status: run.status, milestones, currentMilestone: currentMilestone(milestones, run.stage), created_at: run.created_at, updated_at: run.updated_at,
    elapsedSeconds: run.elapsed_seconds,
    error: run.error ?? null, recoverable: run.recoverable, cancel_requested: run.cancel_requested, code: run.error_code ?? null,
    steps: run.steps.map(s => ({key: s.key, agent: agentName(s.role), title: s.title, status: s.status, activity: s.activity,
      summary: s.summary, started: s.started_at ?? null, finished: s.finished_at ?? null})),
    logs: run.events.map(e => ({at: e.at || run.updated_at, title: e.title, detail: e.detail})),
  };
}

/** Requirements runs report an event stream plus currently-active stages; fold them into steps. */
export function feedFromCardRun(run: Schema['CardRun']): FeedRun {
  const steps = new Map<string, FeedStep>();
  for (const e of run.events || []) {
    // Events without a role are phase markers (shown in the header and log), not agent tasks.
    if (!e.role) continue;
    const key = e.stage + '|' + e.role;
    const step = steps.get(key) || {key, agent: agentName(e.role), title: e.title, status: 'running',
      activity: '', summary: '', started: e.at, finished: null};
    if (e.kind === 'started') { step.title = e.title; step.started = step.started || e.at; }
    if (e.kind === 'progress' || e.kind === 'retry') step.activity = e.summary || e.title;
    if (e.kind === 'completed' || e.kind === 'published') { step.status = 'completed'; step.summary = e.summary; step.finished = e.at; }
    if (e.kind === 'failed') { step.status = 'failed'; step.summary = e.summary; step.finished = e.at; }
    if (e.kind === 'warning') step.summary = e.summary || e.title;
    steps.set(key, step);
  }
  const active = new Set<string>();
  for (const a of run.active_stages || []) {
    const key = a.stage + '|' + (a.role || '');
    active.add(key);
    const prior = steps.get(key);
    steps.set(key, {key, agent: agentName(a.role || 'requirements-control'), title: a.title, status: 'running',
      activity: a.activity, summary: prior?.summary || '',
      started: a.started_at, finished: null});
  }
  const live = ['queued', 'running'].includes(run.status);
  for (const [key, step] of steps) if (step.status === 'running' && !active.has(key)) step.status = live || run.status === 'completed' ? 'completed' : 'unknown';
  const milestones = run.request.operation === 'audit' ? requirementsAudit
    : run.request.workflow_version ? workflows.requirements : legacyRequirements;
  return {
    status: run.status, milestones, currentMilestone: currentMilestone(milestones, run.stage), created_at: run.created_at, updated_at: run.updated_at,
    error: run.error ?? null, recoverable: run.recoverable, cancel_requested: run.cancel_requested, code: run.error_code ?? null,
    steps: [...steps.values()],
    logs: (run.events || []).map(e => ({at: e.at, title: e.title, detail: e.summary})),
  };
}

export function duration(start?: string | null, end?: string | null) {
  if (!start) return '';
  return formatDuration(((end ? Date.parse(end) : Date.now()) - Date.parse(start)) / 1000);
}

function formatDuration(seconds: number) {
  const s = Math.max(0, Math.floor(seconds));
  return s < 60 ? `${s} 秒` : s < 3600 ? `${Math.floor(s / 60)} 分 ${s % 60} 秒` : `${Math.floor(s / 3600)} 小时 ${Math.floor(s % 3600 / 60)} 分`;
}

const verbs: Record<string, string> = {running: '正在', completed: '已完成', failed: '未完成', pending: '等待', unknown: '待确认', cancelled: '已取消', queued: '等待'};

const previewLine = /^([\u3400-\u9fff]{2,10}) · (.+)$/;

function OutputPreview({text}: {text: string}) {
  const lines = text.split('\n').flatMap(line => {
    const match = line.match(previewLine);
    return match ? [{label: match[1], value: match[2]}] : [];
  });
  let start = lines.length;
  let remaining = 480;
  while (start > 0 && lines.length - start < 3 && remaining > 0) {
    start -= 1;
    remaining -= Array.from(lines[start].value).length;
  }
  const earlier = lines.slice(0, start);
  const recent = lines.slice(start);
  if (remaining < 0) {
    const [first] = recent;
    const characters = Array.from(first.value);
    const cut = -remaining;
    earlier.push({...first, value: characters.slice(0, cut).join('') + '…'});
    recent[0] = {...first, value: '…' + characters.slice(cut).join('')};
  }

  const output = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  useLayoutEffect(() => {
    if (output.current && follow.current) output.current.scrollTop = output.current.scrollHeight;
  }, [text]);
  return <div className="ap-live-output" aria-label="实时分析内容">
    {earlier.length > 0 && <details className="ap-output-history">
      <summary>较早的分析内容</summary>
      <div>{earlier.map(({label, value}, i) => <p key={i}><b>{label}</b>{value}</p>)}</div>
    </details>}
    <div className="ap-output-recent" ref={output} onScroll={e => {
      const el = e.currentTarget;
      follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 8;
    }}>
      {recent.map(({label, value}, i) => <p key={i}><b>{label}</b>{value}
        {i === recent.length - 1 && <i className="ap-caret" aria-hidden="true"/>}
      </p>)}
    </div>
  </div>;
}

function Step({step, open, onToggle, active, paused, output}: {step: FeedStep; open: boolean; onToggle: () => void; active: boolean; paused: boolean; output?: string}) {
  const running = active && step.status === 'running';
  const held = paused && ['running', 'unknown'].includes(step.status);
  const liveOutput = running && typeof output === 'string' && previewLine.test(output.split('\n', 1)[0]) ? output : '';
  return <li className={'ap-step ap-step-' + (held ? 'paused' : step.status)}>
    <button type="button" className="ap-step-head" aria-expanded={open} onClick={onToggle}>
      <span className="ap-avatar" aria-hidden="true">{running ? <i className="ap-spin"/> : held ? '‖' : step.status === 'completed' ? '✓' : step.status === 'failed' ? '!' : step.agent.slice(0, 1)}</span>
      <span className="ap-step-line"><b>{step.agent}</b><span>{held ? '已暂停 · ' : verbs[step.status] || ''}{step.title}</span></span>
      <time>{duration(step.started, running ? null : step.finished)}</time>
      <span className="ap-chevron" aria-hidden="true">›</span>
    </button>
    {open && <div className="ap-thought">
      {liveOutput ? <OutputPreview text={liveOutput}/> : <>
        {step.activity && <p className="ap-thought-text">{step.activity}</p>}
        {!running && step.summary && step.summary !== step.activity && <p className="ap-thought-result">{step.summary}</p>}
        {!step.activity && (running || !step.summary) && <p className="ap-thought-text">{running ? '正在分析…' : '没有更多记录。'}{running && <i className="ap-caret" aria-hidden="true"/>}</p>}
      </>}
    </div>}
  </li>;
}

const milestoneStatuses: Record<string, string> = {
  queued: '待开始', running: '进行中', completed: '已完成', paused: '已暂停',
  failed: '未完成', interrupted: '已中断', result_unknown: '待确认', cancelled: '已终止',
};
const milestoneMarks: Record<string, string> = {
  completed: '✓', paused: 'Ⅱ', result_unknown: '?', failed: '!', interrupted: '!', cancelled: '−',
};

function RunProgress({feed, status}: {feed: FeedRun; status: string}) {
  const milestones = feed.milestones.map(([label], index) => {
    const current = index === feed.currentMilestone && status !== 'completed' && status !== 'queued';
    const state = status === 'completed' || index < feed.currentMilestone ? 'completed'
      : current ? status : 'queued';
    return {label, state, current};
  });
  const done = milestones.filter(m => m.state === 'completed').length;
  const total = milestones.length;
  const trackStyle = {
    '--ap-track-inset': `${50 / total}%`,
    '--ap-track-edge': total === 1 ? '50%' : 'var(--ap-node-radius)',
    '--ap-track-columns': total === 1 ? 'minmax(0, 1fr)' : [
      'minmax(0, .5fr)', ...Array(total - 2).fill('minmax(0, 1fr)'), 'minmax(0, .5fr)',
    ].join(' '),
    '--ap-track-fill': total === 1 ? 0 : Math.min(1, done / (total - 1)),
  } as CSSProperties;
  return <div className="ap-run-progress">
    <div className="ap-progress-path" style={trackStyle}>
      <div className="ap-progress-track" role="progressbar" aria-label="流程进度"
        aria-valuemin={0} aria-valuemax={total} aria-valuenow={done} aria-valuetext={`已完成 ${done} / ${total} 步`}>
        <i aria-hidden="true"/>
      </div>
      <ol className="ap-milestones" aria-label="流程进度">
        {milestones.map(({label, state, current}) => <li key={label} className={'ap-milestone ap-progress-' + state}
          aria-current={current ? 'step' : undefined}>
          <i className="ap-milestone-marker" aria-hidden="true">{milestoneMarks[state]}</i>
          <div className="ap-milestone-copy"><span>{label}</span><small>{milestoneStatuses[state]}</small></div>
        </li>)}
      </ol>
    </div>
  </div>;
}

export function AgentFeed({feed, stage, runId, onPause, onCancel, onRecover, busy, visible = true}: {feed: FeedRun; stage: StageId; runId: string; onPause?: () => void; onCancel?: () => void; onRecover?: () => void; busy?: boolean; visible?: boolean}) {
  const active = ['queued', 'running'].includes(feed.status);
  const elapsed = feed.elapsedSeconds == null
    ? duration(feed.created_at, active ? null : feed.updated_at)
    : formatDuration(feed.elapsedSeconds + (active ? Math.max(0, Date.now() - Date.parse(feed.updated_at)) / 1000 : 0));
  const paused = isPaused(feed);
  const interrupted = ['interrupted', 'result_unknown'].includes(feed.status);
  const awaiting = interrupted && ['RESULT_UNKNOWN', 'CANCEL_UNCONFIRMED'].includes(feed.code || '');
  const displayStatus = paused ? 'paused' : awaiting ? 'result_unknown' : feed.status;
  const canStop = interrupted || (active && !feed.cancel_requested);
  const [output, setOutput] = useState<Record<string, string>>({});
  useEffect(() => {
    setOutput({});
    if (!active || !visible || typeof EventSource === 'undefined') return;
    const url = `/api/v1/pipeline/${stage}/runs/${encodeURIComponent(runId)}/output`;
    let stream: EventSource, retry = 0;
    let disposed = false;
    const connect = () => {
      stream = new EventSource(url);
      stream.onmessage = event => {
        try { setOutput(JSON.parse(event.data)); } catch { /* The next snapshot replaces it. */ }
      };
      stream.onerror = () => {
        if (!disposed && stream.readyState === EventSource.CLOSED) {
          retry = window.setTimeout(connect, 4000);
        }
      };
    };
    connect();
    return () => { disposed = true; clearTimeout(retry); stream.close(); };
  }, [active, stage, runId, visible]);
  const [confirmStop, setConfirmStop] = useState(false);
  useEffect(() => { if (!confirmStop) return; const t = setTimeout(() => setConfirmStop(false), 4000); return () => clearTimeout(t); }, [confirmStop]);
  const [, tick] = useState(0);
  const [toggled, setToggled] = useState<Record<string, boolean>>({});
  const [expanded, setExpanded] = useState(active);
  const [all, setAll] = useState(false);
  useEffect(() => { if (!active || !visible) return; const t = setInterval(() => tick(v => v + 1), 1000); return () => clearInterval(t); }, [active, visible]);
  useEffect(() => setExpanded(active || paused), [active, paused]);
  const ordered = [...feed.steps].sort((a, b) => Date.parse(a.started || feed.created_at) - Date.parse(b.started || feed.created_at));
  const running = ordered.filter(s => s.status === 'running');
  const shown = all ? ordered : ordered.filter((s, i) => s.status !== 'completed' || i >= ordered.length - 6);
  const hidden = ordered.length - shown.length;
  const phase = feed.milestones[feed.currentMilestone]?.[0];
  const headline = active
    ? running.length ? `${running.map(s => s.agent).filter((v, i, a) => a.indexOf(v) === i).slice(0, 3).join('、')}${running.length > 1 ? ` 等 ${running.length} 项任务` : ''}正在工作` : feed.status === 'queued' ? '任务排队中，即将开始' : `正在${phase || '处理'}`
    : paused ? '已暂停 · 已完成的结果都已保存' : feed.status === 'completed' ? '执行已完成' : feed.status === 'cancelled' ? '已取消' : feed.status === 'failed' ? '执行中断' : '等待确认结果';
  return <section className={'ap-feed' + (active ? ' live' : '')} aria-label="智能体执行过程">
    <header className="ap-feed-head">
      <button type="button" className="ap-feed-toggle" aria-expanded={expanded} onClick={() => setExpanded(v => !v)}>
        <span className={'ap-dot ' + displayStatus} aria-hidden="true"/>
        <strong>{headline}</strong>
        <span className="ap-feed-meta">用时 {elapsed}</span>
        <span className="ap-chevron" aria-hidden="true">›</span>
      </button>
      {active && onPause && !feed.cancel_requested && <button type="button" className="ap-ghost" disabled={busy} onClick={onPause}>‖ 暂停</button>}
      {!feed.cancel_requested && feed.recoverable && (interrupted || feed.status === 'failed') && onRecover && <button type="button" className={paused ? 'ap-primary' : 'ap-ghost'} disabled={busy} onClick={onRecover}>▶ 继续</button>}
      {canStop && onCancel && (confirmStop
        ? <button type="button" className="ap-danger" disabled={busy} onClick={() => { setConfirmStop(false); onCancel(); }}>确认终止</button>
        : <button type="button" className="ap-text" disabled={busy} title="终止后本次执行结束，无法继续" onClick={() => setConfirmStop(true)}>{feed.cancel_requested ? '重试终止' : '终止'}</button>)}
    </header>
    <RunProgress feed={feed} status={displayStatus}/>
    {expanded && <>
      {hidden > 0 && <button type="button" className="ap-more" onClick={() => setAll(true)}>显示更早的 {hidden} 项</button>}
      <ol className="ap-steps">{shown.map(s => <Step key={s.key} step={s} active={active} paused={paused} output={output[s.key]}
        open={toggled[s.key] ?? (active && s.status === 'running')}
        onToggle={() => setToggled(o => ({...o, [s.key]: !(o[s.key] ?? (active && s.status === 'running'))}))}/>)}</ol>
      {!ordered.length && active && <p className="ap-thought-text ap-waiting">正在准备任务<i className="ap-caret" aria-hidden="true"/></p>}
      {feed.logs.length > 0 && <details className="ap-log"><summary>执行日志</summary><ol>{feed.logs.slice().reverse().map((l, i) => <li key={i}><time>{new Date(l.at).toLocaleTimeString('zh-CN', {hour12: false})}</time><span><b>{l.title}</b>{l.detail && <p>{l.detail}</p>}</span></li>)}</ol></details>}
    </>}
    {feed.error && feed.status !== 'completed' && !paused && <p className="ap-error">{feed.error}</p>}
  </section>;
}
