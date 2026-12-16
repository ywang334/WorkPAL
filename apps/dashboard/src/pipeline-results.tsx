import React, {useEffect, useState} from 'react';
import type {Schema} from './workpal-api';
import {RequirementsDocument} from './requirements-document';
import {RequirementsFeedback} from './requirements-feedback';
import {HardwareWorkbookView} from './hardware-workbook';
import {SoftwareProjectView} from './software-project-view';

export type Download = {label: string; url: string; primary?: boolean};
export type ResultHead = {title: string; text: string; tone: 'ok' | 'warn'; downloads: Download[]};

function Tabs({items, value, onChange}: {items: [string, string][]; value: string; onChange: (v: string) => void}) {
  return <nav className="ap-tabs" role="tablist">{items.map(([key, label]) =>
    <button key={key} type="button" role="tab" aria-selected={value === key} onClick={() => onChange(key)}>{label}</button>)}</nav>;
}
function Table({columns, rows}: {columns: string[]; rows: React.ReactNode[][]}) {
  return <div className="ap-table"><table><thead><tr>{columns.map((c, i) => <th key={i}>{c}</th>)}</tr></thead>
    <tbody>{rows.map((r, i) => <tr key={i}>{r.map((v, j) => <td key={j}>{v}</td>)}</tr>)}</tbody></table></div>;
}
function Item({title, badge, children}: {title: React.ReactNode; badge?: string; children?: React.ReactNode}) {
  return <article className="ap-item"><h4>{title}{badge && <span className="ap-badge">{badge}</span>}</h4>{children}</article>;
}
const severity: Record<string, string> = {critical: '严重', major: '主要', minor: '一般', info: '提示'};

/* ---------- 控制需求分析 ---------- */
const verdicts: Record<string, string> = {pass: '测控需求已完成', pass_with_open_items: '测控需求已完成 · 有改进建议', fail: '测控需求待补充'};
export function requirementsHead(v: Schema['CardVersion']): ResultHead {
  const r = v.result;
  return {title: verdicts[r.audit.verdict] || '测控需求已生成', text: r.audit.summary, tone: r.audit.verdict === 'fail' ? 'warn' : 'ok',
    downloads: [{label: '下载测控需求（Word）', url: v.artifact.download_url, primary: true}]};
}
export function RequirementsResult({version, sources, blocked, onRun}: {version: Schema['CardVersion']; sources: Schema['CardSourceInfo'][]; blocked: boolean; onRun: (r: Schema['CardRun']) => void}) {
  const r = version.result;
  const open = r.issues.filter(i => ['open', 'unresolved'].includes(i.status));
  const [tab, setTab] = useState('doc'), [refine, setRefine] = useState(false);
  useEffect(() => { setTab('doc'); setRefine(false); }, [version.version_id]);
  return <>
    <Tabs value={tab} onChange={setTab} items={[['doc', '需求说明'], ['issues', `待处理问题${open.length ? ' ' + open.length : ''}`]]}/>
    {r.document ? <div hidden={tab !== 'doc'}>
      <RequirementsDocument key={version.version_id} result={r}/>
    </div> : tab === 'doc' && <p className="ap-muted">请下载 Word 查看完整测控需求。</p>}
    {tab === 'issues' && (refine
      ? <><button type="button" className="ap-link" onClick={() => setRefine(false)}>← 返回问题列表</button>
          <RequirementsFeedback version={version} sources={sources} blocked={blocked} onRun={run => { setRefine(false); onRun(run); }}/></>
      : <>{open.length > 0 && <div className="ap-inline-action"><span>补充信息后，智能体会针对这些问题重新完善需求。</span><button type="button" className="of-primary" onClick={() => setRefine(true)}>补充信息并完善</button></div>}
          {open.map(i => <Item key={i.id} title={i.description} badge={severity[i.severity]}><p>需要：{i.required_material}</p></Item>)}
          {!open.length && <p className="ap-muted">没有待处理的问题。</p>}</>)}
  </>;
}

/* ---------- 控制策略设计 ---------- */
export function strategyHead(v: Schema['StrategyVersion']): ResultHead {
  const r = v.result;
  const draft = r.delivery_state === 'draft';
  return {title: draft ? '控制策略方案 · 有待确认事项' : '控制策略方案已完成',
    text: 'document' in r ? r.document.summary : r.design.summary, tone: draft ? 'warn' : 'ok',
    downloads: [{label: '下载控制策略方案（Word）', url: v.artifact.download_url, primary: true}]};
}
const decisionStatus: Record<string, string> = {derived_design: '方案推导', candidate: '候选方案', input_conflict: '输入冲突', input_required: '需补充输入'};
export function StrategyResult({version}: {version: Schema['StrategyVersion']}) {
  const [tab, setTab] = useState('body'), [chapter, setChapter] = useState('');
  useEffect(() => { setTab('body'); setChapter(''); }, [version.version_id]);
  const r = version.result;
  if (!('document' in r)) return <p className="ap-muted">请下载 Word 查看完整方案。</p>;
  const doc = r.document;
  const current = doc.sections.find(s => s.key === chapter) || doc.sections[0];
  const base = `/api/v1/strategy/tasks/${version.task_id}/versions/${version.version_id}/diagrams/`;
  const decisions = doc.decision_register?.length
    ? doc.decision_register.map(d => ({id: d.id, title: d.title, status: d.status, text: d.resolution}))
    : doc.sections.flatMap(s => s.decisions.map((d, i) => ({id: `${s.key}-${i}`, title: d.title, status: d.status, text: d.proposal})));
  const figures = doc.sections.flatMap(s => s.diagrams.map((d, i) => ({key: s.key + '-' + (i + 1), title: d.title, scope: d.scope})));
  return <>
    <Tabs value={tab} onChange={setTab} items={[['body', '方案正文'], ...(figures.length ? [['figures', `逻辑图 ${figures.length}`] as [string, string]] : []), ['decisions', `待确认 ${decisions.length + r.checks.length}`]]}/>
    {tab === 'body' && <div className="ap-doc"><nav>{doc.sections.map((s, i) => <button type="button" key={s.key} aria-current={s.key === current?.key} onClick={() => setChapter(s.key)}>{i + 1}. {s.title}</button>)}</nav>
      <article>{current && <><h3>{current.title}</h3>{current.blocks.map((b, i) => <section key={i}>
        {b.heading && <h4>{b.heading}</h4>}{b.text && <p className="ap-prose">{b.text}</p>}
        {b.kind === 'table' && <Table columns={b.columns} rows={b.rows}/>}</section>)}</>}</article></div>}
    {tab === 'figures' && figures.map(f => <Item key={f.key} title={f.title}><p>{f.scope}</p><div className="ap-figure"><img src={base + 'diagram-' + f.key} alt={f.title}/></div></Item>)}
    {tab === 'decisions' && <>{decisions.map(d => <Item key={d.id} title={d.title} badge={decisionStatus[d.status]}><p>{d.text}</p></Item>)}
      {r.checks.map(c => <Item key={c.id} title={c.description} badge={severity[c.severity]}><p>{c.next_action}</p></Item>)}
      {!decisions.length && !r.checks.length && <p className="ap-muted">没有待确认事项。</p>}</>}
  </>;
}

/* ---------- 物理接口与硬件设计 ---------- */
export function hardwareHead(v: Schema['HardwareVersion']): ResultHead {
  const r = v.result;
  const warn = r.workbook ? r.workbook.review.verdict !== 'pass' : r.delivery_state === 'draft';
  return {title: warn ? '硬件设计 · 有待确认事项' : '物理接口与硬件设计已完成', text: r.decision.summary, tone: warn ? 'warn' : 'ok',
    downloads: v.artifacts.filter(a => ['io', 'configuration'].includes(a.key)).map(a => ({label: a.key === 'io' ? '下载硬件设计工作簿（Excel）' : '下载硬件配置图（PDF）', url: a.download_url, primary: a.key === 'io'}))};
}
export function HardwareResult({version}: {version: Schema['HardwareVersion']}) {
  const r = version.result;
  if (r.workbook) return <div className="ap-embedded"><HardwareWorkbookView key={version.version_id} workbook={r.workbook} input={r.input}/></div>;
  return <p className="ap-muted">请下载 Excel 查看完整硬件设计。</p>;
}

/* ---------- 测控系统详细设计 ---------- */
const detailLabels: Record<string, string> = {responded: '已响应', conditional: '附条件响应', unresponded: '未响应', not_applicable: '不适用'};
export function detailHead(v: Schema['DetailVersion']): ResultHead {
  const r = v.result;
  const names: Record<string, string> = {word: '下载详细设计方案（Word）', trace: '下载需求追溯矩阵（Excel）'};
  return {title: r.delivery_state === 'draft' ? '详细设计 · 有待确认事项' : '测控系统详细设计已完成', text: r.integration.summary,
    tone: r.delivery_state === 'draft' ? 'warn' : 'ok',
    downloads: v.artifacts.filter(a => names[a.key]).map(a => ({label: names[a.key], url: a.download_url, primary: a.key === 'word'}))};
}
export function DetailResult({version}: {version: Schema['DetailVersion']}) {
  const r = version.result;
  const [tab, setTab] = useState(r.document ? 'design' : 'cases'), [query, setQuery] = useState(''), [onlyOpen, setOnlyOpen] = useState(false);
  const [chapter, setChapter] = useState('');
  useEffect(() => { setTab(version.result.document ? 'design' : 'cases'); setQuery(''); setChapter(''); }, [version.version_id]);
  const chapters = Object.entries(r.document?.chapters ?? {});
  const chapterIndex = Math.max(0, chapters.findIndex(([title]) => title === chapter));
  const current = chapters[chapterIndex];
  const q = query.toLowerCase();
  const cases = r.cases.filter(c => !q || `${c.id} ${c.title} ${c.entry} ${c.logic}`.toLowerCase().includes(q));
  const trace = r.trace.filter(t => (!onlyOpen || t.status !== 'responded') && (!q || `${t.requirement_id} ${t.title}`.toLowerCase().includes(q)));
  return <>
    <Tabs value={tab} onChange={v => { setTab(v); setQuery(''); }} items={[...(r.document ? [['design', '方案正文'] as [string, string]] : []), ['cases', `控制用例 ${r.cases.length}`], ['trace', '需求追溯'], ['issues', `待确认 ${r.checks.length}`]]}/>
    {(tab === 'cases' || tab === 'trace') && <div className="ap-filter"><input type="search" value={query} onChange={e => setQuery(e.target.value)} placeholder="搜索编号或名称"/>
      {tab === 'trace' && <label><input type="checkbox" checked={onlyOpen} onChange={e => setOnlyOpen(e.target.checked)}/>只看未闭合</label>}</div>}
    {tab === 'design' && current && <div className="ap-doc">
      <nav className="ap-detail-nav" aria-label="详细设计章节目录">
        {chapters.map(([title], i) =>
          <button type="button" key={title} aria-current={i === chapterIndex} onClick={() => setChapter(title)}>
            {i + 1}. {title}
          </button>)}
      </nav>
      <article key={current[0]} aria-label="详细设计正文">
        <h3>{chapterIndex + 1}. {current[0]}</h3>
        {current[1].blocks.map((block, i) => <section key={i}>
          <h4>{block.title}</h4>
          {block.text.split('\n').filter(Boolean).map((line, j) => <p className="ap-prose" key={j}>{line}</p>)}
          {!!block.rows?.length && <Table columns={block.columns || []} rows={block.rows}/>}
        </section>)}
      </article>
    </div>}
    {tab === 'cases' && cases.map(c => <details className="ap-fold" key={c.id}><summary><b>{c.id}</b> {c.title}</summary>
      <dl>{([['进入条件', c.entry], ['控制逻辑', c.logic], ['控制输出', c.outputs], ['退出条件', c.exit], ['恢复与复归', c.recovery]] as const).map(([k, v]) => <React.Fragment key={k}><dt>{k}</dt><dd>{v || '—'}</dd></React.Fragment>)}</dl></details>)}
    {tab === 'trace' && <Table columns={['需求', '实现用例', '响应']} rows={trace.map(t => [<><b>{t.requirement_id}</b><p>{t.title}</p></>, t.case_ids.join('、') || t.design_refs.join('、') || '—', <>{detailLabels[t.status] || t.status}{t.reason && <p>{t.reason}</p>}</>])}/>}
    {tab === 'issues' && <>{r.checks.map((c, i) => <Item key={c.id + i} title={c.description} badge={severity[c.severity]}><p>{c.next_action}</p></Item>)}{!r.checks.length && <p className="ap-muted">没有待确认事项。</p>}</>}
  </>;
}

/* ---------- 控制软件编码 ---------- */
const traceLabels: Record<string, string> = {implemented: '已实现', partial: '部分实现', review_open: '审查待处理', blocked: '受阻', index_only: '仅有索引', unimplemented: '未实现', partial_core_only: '核心已定位', located_unverified: '待验证'};
export function softwareHead(v: Schema['SoftwareVersion']): ResultHead {
  const r = v.result;
  const names: Record<string, string> = {source: '下载源代码（ZIP）', handoff: '下载交付说明（Word）', interfaces: '下载接口清单（Excel）', review: '下载审查记录'};
  const warn = r.delivery_state === 'draft' || r.review.verdict !== 'pass';
  return {title: warn ? '控制软件源码 · 有待处理意见' : '控制软件编码已完成', text: `已生成 ${Object.keys(r.files).length} 个源码文件，审查意见 ${r.findings.length} 条。`,
    tone: warn ? 'warn' : 'ok', downloads: v.artifacts.filter(a => names[a.key]).map(a => ({label: names[a.key], url: a.download_url, primary: a.key === 'source'}))};
}
export function SoftwareResult({version}: {version: Schema['SoftwareVersion']}) {
  const r = version.result;
  const [tab, setTab] = useState('code');
  useEffect(() => { setTab('code'); }, [version.version_id]);
  return <>
    <Tabs value={tab} onChange={setTab} items={[['code', '项目文件'], ['review', `审查意见 ${r.findings.length}`], ['trace', '设计追溯']]}/>
    <div hidden={tab !== 'code'}><SoftwareProjectView key={version.version_id} version={version}/></div>
    {tab === 'review' && <>{r.findings.map((f, i) => <Item key={f.id + i} title={f.description} badge={severity[f.severity] || f.severity}>{f.path && <code>{f.path}:{f.line_start}</code>}<p>{f.suggestion}</p></Item>)}{!r.findings.length && <p className="ap-muted">没有审查意见。</p>}</>}
    {tab === 'trace' && <Table columns={['设计条目', '实现文件', '状态']} rows={r.trace.map(t => [String(t.design_id), Array.isArray(t.paths) ? t.paths.join('、') : '', traceLabels[String(t.status)] || String(t.status)])}/>}
  </>;
}
