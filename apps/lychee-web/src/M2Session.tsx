import { dateLocale, t, uiMessage } from './uiLocale';
import { createContext, Fragment, useCallback, useContext, useEffect, useRef, useState, type ComponentProps } from 'react';
import ReactMarkdown, { defaultUrlTransform, type Components } from 'react-markdown';
import { markdownRemarkPlugins, markdownRehypePlugins } from './markdownMath';
import { API_BASE, callTool, type Session, type Workspace } from './api/client';
import * as api from './api/session';
import { MessageTrace } from './TracePanel';
import { conversationRuns } from './conversationRuns';
import { InvestigationNotice } from './InvestigationNotice';
import { ConvertedDocumentNotice, isMarkdownSource, SourcePreviewContent, sourceDisplayPath } from './SourcePreviewContent';
import { errorLabel, statusLabel } from './zh';

export function mergeEvents(current: api.PersistedEvent[], incoming: api.PersistedEvent[]) {
  const unique = new Map(current.map(event => [event.seq, event]));
  incoming.forEach(event => unique.set(event.seq, event));
  return [...unique.values()].sort((a, b) => a.seq - b.seq);
}

async function eventHistory(sid: string, throughSeq: number) {
  let cursor = 0;
  let history: api.PersistedEvent[] = [];
  while (cursor < throughSeq) {
    const page = await api.events(sid, cursor, 500);
    if (!page.events.length) break;
    history = mergeEvents(history, page.events.filter(event => event.seq <= throughSeq));
    if (page.next_after_seq <= cursor) break;
    cursor = page.next_after_seq;
  }
  return history;
}

async function evidenceHistory(sid: string, current: () => boolean) {
  const proof = new Map<string, api.Evidence>();
  const cursors = new Set<string>();
  let cursor: string | undefined;
  do {
    const page = await api.evidence(sid, cursor);
    if (!current()) return null;
    page.evidence.forEach(item => proof.set(item.id, item));
    if (!page.next_cursor) return [...proof.values()];
    if (cursors.has(page.next_cursor)) throw new Error(t("证据分页没有推进，请重新同步"));
    cursor = page.next_cursor;
    cursors.add(cursor);
  } while (current());
  return null;
}

export function useM2Session(sid: string | undefined, onSnapshot: (session: Session, workspace: Workspace) => void) {
  const [state, setState] = useState<api.Snapshot | null>(null);
  const [live, setLive] = useState<Record<string, string>>({});
  const liveSequence = useRef(0);
  const [replay, setReplay] = useState<api.Replay | null>(null);
  const acceptedSeq = useRef(-1);
  const [evidence, setEvidence] = useState<api.Evidence[]>([]);
  const [evidenceLoaded, setEvidenceLoaded] = useState(false);
  const [events, setEvents] = useState<api.PersistedEvent[]>([]);
  const [connection, setConnection] = useState('connecting');
  const [error, setError] = useState<string | null>(null);
  const callback = useRef(onSnapshot);
  callback.current = onSnapshot;
  const generation = useRef(0);
  const activeSession = useRef(sid);
  activeSession.current = sid;
  const refreshSequence = useRef(0);
  const acceptedRefresh = useRef(0);
  const refresh = useCallback(async () => {
    if (!sid || sid !== activeSession.current) return null;
    const active = generation.current;
    const requestSequence = ++refreshSequence.current;
    let next: api.Snapshot;
    try {
      next = await api.snapshot(sid);
    } catch (failure) {
      if (active !== generation.current || sid !== activeSession.current) return null;
      throw failure;
    }
    if (active !== generation.current || sid !== activeSession.current) return null;
    if (next.session.id !== sid || next.workspace.session_id !== sid) {
      throw new Error(t("快照属于其他会话，已忽略迟到结果"));
    }
    if (next.through_seq < acceptedSeq.current || (next.through_seq === acceptedSeq.current && requestSequence < acceptedRefresh.current)) return next;
    const snapshotAdvanced = next.through_seq > acceptedSeq.current;
    acceptedSeq.current = next.through_seq;
    acceptedRefresh.current = requestSequence;
    if (next.import_policy && next.import_policy !== 'restored') {
      next.recovery_error = next.import_policy === 'read_only_import'
        ? t("脱敏 Dataset 只读：请另建调查并显式挂载可见历史。")
        : t("Dataset 尚未完成 Source 映射，暂不可继续调查。");
    }
    if (snapshotAdvanced) setEvidenceLoaded(false);
    setState(next);
    if (!next.current_run) setLive({});
    callback.current(next.session, next.workspace);
    setError(next.recovery_error ? errorLabel(next.recovery_error) : null);
    const currentEvidence = () => active === generation.current && sid === activeSession.current && requestSequence === acceptedRefresh.current;
    void evidenceHistory(sid, currentEvidence).then(proof => {
      if (proof && currentEvidence()) { setEvidence(proof); setEvidenceLoaded(true); }
    }).catch(failure => {
      if (active === generation.current && requestSequence === acceptedRefresh.current) setError(String(failure));
    });
    return next;
  }, [sid]);

  useEffect(() => {
    generation.current += 1;
    let closed = false;
    let stream: EventSource | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let cursor = 0;
    let reconcile = Promise.resolve();
    acceptedSeq.current = -1; acceptedRefresh.current = 0; liveSequence.current = 0; setLive({}); setReplay(null);
    setState(null); setEvidence([]); setEvidenceLoaded(false); setEvents([]); setError(null);
    setConnection('connecting');
    const scheduleRefresh = () => {
      if (!timer) timer = setTimeout(() => {
        timer = undefined;
        void refresh().then(next => {
          if (!next || closed) return;
          reconcile = reconcile.then(async () => {
            while (!closed && cursor < next.through_seq) {
              const page = await api.events(sid!, cursor);
              if (closed) return;
              if (!page.events.length || page.next_after_seq <= cursor) throw new Error(t("执行记录存在缺口，正在重新同步"));
              setEvents(current => mergeEvents(current, page.events));
              cursor = page.next_after_seq;
            }
            // Catch-up can consume newer events before their SSE frames arrive.
            if (!closed && cursor > next.through_seq) scheduleRefresh();
          }).catch(e => { if (!closed) setError(String(e)); });
        }).catch(e => { if (!closed) setError(String(e)); });
      }, 100);
    };
    if (sid) void refresh().then(async next => {
      if (!next || closed) return;
      cursor = next.through_seq;
      void eventHistory(sid, cursor).then(tail => {
        if (!closed) setEvents(current => mergeEvents(current, tail));
      }).catch(e => { if (!closed) setError(String(e)); });
      if (typeof EventSource === 'undefined') return;
      stream = new EventSource(`${API_BASE}/sessions/${sid}/events/stream?after_seq=${cursor}`);
      stream.onopen = () => { if (!closed) { liveSequence.current = 0; setLive({}); setConnection('live'); scheduleRefresh(); } };
      stream.onerror = () => { if (!closed) { setConnection('reconnecting'); scheduleRefresh(); } };
      stream.addEventListener('lychee.delta', raw => {
        if (closed) return;
        const delta = JSON.parse((raw as MessageEvent).data) as { live_seq: number; message_id: string; text: string; status?: string };
        if (delta.live_seq <= liveSequence.current) return;
        liveSequence.current = delta.live_seq;
        setLive(current => { const next = { ...current }; if (delta.status === 'completed') delete next[delta.message_id]; else next[delta.message_id] = (next[delta.message_id] ?? '') + delta.text; return next; });
      });
      stream.addEventListener('lychee.event' , raw => {
        const event = JSON.parse((raw as MessageEvent).data) as api.PersistedEvent;
        reconcile = reconcile.then(async () => {
          if (closed || event.seq <= cursor) return;
          while (event.seq > cursor + 1) {
            const page = await api.events(sid, cursor);
            if (closed) return;
            if (!page.events.length) throw new Error(t("执行记录存在缺口，正在重新同步"));
            setEvents(current => mergeEvents(current, page.events));
            cursor = page.next_after_seq;
          }
          if (event.seq > cursor) {
            setEvents(current => mergeEvents(current, [event]));
            cursor = event.seq;
          }
          scheduleRefresh();
        }).catch(e => { if (!closed) setError(String(e)); });
      });
    }).catch(e => { if (!closed) setError(String(e)); });
    return () => { closed = true; generation.current += 1; stream?.close(); if (timer) clearTimeout(timer); };
  }, [sid, refresh]);
  const currentState = state?.session.id === sid ? state : null;
  const evidenceReady = evidenceLoaded && !!currentState && (events.slice(-1)[0]?.seq ?? 0) >= currentState.through_seq;
  return { state: currentState, live, evidence, evidenceReady, events, connection, error, refresh, setEvidence, replay, setReplay };
}

export type M2State = ReturnType<typeof useM2Session>;

interface MessageCitationState {
  sid: string;
  evidenceNumbers: Map<string, number>;
  selectedEvidence: string | null;
  onEvidence: (id: string) => void;
}

const MessageCitations = createContext<MessageCitationState | null>(null);

function MessageLink({ href, children }: ComponentProps<'a'>) {
  const citations = useContext(MessageCitations);
  if (citations && href?.startsWith('inventory:')) return <a href={`${API_BASE}/sessions/${encodeURIComponent(citations.sid)}/inventory/${encodeURIComponent(href.slice(10))}`} target="_blank" rel="noreferrer noopener" aria-label={t("查看目录元数据查询")}>{children}</a>;
  if (!citations || !href?.startsWith('evidence:')) return <a href={href} target="_blank" rel="noreferrer noopener">{children}</a>;
  const evidenceId = href.slice(9);
  const number = citations.evidenceNumbers.get(evidenceId.toLowerCase());
  const selected = evidenceId === citations.selectedEvidence;
  return <button type="button" className={`text-button evidence-link${selected ? ' selected' : ''}`} title={number ? t("查看引用证据 {0}", [number]) : t("查看引用证据")} aria-label={t("查看引用证据")} aria-pressed={selected} onClick={() => citations.onEvidence(evidenceId)}>{number ? t("引用 {0}", [number]) : children}</button>;
}

// Stable renderers keep citation buttons mounted when the index status refreshes.
const messageComponents: Components = {
  a: MessageLink,
  img: ({ alt }) => <span className="markdown-image-placeholder">{alt ? `[Image: ${alt}]` : '[Image]'}</span>,
};

function MarkdownText({ text, ...citations }: MessageCitationState & { text: string }) {
  const markdown = text.replace(/\[evidence:([a-f0-9-]{36})\]/giu, t("[引用](evidence:$1)")).replace(/\[inventory:([a-f0-9-]{36})\]/giu, t("[目录统计](inventory:$1)"));
  return <div className="message-markdown"><MessageCitations.Provider value={citations}><ReactMarkdown
    remarkPlugins={markdownRemarkPlugins}
    rehypePlugins={markdownRehypePlugins}
    skipHtml
    urlTransform={(url) => url.startsWith('evidence:') || url.startsWith('inventory:') ? url : defaultUrlTransform(url)}
    components={messageComponents}
  >{markdown}</ReactMarkdown></MessageCitations.Provider></div>;
}

function MessageState({ status }: { status: string }) {
  if (status === 'completed') return null;
  const label = status === 'activated' || status === 'running' ? t("处理中") : status === 'generating' ? t("正在生成") : status === 'paused' ? t("已暂停") : status;
  return <span className={`message-state ${status}`}><i aria-hidden="true" />{label}</span>;
}

function conversationStartLabel(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat(dateLocale(), {
    year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  }).format(date);
}

function assistantName(flash: boolean) {
  return flash ? t("LycheeRAG 快速模式") : t("LycheeRAG 智能体");
}

function AnswerEvidenceNotice({ ready, unsupported }: { ready: boolean; unsupported: boolean }) {
  const [confirmed, setConfirmed] = useState(false);
  useEffect(() => { if (ready) setConfirmed(unsupported); }, [ready, unsupported]);
  if (!(ready ? unsupported : confirmed)) return null;
  return <aside className="answer-evidence-notice" role="note"><svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="7" /><path d="M10 9v4M10 6.5h.01" /></svg><span>{t("证据不足：当前回答没有已提交的原文证据。")}</span></aside>;
}

export function SessionHistory({ sid, m2, selectedEvidence, onEvidence }: { sid: string; m2: M2State; selectedEvidence: string | null; onEvidence: (id: string) => void }) {
  const [error, setError] = useState<string | null>(null);
  const [resuming, setResuming] = useState(false);
  const [extra, setExtra] = useState<api.Message[]>([]);
  const [nextPage, setNextPage] = useState<number | null>(null);
  useEffect(() => { m2.setReplay(null); setExtra([]); setNextPage(null); setError(null); setResuming(false); }, [sid]);
  const state = m2.state;
  if (!state) return <p role="status">{t("正在加载持久化调查记录… ")}{m2.error}</p>;
  const act = async (action: () => Promise<unknown>) => {
    setError(null);
    try { await action(); await m2.refresh(); } catch (e) { setError(String(e)); }
  };
  const allMessages = [...new Map([...state.messages.messages, ...extra].map(m => [m.id, m])).values()]
    .sort((a, b) => a.completed_seq - b.completed_seq);
  const visible = allMessages;
  const evidenceNumbers = new Map(m2.evidence.map((item, index) => [item.id.toLowerCase(), index + 1]));
  const hasUnsupportedAnswer = (message: api.Message) => {
    if (message.role !== 'assistant' || message.status !== 'completed') return false;
    const text = message.content_blocks.map(block => String(block.text ?? '')).join('\n');
    const evidenceIds = [...text.matchAll(/\[evidence:([a-f0-9-]{36})\]/giu)].map(match => match[1].toLowerCase());
    for (const block of message.content_blocks) {
      const ids = (block.provenance as Record<string, unknown> | undefined)?.evidence_ids;
      if (Array.isArray(ids)) evidenceIds.push(...ids.filter((id): id is string => typeof id === 'string').map(id => id.toLowerCase()));
    }
    if (evidenceIds.length && evidenceIds.every(id => evidenceNumbers.has(id))) return false;
    const inventoryIds = [...text.matchAll(/\[inventory:([a-f0-9-]{36})\]/giu)].map(match => match[1].toLowerCase());
    const runEvents = m2.events.filter(event => message.run_id && event.run_id === message.run_id);
    const successfulQueries = new Set(runEvents.filter(event => event.type === 'tool.completed' && ['source.inventory', 'source.directory_stats'].includes(String(event.payload.tool))).map(event => event.request_id?.toLowerCase()));
    const attemptedContent = runEvents.some(event => String(event.payload.tool ?? '').startsWith('workspace.read') || String(event.payload.tool ?? '').startsWith('evidence.commit'));
    const nativeClarification = message.content_blocks.some(block => {
      const provenance = block.provenance as Record<string, unknown> | undefined;
      return provenance?.backend === 'native';
    }) && runEvents.some(event => {
      const decision = event.payload.decision as Record<string, unknown> | undefined;
      return event.type === 'intent.classified' && typeof decision?.clarification === 'string' && decision.clarification !== 'none';
    });
    if (nativeClarification && !attemptedContent) return false;
    return !inventoryIds.length || inventoryIds.some(queryId => !successfulQueries.has(queryId)) || attemptedContent || /\[evidence:/iu.test(text);
  };
  const conversationStartedAt = visible.find(message => message.role === 'user')?.created_at;
  const liveMessages = Object.entries(m2.live);
  const assistantRuns = new Set(visible.filter(message => message.role === 'assistant').map(message => message.run_id).filter((runId): runId is string => typeof runId === 'string'));
  const currentRunId = state.current_run?.id ?? null;
  const { turns, groups, flashRuns } = conversationRuns(visible, m2.events);
  const runIsFlash = (runId: string | null | undefined) => !!runId && (
    flashRuns.has(runId) || (runId === currentRunId && state.current_run?.mode === 'flash')
  );
  const currentTurn = currentRunId ? turns.get(currentRunId) : undefined;
  const currentRunHasUser = currentRunId !== null && visible.some(message => message.role === 'user' && (message.run_id === currentRunId || message.turn_id === currentTurn));
  const orphanRun = (runId: string | null | undefined) => typeof runId === 'string' && !assistantRuns.has(runId);
  const relatedRuns = (runId: string | null | undefined) => runId ? groups.get(turns.get(runId) ?? '') ?? [runId] : [];
  const placeholderFor = (message: api.Message) => {
    const runs = relatedRuns(message.run_id);
    if (currentRunId && runs.includes(currentRunId)) return orphanRun(currentRunId) ? currentRunId : null;
    return runs.some(run => assistantRuns.has(run)) ? null : runs.slice(-1)[0] ?? null;
  };
  const runStatus = (runId: string) => runId === currentRunId ? state.current_run?.status ?? 'running' : 'paused';
  const runPlaceholder = (runId: string) => {
    const status = runStatus(runId);
    const active = status === 'activated' || status === 'running';
    const name = assistantName(runIsFlash(runId));
    return <article key={`agent-run-${runId}`} className="persisted-message assistant agent-working-message" role="status" aria-label={`${name} ${statusLabel(status)}`}><span className="message-avatar" aria-hidden="true">LY</span><div className="message-content"><div className="message-meta"><strong>{name}</strong><MessageState status={status} /></div><MessageTrace events={m2.events} runId={runId} runIds={relatedRuns(runId)} active={active} paused={!active} /></div></article>;
  };
  const failure = error ?? m2.error ?? state.control_operation?.error?.message;
  const failureCode = !error && !m2.error ? state.control_operation?.error?.code : undefined;
  const canResume = state.session.status === 'paused' && !!state.control_operation?.error && !state.recovery_error && !m2.replay;
  const resume = async () => {
    if (resuming) return;
    setResuming(true);
    await act(() => api.control(sid, 'resume', state.session.revision));
    setResuming(false);
  };
  return <section className="m2-history" aria-label={t("已保存的对话")}>
    {conversationStartedAt ? <div className="conversation-start"><time dateTime={conversationStartedAt} title={new Date(conversationStartedAt).toLocaleString('zh-CN')}>{conversationStartLabel(conversationStartedAt)}</time></div> : null}
    {visible.length === 0 && liveMessages.length === 0 && !currentRunId ? <div className="new-session-prompt"><span className="new-session-prompt-mark" aria-hidden="true">LY</span><h1>{t("我们开始研究什么？")}</h1></div> : null}
    {visible.map(message => <Fragment key={message.id}><article className={`persisted-message ${message.role}`}>
      <span className="message-avatar" aria-hidden="true">{message.role === 'user' ? 'ME' : 'LY'}</span>
      <div className="message-content">
        <div className="message-meta"><strong>{message.role === 'user' ? t("用户") : assistantName(message.mode === 'flash' || runIsFlash(message.run_id))}</strong><MessageState status={message.status} /></div>
        {message.content_blocks.map((block, index) => <MarkdownText key={index} sid={sid} text={String(block.text ?? '')} evidenceNumbers={evidenceNumbers} selectedEvidence={selectedEvidence} onEvidence={onEvidence} />)}
        {message.role === 'assistant' && message.status === 'completed' ? <AnswerEvidenceNotice ready={m2.evidenceReady} unsupported={hasUnsupportedAnswer(message)} /> : null}
        {message.role === 'assistant' ? <MessageTrace events={m2.events} runId={message.run_id} runIds={message.status === 'completed' ? relatedRuns(message.run_id) : undefined} active={message.status === 'activated' || message.status === 'running'} paused={message.status === 'paused'} /> : null}
      </div>
    </article>{message.role === 'user' && placeholderFor(message) && !(placeholderFor(message) === currentRunId && liveMessages.length > 0) ? runPlaceholder(placeholderFor(message)!) : null}</Fragment>)}
    {liveMessages.map(([id, text]) => <article className="persisted-message assistant" key={id} aria-label={t("正在生成的回答")}><span className="message-avatar" aria-hidden="true">LY</span><div className="message-content"><div className="message-meta"><strong>{assistantName(runIsFlash(currentRunId))}</strong><MessageState status="generating" /></div><MarkdownText sid={sid} text={text} evidenceNumbers={evidenceNumbers} selectedEvidence={selectedEvidence} onEvidence={onEvidence} /><MessageTrace events={m2.events} runId={state.current_run?.id} runIds={relatedRuns(currentRunId)} active /></div></article>)}
    {failure ? <InvestigationNotice key={sid + failure} message={failure} code={failureCode} paused={state.session.status === 'paused'} onResume={canResume ? () => void resume() : undefined} pending={resuming} /> : null}
    {currentRunId && !currentRunHasUser && liveMessages.length === 0 && orphanRun(currentRunId) ? runPlaceholder(currentRunId) : null}
    {(nextPage ?? state.messages.next_after_seq) !== null ? <button className="load-more-messages" onClick={() => void act(async () => {
      const page = await api.messages(sid, nextPage ?? state.messages.next_after_seq!);
      setExtra(current => [...current, ...page.messages]); setNextPage(page.next_after_seq ?? -1);
    })} disabled={nextPage === -1}>{t("加载后续消息")}</button> : null}
  </section>;
}

export function EvidencePanel({ sid, m2, selected }: { sid: string; m2: M2State; selected: string | null }) {
  const [preview, setPreview] = useState<{ id: string; fileId: string; version?: string; sourceId: string; path: string; text: string; firstLine: number; startLine: number | null; endLine: number | null; startChar?: number; endChar?: number } | null>(null);
  const evidencePreviewBody = useRef<HTMLDivElement | null>(null);
  const [error, setError] = useState<string | null>(null);
  const inspect = async (id: string) => {
    setError(null); setPreview(null);
    try {
      const result = await api.evidencePreview(sid, id);
      const startLine = typeof result.locator.start === 'number' ? result.locator.start : null;
      const endLine = typeof result.locator.end === 'number' ? result.locator.end : startLine;
      const ref = m2.evidence.find((item) => item.id === id)?.origin_ref;
      const sourceId = ref?.source_id;
      const full = typeof result.full_text === 'string';
      setPreview({
        id, fileId: typeof ref?.file_id === 'string' ? ref.file_id : '',
        version: typeof ref?.version === 'string' ? ref.version : undefined,
        sourceId: typeof sourceId === 'string' ? sourceId : '', path: result.relative_path ?? t("历史会话引用"),
        text: result.full_text ?? result.text, firstLine: full ? 1 : startLine ?? 1, startLine, endLine,
        startChar: full && typeof result.locator.start_char === 'number' ? result.locator.start_char : undefined,
        endChar: full && typeof result.locator.end_char === 'number' ? result.locator.end_char : undefined,
      });
    }
    catch (e) { setError(String(e)); }
  };
  useEffect(() => { if (selected) document.getElementById(`evidence-${selected}`)?.scrollIntoView?.({ block: 'nearest' }); }, [selected]);
  useEffect(() => { if (preview) requestAnimationFrame(() => evidencePreviewBody.current?.querySelector('.evidence-markdown-highlight, .evidence-preview-line.highlighted')?.scrollIntoView?.({ block: 'center' })); }, [preview]);
  const previewLines = preview?.text.split('\n') ?? [];
  // A rendered Markdown node may span a receipt boundary. Use source text for clipped
  // locators so the highlighted characters, including Markdown syntax, remain exact.
  const partialRange = preview && ((preview.startChar ?? 0) > 0 || (
    preview.endChar !== undefined && preview.endLine !== null &&
    preview.endChar < Array.from(previewLines[preview.endLine - preview.firstLine] ?? '').length
  ));
  return <section aria-label={t("证据")} role="tabpanel" className="inspector-panel evidence-panel">
    <p className="evidence-summary">{t("已保存 ")}{m2.evidence.length}{t(" 条原文证据。点击回答中的引用可回到原文件位置。")}</p>
    {error ? <p className="inline-error" role="alert">{error}</p> : null}
    {!m2.evidence.length ? <div className="evidence-empty"><span aria-hidden="true"><svg viewBox="0 0 20 20"><path d="M5 3.5h7l3 3V16.5H5zM12 3.5v3h3M7.5 10h5M7.5 13h3.5" /></svg></span><strong>{t("暂无证据")}</strong><p>{t("智能体提交的原文引用会显示在这里。")}</p></div> : null}
    <div className="evidence-list">{m2.evidence.map((e, index) => {
      const version = String(e.origin_ref.version ?? e.origin_ref.checkpoint_id ?? '');
      const relativePath = sourceDisplayPath(e.relative_path ?? t("未知来源"));
      const fileName = relativePath.split('/').pop() || relativePath;
      const markdownQuote = isMarkdownSource(e.relative_path ?? '');
      const visibleQuote = markdownQuote ? e.quote.replace(/<!--[\s\S]*?(?:-->|$)/gu, '').trim() : e.quote;
      const quoteLines = visibleQuote.split('\n');
      const quotePreview = quoteLines.length > 5
        ? `${quoteLines.slice(0, 5).join('\n').replace(/\s+$/u, '')}…`
        : visibleQuote;
      return <article id={`evidence-${e.id}`} key={e.id} className={`evidence-card${selected === e.id ? ' selected' : ''}${preview?.id === e.id ? ' open' : ''}`}>
        <header className="evidence-card-head"><span className="evidence-file-icon" title={t("证据 {0}", [index + 1])} aria-label={t("证据 {0}", [index + 1])}>{index + 1}</span><div><strong title={fileName}>{fileName}</strong><small title={relativePath}>{relativePath}</small></div><span className={`evidence-validity ${e.version_state}`}>{statusLabel(e.version_state)}</span></header>
        <div className="evidence-meta"><span>{t("行 ")}{String(e.locator.start)}–{String(e.locator.end)}</span><span>{e.support_status === 'agent_asserted' ? t("模型引用") : t("待复核")}</span></div>
        {e.claim ? <p className="evidence-claim">{e.claim}</p> : null}
        <blockquote className="evidence-quote">{markdownQuote ? <ReactMarkdown remarkPlugins={markdownRemarkPlugins} rehypePlugins={markdownRehypePlugins} skipHtml components={{ img: ({ alt }) => <span>{alt}</span>, a: ({ href, children }) => <a href={href} target="_blank" rel="noreferrer noopener">{children}</a> }}>{quotePreview}</ReactMarkdown> : quotePreview}</blockquote>
        <footer className="evidence-card-foot"><details className="evidence-provenance"><summary>{t("引用来源")}</summary>
          {version ? <p className="evidence-version"><span>{t("文件版本")}</span><code>{version}</code></p> : null}
          {e.parent_evidence_id && <p className="evidence-parent">{t("上级证据：")}{e.parent_evidence_id}</p>}
          {!!e.lineage?.length && <details><summary>{t("完整来源链")}</summary><ol>{e.lineage.map((ancestor, index) => <li key={index}><small>{t("会话： ")}{String(ancestor.session_id)}<br />{t("证据： ")}{String(ancestor.evidence_id)}<br />{t("原文来源： ")}{JSON.stringify(ancestor.origin_ref)}<br />{t("原文定位： ")}{JSON.stringify(ancestor.locator)}</small></li>)}</ol></details>}
        </details><button className="evidence-open" onClick={() => void inspect(e.id)}>{t("打开原文")}</button></footer>
      </article>})}</div>
    {preview ? <div className="preview-overlay evidence-preview-overlay" role="presentation" onMouseDown={(event) => { if (event.currentTarget === event.target) setPreview(null); }}>
      <section className="file-preview" role="dialog" aria-modal="true" aria-labelledby="evidence-preview-title">
        <div className="preview-head"><div className="preview-title"><strong id="evidence-preview-title">{t("原文证据")}</strong><span title={sourceDisplayPath(preview.path)}>{sourceDisplayPath(preview.path)}</span></div><ConvertedDocumentNotice path={preview.path} /><button className="icon-button" type="button" onClick={() => setPreview(null)} aria-label={t("关闭原文证据")}><svg viewBox="0 0 20 20" aria-hidden="true"><path d="m5 5 10 10M15 5 5 15" /></svg></button></div>
        <div ref={evidencePreviewBody} className="preview-body">{!partialRange && isMarkdownSource(preview.path) ? <SourcePreviewContent
          file={{ file_id: preview.fileId, source_id: preview.sourceId, relative_path: preview.path, content_hash: preview.version }}
          preview={{ file: { file_id: preview.id, source_id: preview.sourceId, relative_path: preview.path }, text: preview.text, lines: [{ line: preview.firstLine }] }}
          highlighted={null}
          highlightLines={preview.startLine !== null && preview.endLine !== null ? { start: preview.startLine, end: preview.endLine } : undefined}
        /> : <pre className="preview-code evidence-full-preview">{previewLines.map((line, index) => {
          const lineNumber = preview.firstLine + index;
          const highlighted = preview.startLine !== null && preview.endLine !== null && lineNumber >= preview.startLine && lineNumber <= preview.endLine;
          const start = lineNumber === preview.startLine ? preview.startChar ?? 0 : 0;
          const end = lineNumber === preview.endLine ? preview.endChar : undefined;
          // Receipt columns count Unicode code points, not JavaScript UTF-16 units.
          const chars = highlighted && (start || end !== undefined) ? Array.from(line) : null;
          const partial = chars !== null && (start > 0 || (end !== undefined && end < chars.length));
          const content = partial ? <>{chars.slice(0, start).join('')}<mark className="evidence-markdown-highlight">{chars.slice(start, end).join('')}</mark>{end === undefined ? null : chars.slice(end).join('')}</> : line;
          return <span key={lineNumber} className={`evidence-preview-line${highlighted ? ' highlighted' : ''}${partial ? ' partial' : ''}`}><span className="evidence-line-number" aria-hidden="true">{lineNumber}</span><span>{content}</span></span>;
        })}</pre>}</div>
        <div className="preview-foot"><span>{t("这是证据对应的原文件版本与定位片段。")}</span></div>
      </section>
    </div> : null}
  </section>;
}

export function VersionControls({ sid, m2 }: { sid: string; m2: M2State }) {
  const [versions, setVersions] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const check = async () => {
    if (!m2.state) return;
    setChecking(true);
    setError(null);
    setNotice(null);
    try {
      const result = await api.control(sid, 'check-versions', m2.state.session.revision);
      const entries = result.results as Array<{ id: string; current_version: string | null }>;
      setVersions(Object.fromEntries(entries.filter(e => e.current_version).map(e => [e.id, e.current_version!])));
      const next = await m2.refresh();
      const items = next?.workspace.items ?? [];
      const changed = items.filter(item => item.version_state !== 'valid').length;
      setNotice(items.length === 0 ? t("没有文件可检查") : changed === 0 ? t("{0} 个文件均有效", [items.length]) : t("{0} 个文件 · {1} 个需处理", [items.length, changed]));
    } catch (e) { setError(String(e)); }
    finally { setChecking(false); }
  };
  const clearWorkspace = async () => {
    const workspace = m2.state?.workspace;
    const itemIds = workspace?.items.map(item => item.id) ?? [];
    if (!workspace || !itemIds.length || clearing) return;
    setClearing(true);
    setError(null);
    try {
      await callTool(sid, 'workspace.remove', {
        expected_revision: workspace.revision,
        item_ids: itemIds,
        reason: '用户主动清空工作区文件',
      });
      setNotice(null);
      await m2.refresh();
    } catch (e) { setError(String(e)); }
    finally { setClearing(false); }
  };
  return <section className="m2-versions"><div className="m2-version-toolbar"><button type="button" onClick={() => void check()} disabled={checking || !m2.state}>{checking ? t("检查中…") : t("检查文件版本")}</button>
    {notice ? <span role="status" title={uiMessage(notice)}>{uiMessage(notice)}</span> : null}<button className="clear-workspace" type="button" onClick={() => void clearWorkspace()} disabled={clearing || !!m2.replay || !!m2.state?.recovery_error || !m2.state?.workspace.items.length}>{clearing ? t("正在清空…") : t("清空文件")}</button></div>
    {error ? <p role="alert">{error}</p> : null}
    {m2.state?.workspace.items.filter(i => i.version_state !== 'valid').map(item => <div key={item.id}>
      <p>{item.relative_path} · {statusLabel(item.version_state)}</p>
      <button disabled={!versions[item.id]} onClick={() => {
        if (!m2.state) return;
        void callTool(sid, 'workspace.refresh', { item_id: item.id, target_version: versions[item.id],
          expected_revision: m2.state.workspace.revision, reason: '用户明确接受已检查的文件版本。' })
          .then(() => m2.refresh()).catch(e => setError(String(e)));
      }}>{t("接受新版（保留旧证据）")}</button>
    </div>)}
  </section>;
}
