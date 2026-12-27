import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { ApiError, newRequestId, request, type TreeEntry, type Workspace } from './api/client';
import { fileInResearchScope } from './researchScope';
import { t, useUiLocale } from './uiLocale';
import './topic-navigation.css';

type Rule = 'top1' | 'top2' | 'conditional';
interface BuildProgress {
  stage: 'reading' | 'grouping' | 'naming' | 'assigning' | 'publishing'; percent: number;
  processed_documents: number; total_documents: number; completed_groups: number; total_groups: number;
  model?: string | null;
  stage_seconds?: number; topic_count?: number;
}
interface Topic {
  id: string; index: number; label: string; label_source: 'model' | 'keywords'; description: string; keywords: string[];
}
interface Group { id: string; label: string; description: string; topic_ids: string[]; label_source: 'model' | 'keywords' }
interface TopicDocument {
  file_id: string; source_id: string; relative_path: string; content_hash: string;
  source_name?: string;
  title: string; headings: string[]; excerpt: string; scores: number[];
  memberships: Record<Rule, string[]>; evidence: Record<string, string[]>;
  assignment?: { source: 'model'; topic_id: string; quote: string; reason: string } | { source: 'manual'; topic_id: string };
}
interface Navigation {
  status: 'not_built' | 'stale' | 'ready'; eligible_documents: number;
  stale_reason?: string; fingerprint?: string;
  documents: TopicDocument[]; topics: Topic[]; warnings?: string[]; notices?: string[];
  hierarchy?: Group[]; recommendations?: Record<string, number>;
  selection?: { method?: string };
  naming?: { status: 'ready' | 'fallback' | 'disabled' | 'not_needed'; model?: string; calls: number };
  assignment?: { status: 'ready' | 'partial' | 'not_needed'; remaining: number };
  review?: { file_id: string; status: 'ready' | 'partial'; assigned: boolean };
  progress?: BuildProgress | null;
}
type Correction = { topic_id: string; content_hash: string; source_id: string };

const icons = {
  folder: <path d="M3 7V5a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V7Z" />,
  chevron: <path d="m9 6 6 6-6 6" />,
  down: <path d="m7 10 5 5 5-5" />,
  file: <><path d="M14 3H6a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8Z" /><path d="M14 3v5h5M9 13h6M9 17h4" /></>,
  collection: <><path d="M8 7h12v14H8zM4 17V3h12M12 11h4M12 15h4" /></>,
  refresh: <path d="M20 10a8 8 0 1 0-1 7M20 4v6h-6" />,
  collapse: <path d="m8 7 4-4 4 4M8 17l4 4 4-4M4 12h16" />,
  edit: <path d="m15 4 5 5M4 20l5-1L21 7l-5-5L4 14Z" />,
  info: <><circle cx="12" cy="12" r="9" /><path d="M12 11v6M12 7h.01" /></>,
  warning: <><circle cx="12" cy="12" r="8.5" /><path d="M12 7.5v5" /><circle cx="12" cy="16" r=".7" fill="currentColor" stroke="none" /></>,
  close: <path d="m6 6 12 12M6 18 18 6" />,
  check: <path d="m5 12 4 4L19 6" />,
};
function Icon({ name, className = '' }: { name: keyof typeof icons; className?: string }) {
  return <svg className={`topic-icon ${className}`} viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{icons[name]}</svg>;
}

function readableName(value: unknown): value is string {
  if (typeof value !== 'string' || !value.trim() || /[\ufffd\ue000-\uf8ff\u007f-\u009f]|\\u[\da-f]{4}/i.test(value)) return false;
  return !Array.from(value).some(char => char.length === 1 && /[\ud800-\udfff]/.test(char));
}

function topicError(error: unknown): string {
  if (error instanceof ApiError && error.code === 'CAPACITY_EXCEEDED') {
    return t('主题范围过大，请选择更小的资料范围后重试。');
  }
  return error instanceof Error ? error.message : String(error);
}

export function TopicNavigation({ sourceId, modelId, workspace, entries, admittedFileIds, onPreview }: {
  sourceId: string; entries: TreeEntry[]; admittedFileIds: Set<string>; onPreview: (entry: TreeEntry) => void;
  modelId?: string | null; workspace?: Workspace | null;
}) {
  const locale = useUiLocale();
  const directories = useMemo(() => entries.filter(e => e.type === 'directory' && e.relative_path && !e.relative_path.includes('/')), [entries]);
  const [scope, setScope] = useState('');
  const paths = useMemo(() => scope ? [scope] : [], [scope]);
  const [scopeOpen, setScopeOpen] = useState(false);
  const scopeHost = useRef<HTMLDivElement>(null);
  const scopeTrigger = useRef<HTMLButtonElement>(null);
  const scopeMenuId = useId();
  const scopeName = scope || t('全部资料');
  const [data, setData] = useState<Navigation | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [buildModel, setBuildModel] = useState<string | null>(null);
  const [progress, setProgress] = useState<BuildProgress | null>(null);
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [limit, setLimit] = useState(20);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const [explained, setExplained] = useState<string | null>(null);
  const [previewed, setPreviewed] = useState<string | null>(null);
  const sequence = useRef(0);
  const storageKey = `lychee.topic-labels.${sourceId}`;
  const [names, setNames] = useState<Record<string, string>>(() => {
    try {
      const stored: unknown = JSON.parse(localStorage.getItem(storageKey) ?? '{}');
      return stored && typeof stored === 'object' && !Array.isArray(stored)
        ? Object.fromEntries(Object.entries(stored).filter(([, value]) => readableName(value))) : {};
    } catch { return {}; }
  });
  const label = (topic: Topic) => names[topic.id] || topic.label;
  const route = `/human/sources/${sourceId}/topics`;
  const params = useMemo(() => new URLSearchParams(paths.map(p => ['paths', p])).toString(), [paths]);
  const mounted = useRef(false);
  const currentRoute = useRef({ route, params });
  currentRoute.current = { route, params };
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    if (!scopeOpen) return;
    const dismiss = (event: PointerEvent) => {
      if (event.target instanceof Node && !scopeHost.current?.contains(event.target)) setScopeOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault(); event.stopPropagation();
        setScopeOpen(false); scopeTrigger.current?.focus();
      }
    };
    document.addEventListener('pointerdown', dismiss);
    document.addEventListener('keydown', escape, true);
    return () => {
      document.removeEventListener('pointerdown', dismiss);
      document.removeEventListener('keydown', escape, true);
    };
  }, [scopeOpen]);
  const correctionKey = data?.fingerprint ? `lychee.topic-assignments.${sourceId}.${data.fingerprint}` : '';
  const [correctionState, setCorrectionState] = useState<{ key: string; values: Record<string, Correction> }>({ key: '', values: {} });
  useEffect(() => {
    let values: Record<string, Correction> = {};
    if (correctionKey) {
      try {
        const stored: unknown = JSON.parse(localStorage.getItem(correctionKey) ?? '{}');
        if (stored && typeof stored === 'object' && !Array.isArray(stored)) values = stored as Record<string, Correction>;
      } catch { /* Invalid or unavailable local storage is treated as no corrections. */ }
    }
    setCorrectionState({ key: correctionKey, values });
  }, [correctionKey]);
  const corrections = useMemo(() => correctionState.key === correctionKey ? correctionState.values : {}, [correctionState, correctionKey]);
  const displayDocuments = useMemo(() => (data?.documents ?? []).map(doc => {
    const correction = corrections[doc.file_id];
    if (!correction || typeof correction !== 'object' || correction.content_hash !== doc.content_hash || correction.source_id !== doc.source_id ||
      !data?.topics.some(topic => topic.id === correction.topic_id)) return doc;
    return { ...doc, memberships: { top1: [correction.topic_id], top2: [correction.topic_id], conditional: [correction.topic_id] },
      assignment: { source: 'manual' as const, topic_id: correction.topic_id } };
  }), [data, corrections]);
  const groups = useMemo(() => {
    const visible = new Set(displayDocuments.flatMap(doc => doc.memberships.top1));
    const topics = (data?.topics ?? []).filter(topic => visible.has(topic.id));
    const grouped = (data?.hierarchy ?? []).map(group => ({ ...group, children: topics.filter(topic =>
      group.topic_ids.includes(topic.id)) })).filter(group => group.children.length);
    const known = new Set(grouped.flatMap(group => group.children.map(topic => topic.id)));
    const remaining = topics.filter(topic => !known.has(topic.id));
    return remaining.length ? [...grouped, { id: 'automatic', label: t('自动主题'), description: '', children: remaining }] : grouped;
  }, [data, displayDocuments, locale]);

  useEffect(() => {
    const controller = new AbortController();
    const id = ++sequence.current;
    setData(null); setError(null); setLoading(true); setSelected(null); setEditing(false); setExplained(null); setExpanded(new Set());
    void request<Navigation>(`${route}?${params}`, {}, controller.signal).then(next => {
      if (id === sequence.current) {
        setData(next);
      }
    }).catch((err: unknown) => {
      if (!controller.signal.aborted && id === sequence.current) setError(topicError(err));
    }).finally(() => { if (id === sequence.current) setLoading(false); });
    return () => { sequence.current++; controller.abort(); };
  }, [route, params]);

  useEffect(() => {
    if (!busy) return;
    const controller = new AbortController();
    const id = sequence.current;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const next = await request<{ progress: BuildProgress | null }>(
          `${route}?${params ? `${params}&` : ''}progress_only=true`, {}, controller.signal);
        if (!controller.signal.aborted && id === sequence.current && next.progress) setProgress(next.progress);
      } catch { /* The build request remains authoritative if a progress check fails. */ }
      if (!controller.signal.aborted) timer = setTimeout(() => void poll(), 2000);
    };
    timer = setTimeout(() => void poll(), 500);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [busy, route, params]);

  const build = async (continueAssignment = false, reviewFileId?: string) => {
    if (loading || busy) return;
    setScopeOpen(false);
    const id = ++sequence.current;
    setBusy(true); setError(null);
    setProgress(null);
    setBuildModel(modelId ?? null);
    try {
      const next = await request<Navigation>(route, { method: 'POST', body: JSON.stringify({
        request_id: newRequestId(), paths, topics: null,
        granularity: 'balanced', naming: true,
        ...(modelId ? { model_id: modelId } : {}),
        ...(continueAssignment ? { continue_assignment: true } : {}),
        ...(reviewFileId ? { review_file_id: reviewFileId } : {}),
      }) });
      if (id === sequence.current) {
        setData(next); setLimit(20);
        if (reviewFileId && next.review?.assigned) {
          const values = { ...corrections }; delete values[reviewFileId];
          setCorrectionState({ key: correctionKey, values });
          try { localStorage.setItem(correctionKey, JSON.stringify(values)); } catch { /* Keep the change for this visit. */ }
          const topicId = next.documents.find(doc => doc.file_id === reviewFileId)?.memberships.top1[0];
          const parent = next.hierarchy?.find(group => topicId && group.topic_ids.includes(topicId));
          setSelected(topicId ?? '@all'); setExpanded(parent ? new Set([parent.id]) : new Set());
          setExplained(reviewFileId);
        } else if (reviewFileId) {
          setError(t('模型暂时无法判断，已保留原来的归类。'));
        } else { setSelected(null); setExplained(null); setExpanded(new Set()); }
      }
      else if (mounted.current) {
        // A scope refresh may have read the cache before this build finished.
        // Read the current scope again; never publish the superseded build directly.
        const refreshId = ++sequence.current;
        const current = currentRoute.current;
        const latest = await request<Navigation>(`${current.route}?${current.params}`);
        if (mounted.current && refreshId === sequence.current) setData(latest);
      }
    } catch (err: unknown) { if (id === sequence.current) setError(topicError(err)); }
    finally { setBusy(false); setProgress(null); }
  };
  const active = data?.topics.find(topic => topic.id === selected);
  const count = (ids: string[]) => displayDocuments.filter(doc => doc.memberships.top1.some(id => ids.includes(id))).length;
  const visibleTopics = groups.reduce((total, group) => total + group.children.length, 0);
  const unclassified = displayDocuments.filter(doc => !doc.memberships.top1.length).length;
  const multipleSources = new Set(displayDocuments.map(doc => doc.source_id)).size > 1;
  const filtered = displayDocuments.filter(doc => selected === '@all' ||
    (selected === '@unclassified' ? !doc.memberships.top1.length : selected && doc.memberships.top1.includes(selected)))
    .sort((a, b) => active
      ? Number(b.assignment?.source === 'manual') - Number(a.assignment?.source === 'manual') || (b.scores[active.index] ?? 0) - (a.scores[active.index] ?? 0)
      : a.title.localeCompare(b.title, 'zh-CN'));
  const toggle = (id: string) => { setSelected(current => current === id ? null : id); setLimit(20); setEditing(false); setExplained(null); };
  const toggleGroup = (id: string) => setExpanded(current => {
    const next = new Set(current); if (next.has(id)) next.delete(id); else next.add(id); return next;
  });
  const correct = (doc: TopicDocument, topicId: string) => {
    if (!correctionKey || !data?.topics.some(topic => topic.id === topicId)) return;
    const values = { ...corrections, [doc.file_id]: { topic_id: topicId, content_hash: doc.content_hash, source_id: doc.source_id } };
    setCorrectionState({ key: correctionKey, values });
    try { localStorage.setItem(correctionKey, JSON.stringify(values)); } catch { /* Keep the correction for this visit. */ }
    const parent = data.hierarchy?.find(group => group.topic_ids.includes(topicId));
    if (parent) setExpanded(current => new Set([...current, parent.id]));
    setSelected(topicId); setLimit(20);
  };
  const restore = (doc: TopicDocument) => {
    const values = { ...corrections }; delete values[doc.file_id];
    setCorrectionState({ key: correctionKey, values });
    try { localStorage.setItem(correctionKey, JSON.stringify(values)); } catch { /* Keep the change for this visit. */ }
    setSelected('@all'); setLimit(20);
  };

  const documents = (topic?: Topic) => <>
    <ul className="topic-documents" aria-label={t('主题文章')}>
      {filtered.slice(0, limit).map(doc => <li key={doc.file_id}>
        <div className={`topic-document-row ${previewed === doc.file_id ? 'is-current' : ''}`}>
          <button className="topic-document-open" type="button" aria-label={doc.title} title={`${doc.title}\n${doc.source_name ? `${doc.source_name}: ` : ''}${doc.relative_path}`}
            aria-current={previewed === doc.file_id ? true : undefined}
            onClick={() => { setPreviewed(doc.file_id); onPreview({ type: 'file', ...doc, status: 'valid' }); }}>
            <Icon name="file" /><span className="topic-document-name"><span className="topic-document-title">{doc.title}</span>
              {multipleSources && doc.source_name ? <small className="topic-document-source">{doc.source_name}</small> : null}</span>
            {fileInResearchScope(workspace, doc, sourceId) === false ? <span className="topic-outside">{t('范围外')}</span> : null}
            {admittedFileIds.has(doc.file_id) ? <span className="topic-admitted" title={t('已在工作区')}><Icon name="check" /></span> : null}
          </button>
          <button className={`topic-icon-button topic-clue-button ${explained === doc.file_id ? 'is-active' : ''}`} type="button"
            title={t('归类线索')} aria-label={t('查看「{0}」的归类依据', [doc.title])} aria-expanded={explained === doc.file_id}
            aria-controls={`topic-clues-${doc.file_id}`} onClick={() => setExplained(current => current === doc.file_id ? null : doc.file_id)}><Icon name="info" /></button>
        </div>
        {explained === doc.file_id ? <div className="topic-explanation" id={`topic-clues-${doc.file_id}`}>
          <strong className="topic-clue-heading">{t('归类线索')}</strong><p>{doc.excerpt}</p>
          {(topic ? [topic] : data?.topics.filter(item => doc.memberships.top1.includes(item.id)) ?? []).map(item => <div className="topic-evidence" key={item.id}>
            <strong>{label(item)}</strong>{doc.assignment?.topic_id === item.id && doc.assignment.source === 'model' ? <>
              <span>{t('模型根据原文建议归类，请核对。')}</span>
              <p>{doc.assignment.reason}</p><p>{t('原文：{0}', [doc.assignment.quote])}</p>
            </> : doc.assignment?.topic_id === item.id && doc.assignment.source === 'manual' ? <>
              <span>{t('已在此浏览器调整归类。')}</span>
            </> : <><span>{t('主题权重 {0}（非概率）', [(doc.scores[item.index] ?? 0).toFixed(3)])}</span>
              <div className="topic-keywords">{doc.evidence[item.id]?.map(word => <span key={word}>{word}</span>)}</div></>}
          </div>)}
          {correctionKey && data?.topics.length ? <div className="topic-correction">
            <label>{t('调整归类')}<select aria-label={t('调整「{0}」的归类', [doc.title])} value={doc.memberships.top1[0] ?? ''}
              onChange={event => correct(doc, event.target.value)}>
              <option value="">{t('选择主题')}</option>
              {data.topics.map(item => <option key={item.id} value={item.id}>{label(item)}</option>)}
            </select></label>
            {doc.assignment?.source === 'manual' ? <button type="button" onClick={() => restore(doc)}>{t('恢复自动归类')}</button> : null}
          </div> : null}<small className="topic-source-path">{doc.relative_path}</small>
          {data?.naming?.status === 'ready' || data?.naming?.status === 'not_needed' ? <button
            className="topic-review" type="button" disabled={busy || loading}
            onClick={() => void build(false, doc.file_id)}>{t('模型重新判断这篇文章')}</button> : null}
        </div> : null}
      </li>)}
    </ul>
    {filtered.length > limit ? <button className="topic-load-more" type="button" onClick={() => setLimit(n => n + 20)}>
      {t('再显示 {0} 篇', [Math.min(20, filtered.length - limit)])}<Icon name="down" /></button> : null}
  </>;

  const topicFolder = (topic: Topic) => <div className="topic-folder" key={topic.id}>
    <div className={`topic-folder-row ${selected === topic.id ? 'is-expanded' : ''}`}>
      <button className="topic-row" type="button" aria-expanded={selected === topic.id} aria-controls={`topic-branch-${topic.id}`}
        title={`${t('二级主题')} · ${topic.description || label(topic)}`} onClick={() => toggle(topic.id)}>
        <Icon name="chevron" className="topic-chevron" /><Icon name="folder" /><strong>{label(topic)}</strong><span className="topic-count">{count([topic.id])}</span>
      </button>
      {selected === topic.id ? <button className="topic-icon-button topic-rename" type="button" title={t('重命名主题')} aria-label={t('重命名主题')}
        onClick={() => { setDraft(label(topic)); setEditing(open => !open); }}><Icon name="edit" /></button> : null}
    </div>
    {selected === topic.id ? <div className="topic-branch" id={`topic-branch-${topic.id}`}>
      {editing ? <form className="topic-rename-form" onSubmit={event => {
        event.preventDefault(); if (!readableName(draft)) return;
        const updated = { ...names, [topic.id]: draft.trim() }; setNames(updated);
        try { localStorage.setItem(storageKey, JSON.stringify(updated)); } catch { /* Names remain available during this visit. */ }
        setEditing(false);
      }}><input aria-label={t('主题名称')} aria-invalid={!readableName(draft)} value={draft} maxLength={60} onChange={event => setDraft(event.target.value)} autoFocus
          onKeyDown={event => { if (event.key === 'Escape') setEditing(false); }} />
        <button type="submit" disabled={!readableName(draft)}>{t('保存')}</button><small>{t('名称保存在本浏览器中。')}</small></form> : null}
      <div className="topic-branch-intro">{topic.description ? <p>{topic.description}</p> : null}
        <div className="topic-keywords">{topic.keywords.slice(0, 4).map(word => <span key={word}>{word}</span>)}</div>
      </div>{documents(topic)}
    </div> : null}
  </div>;

  const scopeOption = (value: string, name: string) => <button type="button" role="option" key={value}
    className="topic-scope-option" aria-selected={scope === value} title={name} tabIndex={scope === value ? 0 : -1}
    onClick={() => { setScope(value); setLimit(20); setScopeOpen(false); scopeTrigger.current?.focus(); }}>
    <Icon name={value ? 'folder' : 'collection'} /><span>{name}</span>
    <span className={`scope-checkbox topic-scope-check${scope === value ? ' is-selected' : ''}`} aria-hidden="true">
      {scope === value ? <Icon name="check" /> : null}
    </span>
  </button>;
  const openScope = () => {
    setScopeOpen(true);
    requestAnimationFrame(() => scopeHost.current?.querySelector<HTMLButtonElement>('[role="option"][aria-selected="true"]')?.focus());
  };
  const progressStage = progress ? {
    reading: t('读取文章'), grouping: t('比较主题分组'), naming: progress.topic_count
      ? t('为 {0} 个主题整理名称', [progress.topic_count]) : t('整理目录名称'),
    assigning: t('归类剩余文章'), publishing: t('保存主题目录'),
  }[progress.stage] : t('准备生成');

  return <div className="topic-navigation">
    <div className="topic-toolbar"><span className="topic-toolbar-title">{t('主题浏览')}</span><div className="topic-toolbar-actions">
        {data?.notices?.includes('weak_topic_evidence') ? <details className="topic-quality-tip" onKeyDown={event => {
          if (event.key === 'Escape') { event.currentTarget.open = false; event.currentTarget.querySelector('summary')?.focus(); }
        }}><summary className="topic-icon-button" aria-label={t('查看主题分组提示')} title={t('查看主题分组提示')}><Icon name="warning" /></summary>
          <div className="composer-scope-popover topic-quality-popover" role="note">{t('这批材料的主题词共现较少，分组可能不准确，请结合原文核对。')}</div>
        </details> : null}
        {data?.status === 'ready' ? <button className="topic-icon-button" type="button" aria-label={t('重新生成主题')} title={t('重新生成主题')}
        disabled={busy || loading || !data.eligible_documents} onClick={() => void build()}><Icon name="refresh" className={busy ? 'is-spinning' : ''} /></button> : null}
    </div></div>
    <div className="topic-scope" ref={scopeHost} onBlur={event => {
      if (event.relatedTarget instanceof Node && !event.currentTarget.contains(event.relatedTarget)) setScopeOpen(false);
    }} onKeyDown={event => {
      if (!scopeOpen || !['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const options = Array.from(scopeHost.current?.querySelectorAll<HTMLButtonElement>('[role="option"]') ?? []);
      const index = options.indexOf(document.activeElement as HTMLButtonElement);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1
        : (index + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
      options[next]?.focus();
    }}>
      <button className="composer-scope-trigger topic-scope-trigger" ref={scopeTrigger} type="button" role="combobox"
        aria-label={t('资料范围')} aria-haspopup="dialog" aria-expanded={scopeOpen} aria-controls={scopeMenuId}
        disabled={busy} title={scopeName} onClick={() => scopeOpen ? setScopeOpen(false) : openScope()}
        onKeyDown={event => {
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') { event.preventDefault(); event.stopPropagation(); openScope(); }
        }}>
        <Icon name="collection" /><span className="topic-scope-label"><span>{t('主题范围')}</span><strong>{scopeName}</strong></span>
        <Icon name="down" className="topic-scope-chevron" />
      </button>
      {scopeOpen ? <div className="composer-scope-popover topic-scope-popover" id={scopeMenuId} role="dialog" aria-label={t('选择主题范围')}>
        <div className="composer-scope-heading"><strong>{t('主题范围')}</strong><button className="icon-button" type="button"
          aria-label={t('关闭主题范围选择')} onClick={() => { setScopeOpen(false); scopeTrigger.current?.focus(); }}><Icon name="close" /></button></div>
        <div className="topic-scope-options" role="listbox" aria-label={t('资料范围')}>
          {scopeOption('', t('全部资料'))}
          {directories.length ? <div className="topic-scope-directories" role="group">
            {directories.map(directory => scopeOption(directory.relative_path, directory.relative_path))}
          </div> : null}
        </div>
      </div> : null}
    </div>
    {loading ? <div className="topic-loading" role="status"><span /><span /><span /><span className="visually-hidden">{t('正在加载主题…')}</span></div> : null}
    {busy ? <div className="topic-build-progress" role="status">
      <div><span>{progressStage}</span><span>{t('预计进度 {0}%', [progress?.percent ?? 0])}</span></div>
      <div className="topic-build-track" role="progressbar" aria-label={t('正在整理主题目录')}
        aria-valuemin={0} aria-valuemax={100} aria-valuenow={progress?.percent ?? 0}>
        <span style={{ width: `${progress?.percent ?? 0}%` }} />
      </div>
      <div className="topic-build-meta"><small title={progress?.model || buildModel || undefined}>{progress?.model || buildModel || t('当前模型')}</small>
        {progress ? <small>{progress.stage === 'reading'
          ? t('{0}/{1} 篇文章', [progress.processed_documents, progress.total_documents])
          : progress.stage === 'naming'
            ? t('等待模型返回 · {0} 秒', [progress.stage_seconds ?? 0])
          : progress.stage === 'assigning' ? t('正在核对未归类文章')
          : progress.stage === 'publishing' ? t('正在保存目录结果')
          : progress.total_groups > 1
            ? t('已完成 {0}/{1} 批次', [progress.completed_groups, progress.total_groups])
            : t('正在分析 {0} 篇文章', [progress.processed_documents])}</small> : null}</div>
    </div> : null}
    {error ? <p className="topic-error" role="alert">{error}</p> : null}
    {data && data.status !== 'ready' ? <div className="topic-start"><Icon name="folder" />
      <strong>{data.status === 'stale' ? t('目录需要更新') : t('从文章中发现主题')}</strong>
      <p>{data.status === 'stale' ? t(data.stale_reason === 'invalid_text' ? '目录名称需要更新，请重新生成主题。' : '资料目录已变化，请重新生成主题。') : data.eligible_documents === 0 ? t('此范围没有可生成主题的 Markdown / TXT 文章。') : t('为 {0} 篇文章整理一个可浏览的目录。', [data.eligible_documents])}</p>
      <p>{t('生成时，所选范围的标题和正文片段会发送至当前配置的模型服务。')}</p>
      <button className="topic-generate" disabled={busy || loading || !data.eligible_documents} type="button" onClick={() => void build()}>{busy ? t('正在生成主题…') : t('生成主题目录')}</button>
    </div> : null}
    {!loading && !data && error ? <button className="topic-generate" disabled={busy} type="button" onClick={() => void build()}>{t('生成主题目录')}</button> : null}
    {data?.status === 'ready' ? <>
      {data.selection?.method === 'stratified_sample_projection_v1' ? <p className="topic-notice" role="status">{t('资料较多，目录按抽样建立统一主题，并对全部文章逐批归类。')}</p> : null}
      {data.naming?.status === 'fallback' ? <p className="topic-notice" role="status">{t('模型命名暂不可用，当前显示词汇目录。可重新生成。')}</p> : null}
      {data.assignment?.status === 'partial' && unclassified ? <p className="topic-notice" role="status">{t('有 {0} 篇文章无法自动判断，可查看原文并调整归类。', [unclassified])}</p> : null}
      {data.assignment?.status === 'partial' && unclassified ? <button className="topic-load-more" type="button"
        disabled={busy || loading} onClick={() => void build(true)}>{t('继续归类未完成的文章')}</button> : null}
      {data.notices?.includes('language_partition') ? <p className="topic-notice" role="status">{t('目录可能主要按文字语言分组，请结合原文核对主题。')}</p> : null}
      <div className="topic-section-heading"><span>{t('{0} 个一级 · {1} 个二级', [groups.length, visibleTopics])}</span>
        <button className="topic-icon-button" type="button"
          title={t('收起全部')} aria-label={t('收起全部')} disabled={!selected && !expanded.size}
          onClick={() => { setSelected(null); setExpanded(new Set()); setEditing(false); setExplained(null); }}><Icon name="collapse" /></button>
      </div>
      <nav className="topic-explorer" aria-label={t('主题目录')}>
        <button className={`topic-row topic-all ${selected === '@all' ? 'is-expanded' : ''}`} type="button" aria-expanded={selected === '@all'}
          aria-controls="topic-all-documents" onClick={() => toggle('@all')}><Icon name="collection" /><strong>{t('全部文章')}</strong><span className="topic-count">{data.documents.length}</span></button>
        {selected === '@all' ? <div className="topic-branch" id="topic-all-documents">{documents()}</div> : null}
        {unclassified ? <><button className={`topic-row ${selected === '@unclassified' ? 'is-expanded' : ''}`} type="button" aria-expanded={selected === '@unclassified'}
          aria-controls="topic-unclassified" onClick={() => toggle('@unclassified')}><Icon name="file" /><strong>{t('未归类')}</strong><span className="topic-count">{unclassified}</span></button>
          {selected === '@unclassified' ? <div className="topic-branch" id="topic-unclassified">{documents()}</div> : null}</> : null}
        <div className="topic-folder-list">
          {groups.map(group => <div className="topic-category" key={group.id}>
            <button className={`topic-row topic-category-row ${expanded.has(group.id) ? 'is-open' : ''}`} type="button"
              aria-expanded={expanded.has(group.id)} aria-controls={`topic-category-${group.id}`} title={`${t('一级主题')} · ${group.description}`}
              onClick={() => toggleGroup(group.id)}><Icon name="chevron" className="topic-chevron" /><Icon name="folder" />
              <strong>{group.label}</strong><span className="topic-count">{count(group.children.map(topic => topic.id))}</span>
            </button>
            {expanded.has(group.id) ? <div className="topic-category-children" id={`topic-category-${group.id}`} role="group" aria-label={group.label}>
              {group.children.map(topicFolder)}
            </div> : null}
          </div>)}
        </div>
      </nav>

    </> : null}
  </div>;
}
