import { dateLocale, t, uiMessage, useUiLocale } from './uiLocale';
import { LanguageToggle } from './LanguageToggle';
import { ThemeToggle } from './ThemeToggle';
import { TopicNavigation } from './TopicNavigation';
import { directoryInResearchScope, effectiveResearchScopes, fileInResearchScope, researchScopeKey } from './researchScope';
import { IndexControls, type RetrievalMode, type RetrievalTopK } from './M4Retrieval';
import { createSession } from './api/client';
import { statusLabel } from './zh';
import type { components } from './api/generated';
import { useM2Session, SessionHistory, EvidencePanel, VersionControls, type M2State } from './M2Session';
import { TracePanel } from './TracePanel';
import { workspaceFileGroups } from './workspaceMatches';
import { ModelConnection } from './ModelConnection';
import { ConvertedDocumentNotice, isMarkdownSource, isSourceImage, PreviewLine, SourcePreviewContent, sourceDisplayPath } from './SourcePreviewContent';
import { control } from './api/session';
import { createPortal } from 'react-dom';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type FormEvent,
  type MouseEvent,
  type ReactNode,
} from 'react';
import {
  ApiError,
  addDirectoryToWorkspace,
  callTool,
  deleteSession,
  getDirectoryAdmissionPlan,
  getHealth,
  getPreview,
  getProjects,
  getSessions,
  searchSourceForHuman,
  getSources,
  getSourceTree,
  getWorkspace,
  newRequestId,
  request,
  updateBudgets,
  type Budget,
  type Candidate,
  type DirectoryAdmissionPlan,
  type FileView,
  type HealthStatus,
  type Project,
  type Preview,
  type SearchHit,
  type Session,
  type Source,
  type TreeEntry,
  type Workspace,
  type WorkspaceItem,
} from './api/client';

type InspectorTab = 'workspace' | 'search' | 'trace' | 'evidence';
type LeftTab = 'files' | 'topics' | 'sessions';
type Panel = 'left' | 'right';
type ScopeTarget = { source_id?: string; path: string; file_id?: string; expected_version?: string };
type LoadStatus = 'idle' | 'loading' | 'ready' | 'error';
type IndexStatus = components['schemas']['IndexStatus'];

const INSPECTOR_TABS: Array<{ id: InspectorTab; label: string; description: string }> = [
  { id: 'workspace', label: '工作区', description: '查找文件并管理已加入的资料。' },
  { id: 'search', label: '检索', description: '在已加入工作区的文件正文中搜索。' },
  { id: 'trace', label: '执行记录', description: '可回查的工具执行记录、资料变化和检索结果。' },
  { id: 'evidence', label: '证据', description: '本次会话提交的原文证据显示在这里。' },
];

const LEFT_MIN = 300;
const LEFT_MAX = 600;
const RIGHT_MIN = 300;
const RIGHT_MAX = 560;

interface LoadState {
  status: LoadStatus;
  error: string | null;
}

interface SourceTreePage {
  entries: TreeEntry[];
  scan_complete?: boolean;
  next_cursor?: string | null;
}

interface PreviewHighlight {
  start: number;
  end: number;
  terms: string[];
}

const INITIAL_LOAD: LoadState = { status: 'idle', error: null };

function loading(): LoadState {
  return { status: 'loading', error: null };
}

function ready(): LoadState {
  return { status: 'ready', error: null };
}

function failed(error: unknown): LoadState {
  return { status: 'error', error: errorMessage(error) };
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    return error.code ? `${error.code}: ${error.message}` : error.message;
  }
  return error instanceof Error ? error.message : t("后端返回了未知错误。");
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError';
}

function useOverlayPanel(maxWidth: number): boolean {
  const query = `(max-width: ${maxWidth}px)`;
  const [overlay, setOverlay] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const viewport = window.matchMedia(query);
    const sync = () => setOverlay(viewport.matches);
    sync();
    viewport.addEventListener('change', sync);
    return () => viewport.removeEventListener('change', sync);
  }, [query]);
  return overlay;
}

function readStoredWidth(key: string, fallback: number, min: number, max: number): number {
  if (typeof window === 'undefined') return fallback;
  const saved = window.localStorage.getItem(key);
  if (saved === null) return fallback;
  const stored = Number(saved);
  if (!Number.isFinite(stored)) return fallback;
  return Math.min(max, Math.max(min, stored));
}

function usePanelWidth(key: string, fallback: number, min: number, max: number) {
  const [width, setWidth] = useState(() => readStoredWidth(key, fallback, min, max));

  useEffect(() => {
    window.localStorage.setItem(key, String(width));
  }, [key, width]);

  const update = useCallback(
    (next: number) => setWidth(Math.min(max, Math.max(min, Math.round(next)))),
    [max, min],
  );

  return [width, update] as const;
}

function getCurrentWorkspaceFileCount(workspace: Workspace | null): number {
  return workspace?.items.filter((item) => item.resource_type === 'file' || item.file_id).length ?? 0;
}

function workspaceActor(item: WorkspaceItem): { label: string; kind: string } {
  const kind = item.actor?.kind;
  if (kind === 'human') return { label: t("用户加入"), kind: 'user' };
  if (kind === 'agent') return { label: t("模型加入"), kind: 'model' };
  if (kind === 'system') return { label: t("系统加入"), kind: 'system' };
  return { label: t("来源未知"), kind: 'unknown' };
}

function capacityUsage(count: number, capacity: number): { percent: number; band: string } {
  const percent = capacity > 0 ? Math.min(100, Math.round(100 * count / capacity)) : 0;
  const band = percent >= 80 ? 'usage-80' : percent >= 60 ? 'usage-60' : percent >= 40 ? 'usage-40' : percent >= 20 ? 'usage-20' : 'usage-0';
  return { percent, band };
}

function workspaceFile(item: WorkspaceItem): FileView | null {
  if (!item.file_id || !item.source_id || !item.relative_path) return null;
  return {
    file_id: item.file_id,
    source_id: item.source_id,
    relative_path: item.relative_path,
    content_hash: item.version ?? null,
  };
}

function candidateFile(candidate: Candidate): FileView | null {
  if (candidate.file?.file_id) return candidate.file;
  const ref = candidate.resource_ref;
  if (!ref || ref.type !== 'file' || typeof ref.file_id !== 'string' || typeof ref.source_id !== 'string') return null;
  return {
    file_id: ref.file_id,
    source_id: ref.source_id,
    relative_path: typeof ref.relative_path === 'string' ? ref.relative_path : ref.file_id,
    content_hash: typeof ref.version === 'string' ? ref.version : null,
  };
}

function candidatePath(candidate: Candidate): string {
  const file = candidateFile(candidate);
  if (file) return file.relative_path;
  return candidate.directory_path ?? (candidate.directory_ref?.relative_path as string | undefined) ?? t("候选目录");
}

function candidateMethod(candidate: Candidate): string {
  const first = candidate.discoveries?.slice(-1)[0];
  const method = first?.method;
  if (typeof method !== 'string') return t("资料源");
  if (method.includes('sparse')) return t("关键词");
  if (method.includes('dense')) return t("语义");
  return method.replace(/_search$/u, '').replaceAll('_', ' ');
}

function candidateScore(candidate: Candidate): string | null {
  const first = candidate.discoveries?.slice(-1)[0];
  if (!first) return null;
  const raw = first.raw_score;
  if (typeof raw === 'number') return raw.toFixed(3);
  const rank = first.rank;
  return typeof rank === 'number' ? `#${rank}` : null;
}

function hitPath(hit: SearchHit, workspace?: Workspace | null): string {
  if (typeof hit.relative_path === 'string') return hit.relative_path;
  const ref = hit.resource_ref;
  if (typeof ref?.relative_path === 'string') return ref.relative_path;
  const workspaceItem = workspace?.items.find((item) => item.id === hit.item_id || item.file_id === hit.file_id || item.file_id === ref?.file_id);
  return workspaceItem?.relative_path ?? hit.file_id ?? hit.item_id ?? t("工作区资料");
}

function hitLine(hit: SearchHit): string {
  const locator = hit.locator;
  if (typeof hit.line === 'number') return t("行 {0}", [hit.line]);
  if (typeof hit.start_line === 'number') {
    return hit.end_line && hit.end_line !== hit.start_line ? t("行 {0}-{1}", [hit.start_line, hit.end_line]) : t("行 {0}", [hit.start_line]);
  }
  if (typeof locator?.start === 'number') {
    return locator.end && locator.end !== locator.start ? t("行 {0}-{1}", [locator.start, locator.end]) : t("行 {0}", [locator.start]);
  }
  return t("定位信息不可用");
}

function searchHitIdentity(hit: SearchHit, index: number): string {
  return `${hit.search_batch_id ?? hit.receipt_id ?? hit.item_id ?? index}-${hit.receipt_id ?? index}`;
}

function hitActor(hit: SearchHit): { label: string; kind: string } {
  const actor = hit.actor;
  const kind = actor && typeof actor === 'object' ? (actor as Record<string, unknown>).kind : hit.actor_kind;
  if (kind === 'agent') return { label: t("模型检索"), kind: 'model' };
  if (kind === 'human') return { label: t("用户检索"), kind: 'user' };
  return { label: t("检索来源未知"), kind: 'unknown' };
}

function highlightedHit(hit: SearchHit): ReactNode {
  const text = hit.text ?? '';
  const characters = Array.from(text);
  const spans = (hit.match_spans ?? [])
    .filter(([start, end]) => Number.isInteger(start) && Number.isInteger(end) && start >= 0 && end > start && end <= characters.length)
    .sort((left, right) => left[0] - right[0]);
  if (!spans.length) return text;
  const parts: ReactNode[] = [];
  let cursor = 0;
  spans.forEach(([start, end], index) => {
    if (start < cursor) return;
    if (start > cursor) parts.push(characters.slice(cursor, start).join(''));
    parts.push(<mark key={`${start}-${end}-${index}`}>{characters.slice(start, end).join('')}</mark>);
    cursor = end;
  });
  if (cursor < characters.length) parts.push(characters.slice(cursor).join(''));
  return parts;
}

function previewHighlightFromHit(hit?: SearchHit): PreviewHighlight | null {
  const start = hit?.locator?.start;
  const end = hit?.locator?.end;
  const text = hit?.text ?? '';
  const characters = Array.from(text);
  if (typeof start !== 'number' || typeof end !== 'number') return null;
  const terms = [...new Set((hit?.match_spans ?? [])
    .filter(([from, to]) => Number.isInteger(from) && Number.isInteger(to) && from >= 0 && to > from && to <= characters.length)
    .map(([from, to]) => characters.slice(from, to).join(''))
    .filter((term) => term.length > 0 && !term.includes('\n')))];
  return terms.length ? { start, end, terms } : null;
}

function highlightedPreview(preview: Preview, highlight: PreviewHighlight | null): ReactNode {
  if (!highlight?.terms.length) return preview.text;
  const firstLine = preview.lines?.find((line) => typeof line.line === 'number')?.line;
  let line = typeof firstLine === 'number' ? firstLine : 1;
  let markIndex = 0;
  const chunks = preview.text.split(/(\r?\n)/u);
  return chunks.map((chunk, chunkIndex) => {
    if (/^\r?\n$/u.test(chunk)) {
      line += 1;
      return null;
    }
    if (!chunk && chunkIndex === chunks.length - 1) return null;
    if (line < highlight.start || line > highlight.end || !chunk) return <PreviewLine key={chunkIndex} line={line}>{chunk}</PreviewLine>;
    const matches: Array<{ start: number; end: number }> = [];
    highlight.terms.forEach((term) => {
      let offset = 0;
      while (offset <= chunk.length - term.length) {
        const found = chunk.indexOf(term, offset);
        if (found < 0) break;
        matches.push({ start: found, end: found + term.length });
        offset = found + Math.max(1, term.length);
      }
    });
    matches.sort((left, right) => left.start - right.start || right.end - left.end);
    const parts: ReactNode[] = [];
    let cursor = 0;
    matches.forEach((match) => {
      if (match.start < cursor) return;
      if (match.start > cursor) parts.push(chunk.slice(cursor, match.start));
      parts.push(<mark className="preview-search-highlight" key={`${chunkIndex}-${markIndex++}`}>{chunk.slice(match.start, match.end)}</mark>);
      cursor = match.end;
    });
    if (cursor < chunk.length) parts.push(chunk.slice(cursor));
    return <PreviewLine key={chunkIndex} line={line}>{parts.length ? parts : chunk}</PreviewLine>;
  });
}

function revisionOf(session: Session | null): number {
  return session?.revision ?? 0;
}

function sessionTitle(title: string): string {
  return title === '新的研究' ? t('新的研究') : title;
}

function App() {
  const uiLocale = useUiLocale();
  const [leftTab, setLeftTab] = useState<LeftTab>('files');
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>('workspace');
  const leftOverlay = useOverlayPanel(820);
  const rightOverlay = useOverlayPanel(1100);
  const mainRef = useRef<HTMLElement>(null);
  const [compactHeader, setCompactHeader] = useState(false);
  useEffect(() => {
    if (!mainRef.current || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(([entry]) => setCompactHeader(entry.contentRect.width < 560));
    observer.observe(mainRef.current);
    return () => observer.disconnect();
  }, []);
  const [showLeft, setShowLeft] = useState(true);
  const [showRight, setShowRight] = useState(true);
  const leftOpen = showLeft && !leftOverlay;
  const rightOpen = showRight && !rightOverlay;
  const [leftWidth, setLeftWidth] = usePanelWidth('lychee-rag:left-width', 320, LEFT_MIN, LEFT_MAX);
  const [rightWidth, setRightWidth] = usePanelWidth('lychee-rag:right-width', 360, RIGHT_MIN, RIGHT_MAX);
  const [healthStatus, setHealthStatus] = useState<HealthStatus>('checking');
  const [healthVersion, setHealthVersion] = useState<string | null>(null);
  const [mobilePanel, setMobilePanel] = useState<Panel | null>(null);

  const [newSessionError, setNewSessionError] = useState<string | null>(null);
  const [creatingSession, setCreatingSession] = useState(false);
  const [discardingSessionIds, setDiscardingSessionIds] = useState<Set<string>>(() => new Set());
  const [sessionToDelete, setSessionToDelete] = useState<Session | null>(null);
  const [deletingSession, setDeletingSession] = useState(false);
  const [sessionDeleteError, setSessionDeleteError] = useState<string | null>(null);
  const [project, setProject] = useState<Project | null>(null);
  const [sources, setSources] = useState<Source[]>([]);
  const source = sources[0] ?? null;
  const [indexStatus, setIndexStatus] = useState<IndexStatus | null>(null);
  const [indexStatusError, setIndexStatusError] = useState(false);
  const [sessions, setSessions] = useState<Session[]>([]);
  const [session, setSession] = useState<Session | null>(null);
  const [bootstrap, setBootstrap] = useState<LoadState>(loading());
  const [contextError, setContextError] = useState<string | null>(null);

  const [tree, setTree] = useState<SourceTreePage>({ entries: [] });
  const [treeState, setTreeState] = useState<LoadState>(INITIAL_LOAD);
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
  const activeSessionId = useRef(session?.id);
  activeSessionId.current = session?.id;
  const workspaceRequest = useRef(0);
  const [workspaceState, setWorkspaceState] = useState<LoadState>(INITIAL_LOAD);
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [candidateQuery, setCandidateQuery] = useState('');
  const [retrievalMode, setRetrievalMode] = useState<RetrievalMode>('sparse');
  const [retrievalTopK, setRetrievalTopK] = useState<RetrievalTopK>(5);
  const [candidateState, setCandidateState] = useState<LoadState>(INITIAL_LOAD);
  const [candidateAddingId, setCandidateAddingId] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [manualSearchHits, setManualSearchHits] = useState<SearchHit[]>([]);
  const [searchNotice, setSearchNotice] = useState<string | null>(null);
  const [searchState, setSearchState] = useState<LoadState>(INITIAL_LOAD);
  const [searchSessionId, setSearchSessionId] = useState<string | null>(null);
  const [flashSessionId, setFlashSessionId] = useState<string | null>(null);
  const flashEnabled = flashSessionId === session?.id;
  const [investigationQuery, setInvestigationQuery] = useState('');
  const [investigationState, setInvestigationState] = useState<LoadState>(INITIAL_LOAD);
  const [pausePendingSessions, setPausePendingSessions] = useState<Set<string>>(() => new Set());
  const pausePendingRef = useRef<Set<string>>(new Set());
  const investigationPendingRef = useRef(false);
  const draftSessionIdsRef = useRef<Set<string>>(new Set());
  const [actionError, setActionError] = useState<string | null>(null);
  const [capacityUpdating, setCapacityUpdating] = useState(false);
  const [scopeBusy, setScopeBusy] = useState(false);
  const scopePending = useRef(false);
  const [removingItemId, setRemovingItemId] = useState<string | null>(null);
  const [previewFile, setPreviewFile] = useState<TreeEntry | WorkspaceItem | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [previewHit, setPreviewHit] = useState<SearchHit>();
  const [previewState, setPreviewState] = useState<LoadState>(INITIAL_LOAD);
  const [previewAddState, setPreviewAddState] = useState<LoadState>(INITIAL_LOAD);
  const [directoryAdmission, setDirectoryAdmission] = useState<{ path: string; name: string; plan: DirectoryAdmissionPlan | null; state: LoadState; submitting: boolean; selectedRemoveIds: Set<string> } | null>(null);
  const [selectedEvidence, setSelectedEvidence] = useState<string | null>(null);
  const m2 = useM2Session(session?.id, (nextSession, nextWorkspace) => {
    if (activeSessionId.current !== nextSession.id) return;
    workspaceRequest.current += 1;
    setSession(nextSession);
    setWorkspace(current => current?.session_id === nextWorkspace.session_id && current.revision > nextWorkspace.revision ? current : nextWorkspace);
    setWorkspaceState(ready());
    setSessions((current) => {
      const index = current.findIndex((item) => item.id === nextSession.id);
      if (index < 0) return [nextSession, ...current];
      if (current[index] === nextSession) return current;
      const updated = [...current];
      updated[index] = nextSession;
      return updated;
    });
  });
  const showEvidence = (id: string) => {
    setSelectedEvidence(id);
    setInspectorTab('evidence');
    if (rightOverlay) setMobilePanel('right');
    else setShowRight(true);
  };

  useEffect(() => {
    const snapshot = m2.state;
    if (!session || !snapshot || snapshot.session.id !== session.id) return;
    const hasUserQuestion = snapshot.messages.messages.some((message) => message.role === 'user');
    if (hasUserQuestion || snapshot.current_run || session.title !== '新的研究') {
      draftSessionIdsRef.current.delete(session.id);
    }
  }, [m2.state, session]);

  useEffect(() => {
    setMobilePanel(null);
  }, [leftOverlay, rightOverlay]);

  const refreshHealth = useCallback(() => {
    const controller = new AbortController();
    setHealthStatus('checking');
    getHealth(controller.signal)
      .then((health) => {
        if (health.ok !== true || health.data === null) throw new Error(t("后端健康检查未返回有效结果"));
        setHealthStatus('connected');
        setHealthVersion(typeof health.data.version === 'string' ? health.data.version : null);
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted && !isAbortError(error)) {
          setHealthStatus('unavailable');
          setHealthVersion(null);
        }
      });
    return () => controller.abort();
  }, []);

  useEffect(() => refreshHealth(), [refreshHealth]);

  useEffect(() => {
    const controller = new AbortController();
    setBootstrap(loading());
    setContextError(null);
    getProjects(controller.signal)
      .then(async (projects) => {
        const firstProject = projects[0] ?? null;
        setProject(firstProject);
        if (!firstProject) {
          setSources([]);
          setSessions([]);
          setSession(null);
          setBootstrap(ready());
          return;
        }
        const [projectSources, projectSessions] = await Promise.all([
          getSources(firstProject.id, controller.signal),
          getSessions(firstProject.id, controller.signal),
        ]);
        if (controller.signal.aborted) return;
        const initialSession = await createSession(firstProject.id, 'native', controller.signal);
        if (controller.signal.aborted) {
          void deleteSession(initialSession.id, revisionOf(initialSession)).catch(() => {});
          return;
        }
        draftSessionIdsRef.current.add(initialSession.id);
        setSources(projectSources);
        setSessions([initialSession, ...projectSessions.filter((item) => item.id !== initialSession.id)]);
        setSession(initialSession);
        setBootstrap(ready());
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted && !isAbortError(error)) {
          setBootstrap(failed(error));
          setContextError(errorMessage(error));
        }
      });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const sourceId = source?.id;
    const projectId = source?.project_id;
    setIndexStatus(null);
    setIndexStatusError(false);
    if (!sourceId || !projectId) return;
    const controller = new AbortController();
    const { signal } = controller;
    let generation = source.scan_generation;
    let timer: number;
    const refresh = async () => {
      try {
        const next = await request<IndexStatus>(`/sources/${sourceId}/index-status`, { signal });
        if (signal.aborted) return;
        // A source can keep its ID while its root changes. Refresh the label with the tree.
        if (next.scan.generation !== generation) {
          const updated = await getSources(projectId, signal);
          if (signal.aborted) return;
          setSources(updated);
          generation = updated[0]?.scan_generation;
        }
        setIndexStatus(next);
        setIndexStatusError(false);
      } catch {
        if (!signal.aborted) setIndexStatusError(true);
      } finally {
        if (!signal.aborted) timer = window.setTimeout(refresh, 2000);
      }
    };
    void refresh();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [source?.id, source?.project_id]);

  const refreshWorkspace = useCallback(async (sessionId: string, signal?: AbortSignal, silent = false) => {
    if (activeSessionId.current !== sessionId) return null;
    const requestSequence = ++workspaceRequest.current;
    if (!silent) setWorkspaceState(loading());
    try {
      const nextWorkspace = await getWorkspace(sessionId, signal);
      if (signal?.aborted || activeSessionId.current !== sessionId || requestSequence !== workspaceRequest.current) return null;
      if (nextWorkspace.session_id !== sessionId) throw new Error(t("工作区属于其他会话，已忽略迟到结果"));
      setWorkspace(current => current?.session_id === sessionId && current.revision > nextWorkspace.revision ? current : nextWorkspace);
      setWorkspaceState(ready());
      return nextWorkspace;
    } catch (error: unknown) {
      if (signal?.aborted || activeSessionId.current !== sessionId || requestSequence !== workspaceRequest.current) return null;
      if (!isAbortError(error)) {
        if (!silent) setWorkspace(null);
        setWorkspaceState(failed(error));
      }
      return null;
    }
  }, []);

  useEffect(() => {
    setFlashSessionId(null);
    setSearchSessionId(session?.id ?? null);
    setCandidates([]);
    setSearchQuery('');
    setManualSearchHits([]);
    setSearchNotice(null);
    setSearchState(INITIAL_LOAD);
    setActionError(null);
    if (!session) {
      setWorkspace(null);
      setWorkspaceState(INITIAL_LOAD);
      return;
    }
    const controller = new AbortController();
    void refreshWorkspace(session.id, controller.signal);
    return () => controller.abort();
  }, [refreshWorkspace, session?.id]);

  const rgHits = useMemo(() => {
    const calls = new Set<unknown>();
    const savedRequests = new Set<unknown>();
    const savedHits = [...m2.events].reverse().flatMap(event => {
      if (event.session_id && event.session_id !== session?.id) return [];
      if (event.type !== 'tool.completed' || event.payload.tool !== 'workspace.rg') return [];
      const eventKey = event.payload.tool_call_id ?? event.event_id ?? event.seq;
      if (calls.has(eventKey)) return [];
      calls.add(eventKey);
      savedRequests.add(event.request_id);
      const trace = event.payload.trace;
      if (!trace || typeof trace !== 'object') return [];
      const value = trace as Record<string, unknown>;
      const rawHits = Array.isArray(value.hits) ? value.hits : [];
      return rawHits.filter((hit): hit is Record<string, unknown> => !!hit && typeof hit === 'object').map((hit) => ({
        ...hit,
        actor: event.actor,
        search_query: value.query,
        search_batch_id: event.request_id ?? eventKey,
        search_tool: event.payload.tool,
      } as SearchHit));
    });
    const pending = searchSessionId === session?.id
      ? manualSearchHits.filter(hit => !savedRequests.has(hit.search_batch_id)) : [];
    return [...pending, ...savedHits].slice(0, 200);
  }, [manualSearchHits, m2.events, searchSessionId, session?.id]);

  const refreshSessionList = useCallback(async (sessionId: string) => {
    if (!project) return;
    try {
      const nextSessions = await getSessions(project.id);
      setSessions(nextSessions);
      const updated = nextSessions.find((item) => item.id === sessionId);
      if (updated && activeSessionId.current === sessionId) setSession(updated);
    } catch {
      // A successful mutation still has a valid local view; the next normal
      // reload will reconcile metadata if this optional refresh is unavailable.
    }
  }, [project]);

  const discardDraftSession = useCallback(async (target: Session | null) => {
    if (!target || !draftSessionIdsRef.current.has(target.id)) return;
    if (investigationPendingRef.current && activeSessionId.current === target.id) return;
    const savedWorkspace = await getWorkspace(target.id);
    if (savedWorkspace.revision > 0 || savedWorkspace.items.length > 0 || savedWorkspace.directory_scopes?.length) {
      draftSessionIdsRef.current.delete(target.id);
      return;
    }
    draftSessionIdsRef.current.delete(target.id);
    setDiscardingSessionIds((current) => new Set(current).add(target.id));
    try {
      await Promise.all([
        deleteSession(target.id, revisionOf(target)),
        new Promise((resolve) => window.setTimeout(resolve, 180)),
      ]);
      setSessions((current) => current.filter((item) => item.id !== target.id));
    } catch (error) {
      draftSessionIdsRef.current.add(target.id);
      throw error;
    } finally {
      setDiscardingSessionIds((current) => {
        const next = new Set(current);
        next.delete(target.id);
        return next;
      });
    }
  }, []);

  useEffect(() => {
    const discardOnExit = () => {
      if (!session || !draftSessionIdsRef.current.has(session.id) || investigationPendingRef.current) return;
      if (workspace?.session_id === session.id && (workspace.revision > 0 || workspace.items.length || workspace.directory_scopes?.length)) return;
      void deleteSession(session.id, revisionOf(session), undefined, true).catch(() => {});
    };
    window.addEventListener('pagehide', discardOnExit);
    return () => window.removeEventListener('pagehide', discardOnExit);
  }, [session, workspace]);

  const createNewSession = useCallback(async () => {
    if (!project || creatingSession) return;
    setCreatingSession(true);
    setNewSessionError(null);
    try {
      await discardDraftSession(session);
      const next = await createSession(project.id, 'native');
      draftSessionIdsRef.current.add(next.id);
      setSessions((current) => [next, ...current.filter((item) => item.id !== next.id)]);
      setSession(next);
    } catch (error: unknown) {
      setNewSessionError(errorMessage(error));
    } finally {
      setCreatingSession(false);
    }
  }, [creatingSession, discardDraftSession, project, session]);

  const selectSession = useCallback(async (next: Session) => {
    if (next.id === session?.id) return;
    const previous = session;
    setSessions((current) => current.some((item) => item.id === next.id) ? current : [next, ...current]);
    setSession(next);
    setInvestigationState(INITIAL_LOAD);
    try {
      await discardDraftSession(previous);
    } catch (error: unknown) {
      setActionError(errorMessage(error));
    }
  }, [discardDraftSession, session]);

  const confirmDeleteSession = useCallback(async () => {
    if (!sessionToDelete || deletingSession) return;
    setDeletingSession(true);
    setSessionDeleteError(null);
    try {
      await deleteSession(sessionToDelete.id, sessionToDelete.revision);
      draftSessionIdsRef.current.delete(sessionToDelete.id);
      setSessions((current) => current.filter((item) => item.id !== sessionToDelete.id));
      setSession((current) => current?.id === sessionToDelete.id ? sessions.find((item) => item.id !== sessionToDelete.id) ?? null : current);
      setSessionToDelete(null);
    } catch (error: unknown) {
      setSessionDeleteError(errorMessage(error));
    } finally {
      setDeletingSession(false);
    }
  }, [deletingSession, sessionToDelete, sessions]);

  const reloadContext = useCallback(async (sessionId: string) => {
    await Promise.all([refreshWorkspace(sessionId, undefined, true), refreshSessionList(sessionId)]);
  }, [refreshSessionList, refreshWorkspace]);

  const refreshTree = useCallback(async (sourceId: string, signal?: AbortSignal) => {
    setTreeState(loading());
    try {
      const nextTree = await getSourceTree(sourceId, { path: '', depth: 0 }, signal);
      if (signal?.aborted) return;
      setTree(nextTree);
      setTreeState(ready());
    } catch (error: unknown) {
      if (!signal?.aborted && !isAbortError(error)) {
        setTree({ entries: [] });
        setTreeState(failed(error));
      }
    }
  }, []);

  useEffect(() => {
    if (!source) {
      setTree({ entries: [] });
      setTreeState(INITIAL_LOAD);
      return;
    }
    const controller = new AbortController();
    void refreshTree(source.id, controller.signal);
    return () => controller.abort();
  }, [refreshTree, source?.id, indexStatus?.scan.generation ?? source?.scan_generation]);

  const loadTreeDirectory = useCallback(async (path: string): Promise<SourceTreePage> => {
    if (!source) return { entries: [] };
    return getSourceTree(source.id, { path, depth: 0 });
  }, [source]);

  const selectResearchScope = useCallback(async (targets: ScopeTarget[]): Promise<boolean> => {
    if (!session || !source || !workspace || workspace.session_id !== session.id || session.status === 'running' || scopePending.current || m2.replay || m2.state?.recovery_error) return false;
    scopePending.current = true;
    setScopeBusy(true);
    setActionError(null);
    try {
      await callTool(session.id, 'workspace.scope', {
        expected_revision: workspace.revision, source_id: source.id, targets: targets.map(target => ({ ...target, source_id: target.source_id ?? source.id })), recursive: true, replace: true,
      });
      await reloadContext(session.id);
      return activeSessionId.current === session.id;
    } catch (error: unknown) {
      if (activeSessionId.current === session.id) {
        const details = error instanceof ApiError ? error.detail?.details as Record<string, unknown> | undefined : undefined;
        setActionError(errorMessage(error) + (typeof details?.relative_path === 'string' ? ` · ${details.relative_path}` : ''));
      }
      return false;
    } finally {
      scopePending.current = false;
      setScopeBusy(false);
    }
  }, [m2.replay, m2.state?.recovery_error, reloadContext, session, source, workspace]);

  const openDirectoryAdmission = useCallback(async (path: string, name: string) => {
    if (!session || !source || !workspace || m2.replay || m2.state?.recovery_error) return;
    setDirectoryAdmission({ path, name, plan: null, state: loading(), submitting: false, selectedRemoveIds: new Set() });
    try {
      const plan = await getDirectoryAdmissionPlan(session.id, source.id, path);
      setDirectoryAdmission((current) => current?.path === path ? { ...current, plan, state: ready() } : current);
    } catch (error: unknown) {
      setDirectoryAdmission((current) => current?.path === path ? { ...current, state: failed(error) } : current);
    }
  }, [m2.replay, m2.state?.recovery_error, session, source, workspace]);

  const refreshDirectoryAdmission = useCallback(async () => {
    if (!directoryAdmission || !session || !source) return;
    const { path } = directoryAdmission;
    setDirectoryAdmission((current) => current ? { ...current, state: loading(), plan: null, selectedRemoveIds: new Set() } : current);
    try {
      const plan = await getDirectoryAdmissionPlan(session.id, source.id, path);
      setDirectoryAdmission((current) => current?.path === path ? { ...current, plan, state: ready() } : current);
    } catch (error: unknown) {
      setDirectoryAdmission((current) => current?.path === path ? { ...current, state: failed(error) } : current);
    }
  }, [directoryAdmission, session, source]);

  const submitDirectoryAdmission = useCallback(async () => {
    if (!directoryAdmission?.plan || !session || !source) return;
    const { plan, selectedRemoveIds } = directoryAdmission;
    setDirectoryAdmission((current) => current ? { ...current, submitting: true, state: ready() } : current);
    try {
      await addDirectoryToWorkspace(session.id, source.id, plan, [...selectedRemoveIds]);
      await reloadContext(session.id);
      setDirectoryAdmission(null);
    } catch (error: unknown) {
      setDirectoryAdmission((current) => current ? { ...current, submitting: false, state: failed(error) } : current);
    }
  }, [directoryAdmission, reloadContext, session, source]);

  const openPreview = useCallback(async (entry: TreeEntry | WorkspaceItem, hit?: SearchHit) => {
    const file = 'file_id' in entry && entry.file_id ? entry : null;
    const fileSourceId = file && 'source_id' in file && typeof file.source_id === 'string' ? file.source_id : null;
    const hitSourceId = typeof hit?.resource_ref?.source_id === 'string' ? hit.resource_ref.source_id : null;
    const sourceId = fileSourceId || hitSourceId || source?.id;
    if (!sourceId || !file?.file_id) return;
    setPreviewFile({ ...entry, source_id: sourceId });
    setPreviewHit(hit);
    setPreview(null);
    setPreviewState(loading());
    setPreviewAddState(INITIAL_LOAD);
    if (isSourceImage(file.relative_path ?? '')) {
      setPreviewState(ready());
      return;
    }
    try {
      const nextPreview = await getPreview(sourceId, file.file_id);
      setPreview(nextPreview);
      setPreviewState(ready());
    } catch (error: unknown) {
      setPreviewState(failed(error));
    }
  }, [source]);

  const closePreview = useCallback(() => {
    setPreviewFile(null);
    setPreview(null);
    setPreviewHit(undefined);
    setPreviewState(INITIAL_LOAD);
    setPreviewAddState(INITIAL_LOAD);
  }, []);

  const addPreviewToWorkspace = useCallback(async () => {
    const file = preview?.file;
    if (!session || !workspace || !file?.file_id || !file.content_hash || file.status !== 'valid' || m2.replay) return;
    setPreviewAddState(loading());
    try {
      await callTool(session.id, 'workspace.add', {
        expected_revision: workspace.revision,
        items: [{ type: 'file', file_id: file.file_id, expected_version: file.content_hash }],
        reason: '用户从资料源预览中加入',
      });
      await reloadContext(session.id);
      setPreviewAddState(ready());
    } catch (error: unknown) {
      setPreviewAddState(failed(error));
    }
  }, [m2.replay, preview, reloadContext, session, workspace]);

  const searchCandidates = useCallback(async () => {
    if (!session || !source || !candidateQuery.trim()) return;
    setCandidateState(loading());
    setActionError(null);
    try {
      const result = await searchSourceForHuman(session.id, source.id, retrievalMode, candidateQuery.trim(), retrievalTopK);
      const nextCandidates = Array.isArray(result.candidates) ? result.candidates as Candidate[] : [];
      setCandidates(nextCandidates);
      setCandidateState(ready());
    } catch (error: unknown) {
      setCandidates([]);
      setCandidateState(failed(error));
      setActionError(errorMessage(error));
    }
  }, [candidateQuery, session, source, retrievalMode, retrievalTopK]);

  const addCandidateToWorkspace = useCallback(async (candidate: Candidate) => {
    const file = candidateFile(candidate);
    if (!session || !workspace || !file?.file_id || !file.content_hash || candidateAddingId) return;
    setCandidateAddingId(candidate.id);
    setActionError(null);
    try {
      await callTool(session.id, 'workspace.add', {
        expected_revision: workspace.revision,
        items: [{ type: 'file', file_id: file.file_id, expected_version: file.content_hash }],
        reason: '用户从资料源检索结果中加入',
      });
      setCandidates((current) => current.map((item) => item.id === candidate.id ? { ...item, admitted: true } : item));
      await reloadContext(session.id);
    } catch (error: unknown) {
      setActionError(errorMessage(error));
    } finally {
      setCandidateAddingId(null);
    }
  }, [candidateAddingId, reloadContext, session, workspace]);

  const removeWorkspaceItem = useCallback(async (item: WorkspaceItem) => {
    if (!session || !workspace || removingItemId) return;
    setActionError(null);
    setRemovingItemId(item.id);
    const started = performance.now();
    try {
      await callTool(session.id, 'workspace.remove', {
        expected_revision: workspace.revision,
        item_ids: [item.id],
        reason: '用户主动从工作区移出',
      });
      const remaining = 180 - (performance.now() - started);
      if (remaining > 0) await new Promise((resolve) => window.setTimeout(resolve, remaining));
      await reloadContext(session.id);
    } catch (error: unknown) {
      setActionError(errorMessage(error));
    } finally {
      setRemovingItemId(null);
    }
  }, [reloadContext, removingItemId, session, workspace]);

  const runWorkspaceSearch = useCallback(async () => {
    if (!session || !searchQuery.trim()) return;
    const query = searchQuery.trim();
    setSearchState(loading());
    setActionError(null);
    try {
      const requestId = newRequestId();
      const result = await callTool(session.id, 'workspace.rg', {
        pattern: query,
        regex: true,
        case_sensitive: false,
        context_lines: 1,
        limit: 100,
        max_chars: 12_000,
      }, requestId);
      if (activeSessionId.current !== session.id) return;
      const nextHits = Array.isArray(result.hits) ? (result.hits as SearchHit[]).map((hit) => ({ ...hit, actor: hit.actor ?? { kind: 'human' }, search_query: query, search_batch_id: requestId })) : [];
      if (nextHits.length) {
        setSearchSessionId(session.id);
        setManualSearchHits((current) => [...nextHits, ...current].slice(0, 200));
        setSearchNotice(null);
      } else {
        setSearchNotice(t("工作区中未找到“{0}”。下方保留之前的检索结果。", [query]));
      }
      setSearchState(ready());
    } catch (error: unknown) {
      if (activeSessionId.current !== session.id) return;
      setSearchNotice(null);
      setSearchState(failed(error));
      setActionError(errorMessage(error));
    }
  }, [searchQuery, session]);

  const adjustCapacity = useCallback(async (delta: number) => {
    if (!session || !workspace || capacityUpdating) return;
    const current = workspace.budget.file_capacity;
    const next = current + delta;
    if (next < 1 || next < getCurrentWorkspaceFileCount(workspace)) return;
    setActionError(null);
    setCapacityUpdating(true);
    try {
      const updated = await updateBudgets(session.id, revisionOf(session), { file_capacity: next });
      setSession(updated.session);
      setWorkspace(updated.workspace);
      setWorkspaceState(ready());
    } catch (error: unknown) {
      setActionError(errorMessage(error));
    } finally {
      setCapacityUpdating(false);
    }
  }, [capacityUpdating, session, workspace]);

  const submitInvestigation = useCallback(async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const query = investigationQuery.trim();
    if (!session || session.status === 'running' || !query || investigationPendingRef.current || scopePending.current) return;
    investigationPendingRef.current = true;
    setInvestigationState(loading());
    setActionError(null);
    try {
      let revision = revisionOf(session);
      if (source && workspace?.session_id === session.id && !workspace.scope_locked && !(workspace.directory_scopes?.length)) {
        await callTool(session.id, 'workspace.scope', {
          expected_revision: workspace.revision, source_id: source.id, path: '', recursive: true, replace: true,
        });
        const refreshed = await m2.refresh();
        if (!refreshed || activeSessionId.current !== session.id) return;
        revision = refreshed.session.revision;
      }
      await control(session.id, 'messages', revision, { content: query, ...(flashEnabled ? { mode: 'flash' } : {}) });
      draftSessionIdsRef.current.delete(session.id);
      setInvestigationQuery((current) => current.trim() === query ? '' : current);
      await m2.refresh();
      setInvestigationState(ready());
    } catch (error: unknown) {
      setInvestigationState(failed(error));
      setActionError(errorMessage(error));
    } finally {
      investigationPendingRef.current = false;
    }
  }, [flashEnabled, investigationQuery, m2.refresh, session, source, workspace]);

  const pauseInvestigation = useCallback(async () => {
    if (!session || session.status !== 'running' || pausePendingRef.current.has(session.id)) return;
    const sessionId = session.id;
    pausePendingRef.current.add(sessionId);
    setPausePendingSessions((current) => new Set(current).add(sessionId));
    setActionError(null);
    try {
      await control(sessionId, 'stop', revisionOf(session));
      await m2.refresh();
    } catch (error: unknown) {
      setActionError(errorMessage(error));
      try { await m2.refresh(); } catch { /* Keep the stop error visible. */ }
    } finally {
      pausePendingRef.current.delete(sessionId);
      setPausePendingSessions((current) => {
        const next = new Set(current);
        next.delete(sessionId);
        return next;
      });
    }
  }, [m2.refresh, session]);

  const closeMobilePanel = useCallback(() => setMobilePanel(null), []);
  const togglePanel = useCallback((panel: Panel) => {
    if (panel === 'left' ? leftOverlay : rightOverlay) {
      setMobilePanel((current) => (current === panel ? null : panel));
      return;
    }
    if (panel === 'left') setShowLeft((open) => !open);
    else setShowRight((open) => !open);
  }, [leftOverlay, rightOverlay]);

  const contextReady = bootstrap.status === 'ready';
  const appError = contextError ?? (bootstrap.status === 'error' ? bootstrap.error : null);

  return (
    <div
      data-ui-language={uiLocale}
      className={`app-shell${leftOpen ? '' : ' left-collapsed'}${rightOpen ? '' : ' right-collapsed'}${mobilePanel ? ' mobile-panel-open' : ''}`}
      style={{ '--left-width': `${leftWidth}px`, '--right-width': `${rightWidth}px` } as CSSProperties}
    >
      <button
      className="mobile-backdrop"
      type="button"
      aria-label={t("关闭侧边面板")}
      onPointerDown={closeMobilePanel}
      tabIndex={mobilePanel ? 0 : -1}
      />

      <LeftRail
        activeTab={leftTab}
        isOpen={leftOpen || mobilePanel === 'left'}
        mobileOpen={mobilePanel === 'left'}
        source={source}
        indexStatus={indexStatus}
        indexStatusError={indexStatusError}
        sources={sources}
        sessions={sessions}
        discardingSessionIds={discardingSessionIds}
        selectedSession={session}
        deleteTargetId={sessionToDelete?.id ?? null}
        tree={tree}
        treeState={treeState}
        workspace={workspace}
        scopeBusy={scopeBusy}
        scopeControl={session ? <fieldset className="rail-scope-boundary control-boundary" disabled={!!m2.replay || !!m2.state?.recovery_error}>
          <ResearchScopePicker key={session.id} source={source} workspace={workspace?.session_id === session.id ? workspace : null} entries={tree.entries} onLoadDirectory={loadTreeDirectory} busy={scopeBusy} disabled={!!m2.replay || !!m2.state?.recovery_error} visible={leftTab === 'files' && (leftOpen || mobilePanel === 'left')} saveError={actionError} started={!!workspace?.scope_locked || !!m2.state?.messages.messages.some(message => message.role === 'user')} locked={session.status === 'running' || investigationState.status === 'loading'} onSelect={selectResearchScope} />
        </fieldset> : null}
        bootstrap={bootstrap}
        onTabChange={setLeftTab}
        onSessionSelect={(next) => { void selectSession(next); }}
        onPreview={openPreview}
        onRetryTree={() => source && void refreshTree(source.id)}
        onLoadTreeDirectory={loadTreeDirectory}
        onAddDirectory={(path, name) => void openDirectoryAdmission(path, name)}
        onSelectDirectory={(path) => void selectResearchScope([{ path }]).then(selected => { if (selected) setInspectorTab('workspace'); })}
        canAddDirectory={!!session && !!workspace && !m2.replay && !m2.state?.recovery_error}
        onNewSession={() => void createNewSession()}
        onDeleteSession={(target) => { setSessionToDelete(target); setSessionDeleteError(null); }}
        creatingSession={creatingSession}
        newSessionError={newSessionError}
        onClose={closeMobilePanel}
        onResize={setLeftWidth}
      />

      <main ref={mainRef} className="main-column">
        <header className={compactHeader ? 'topbar compact' : 'topbar'}>
          <div className="topbar-leading">
            <button
              className="icon-button panel-toggle"
              type="button"
              aria-label={leftOpen || mobilePanel === 'left' ? t("隐藏文件与会话面板") : t("显示文件与会话面板")}
              aria-pressed={!(leftOpen || mobilePanel === 'left')}
              title={leftOpen || mobilePanel === 'left' ? t("隐藏文件与会话面板") : t("显示文件与会话面板")}
              onClick={() => togglePanel('left')}
            >
              <PanelIcon />
            </button>
            <span className="breadcrumb">{t("会话 /")}</span>
            <span className="session-title" title={session ? sessionTitle(session.title) : t("尚未选择会话")}>{session ? sessionTitle(session.title) : t("尚未选择会话")}</span>
          </div>
          <div className="topbar-actions">
            <ModelConnection backend={session?.backend ?? 'native'} healthStatus={healthStatus} session={session} onSelected={(next) => {
              setSession((current) => current?.id === next.id ? next : current);
              setSessions((current) => current.map((item) => item.id === next.id ? next : item));
              if (activeSessionId.current === next.id) void m2.refresh();
            }} />
            <HealthPill status={healthStatus} version={healthVersion} onRetry={refreshHealth} />
            <button
              className="icon-button panel-toggle"
              type="button"
              aria-label={rightOpen || mobilePanel === 'right' ? t("隐藏智能体活动面板") : t("显示智能体活动面板")}
              aria-pressed={!(rightOpen || mobilePanel === 'right')}
              title={rightOpen || mobilePanel === 'right' ? t("隐藏智能体活动面板") : t("显示智能体活动面板")}
              onClick={() => togglePanel('right')}
            >
              <ActivityIcon />
            </button>
          </div>
        </header>
        {appError ? (
          <div className="app-alert" role="alert">
            <span>{uiMessage(appError)}</span>
            <button type="button" className="text-button" onClick={() => setContextError(null)}>{t("关闭提示")}</button>
          </div>
        ) : null}

        {session ? (
          <>
            <div className="conversation-scroll" aria-label={t("研究对话")}>
              <div className="conversation-thread">
                <SessionHistory sid={session.id} m2={m2} selectedEvidence={selectedEvidence} onEvidence={showEvidence} />
              </div>
            </div>
            <fieldset className="composer-boundary control-boundary" disabled={!!m2.replay || !!m2.state?.recovery_error}>
              <QuestionComposer
                flashEnabled={flashEnabled}
                onToggleFlash={() => setFlashSessionId(flashEnabled ? null : session.id)}
                scopeBusy={scopeBusy}
                query={investigationQuery}
                onQueryChange={setInvestigationQuery}
                onSubmit={submitInvestigation}
                onPause={() => void pauseInvestigation()}
                running={session.status === 'running'}
                pausing={pausePendingSessions.has(session.id) || (m2.state?.session.id === session.id && m2.state?.current_run?.status === 'stopping')}
                state={investigationState}
              />
            </fieldset>
          </>
        ) : (
          <section className="empty-session" aria-labelledby="empty-session-title">
            <div className="empty-session-mark" aria-hidden="true"><LycheeMark /></div>
            <h1 id="empty-session-title">{t("尚未选择会话")}</h1>
            <p>
              {bootstrap.status === 'loading'
                ? t("正在恢复项目、资料源与已有会话。")
                : t("选择已有会话或新建研究。只有明确加入工作区的文件，智能体才能读取正文。")}
            </p>
            <div className="connection-card" aria-live="polite">
              <HealthStatusIcon status={healthStatus} />
              <div>
                <strong>{healthLabel(healthStatus)}</strong>
                <span>{healthDescription(healthStatus)}</span>
              </div>
              {healthStatus === 'unavailable' ? <button className="text-button" type="button" onClick={refreshHealth}>{t("重试")}</button> : null}
            </div>
          </section>
        )}

        <footer className="privacy-note">
          <ShieldIcon />
          <span>{t("预览与目录统计不改变工作区；设为检索范围只保存文件夹。智能体读取正文前，必须先将命中文件加入工作区。")}</span>
        </footer>
      </main>

      <Inspector
        activeTab={inspectorTab}
        indexStatus={indexStatus}
        indexStatusError={indexStatusError}
        m2={m2}
        selectedEvidence={selectedEvidence}
        isOpen={rightOpen || mobilePanel === 'right'}
        mobileOpen={mobilePanel === 'right'}
        source={source}
        session={session}
        workspace={workspace}
        workspaceState={workspaceState}
        candidates={candidates}
        retrievalMode={retrievalMode}
        retrievalTopK={retrievalTopK}
        onRetrievalMode={setRetrievalMode}
        onRetrievalTopK={setRetrievalTopK}
        candidateQuery={candidateQuery}
        candidateState={candidateState}
        searchQuery={searchQuery}
        rgHits={rgHits}
        onlySourceId={sources.length === 1 ? sources[0].id : undefined}
        searchNotice={searchSessionId === session?.id ? searchNotice : null}
        searchState={searchState}
        actionError={actionError}
        onTabChange={setInspectorTab}
        onCandidateQueryChange={setCandidateQuery}
        onCandidateSearch={() => void searchCandidates()}
        candidateAddingId={candidateAddingId}
        onCandidateAdd={(candidate) => void addCandidateToWorkspace(candidate)}
        onRemove={removeWorkspaceItem}
        removingItemId={removingItemId}
        onPreview={openPreview}
        onSearchQueryChange={setSearchQuery}
        onWorkspaceSearch={() => void runWorkspaceSearch()}
        onDismissSearchNotice={() => setSearchNotice(null)}
        onAdjustCapacity={(delta) => void adjustCapacity(delta)}
        capacityUpdating={capacityUpdating}
        onClose={closeMobilePanel}
        onResize={setRightWidth}
      />

      {previewFile ? (
        <PreviewDialog
          entry={previewFile}
          preview={preview}
          hit={previewHit}
          state={previewState}
          addState={previewAddState}
          canAdd={!!session && workspace?.session_id === session.id && !m2.replay && !m2.state?.recovery_error && !!preview?.file.content_hash && preview?.file.status === 'valid' && !workspace.items.some((item) => item.file_id === preview?.file.file_id)}
          workspace={workspace?.session_id === session?.id ? workspace : null}
          defaultSourceId={source?.id}
          onAdd={() => void addPreviewToWorkspace()}
          onClose={closePreview}
        />
      ) : null}
      {directoryAdmission ? <DirectoryAdmissionDialog
        name={directoryAdmission.name}
        path={directoryAdmission.path}
        plan={directoryAdmission.plan}
        state={directoryAdmission.state}
        submitting={directoryAdmission.submitting}
        workspace={workspace}
        selectedRemoveIds={directoryAdmission.selectedRemoveIds}
        onToggleRemove={(id) => setDirectoryAdmission((current) => {
          if (!current) return current;
          const next = new Set(current.selectedRemoveIds);
          if (next.has(id)) next.delete(id); else next.add(id);
          return { ...current, selectedRemoveIds: next };
        })}
        onRefresh={() => void refreshDirectoryAdmission()}
        onSubmit={() => void submitDirectoryAdmission()}
        onClose={() => setDirectoryAdmission(null)}
      /> : null}
      {sessionToDelete ? <DeleteSessionDialog session={sessionToDelete} error={sessionDeleteError} deleting={deletingSession} onClose={() => setSessionToDelete(null)} onDelete={() => void confirmDeleteSession()} /> : null}
    </div>
  );
}

function candidateFileFromEntry(entry: TreeEntry | WorkspaceItem): FileView | null {
  if (!entry.file_id) return null;
  return {
    file_id: entry.file_id,
    source_id: 'source_id' in entry && entry.source_id ? entry.source_id : '',
    relative_path: entry.relative_path ?? entry.file_id,
    content_hash: 'version' in entry ? entry.version ?? null : null,
  };
}

function ResearchScopePicker({ source, workspace, entries, onLoadDirectory, busy, disabled, visible, saveError, started, locked, onSelect }: {
  source: Source | null; workspace: Workspace | null; entries: TreeEntry[];
  onLoadDirectory: (path: string) => Promise<SourceTreePage>;
  busy: boolean; disabled: boolean; visible: boolean; saveError: string | null; started: boolean; locked: boolean; onSelect: (targets: ScopeTarget[]) => Promise<boolean>;
}) {
  const [open, setOpen] = useState(false);
  const [selection, setSelection] = useState<ScopeTarget[]>([]);
  const [saveFailed, setSaveFailed] = useState(false);
  const [width, setWidth] = useState(420);
  const [height, setHeight] = useState(360);
  const [placement, setPlacement] = useState<{ left: number; top: number; maxWidth: number; maxHeight: number } | null>(null);
  const host = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const popover = useRef<HTMLDivElement>(null);
  const resizeStart = useRef<{ pointerId: number; x: number; y: number; width: number; height: number } | null>(null);
  const scopes = workspace?.directory_scopes ?? [];
  const selected = scopes.filter(item => item.exclusive);
  const saved = selected.length ? selected : scopes;
  const all = !saved.length || (saved.length === 1 && !saved[0].directory_ref.relative_path && !saved[0].file_ref);
  const name = all ? t('全部语料') : saved.length === 1 ? saved[0].directory_ref.relative_path.split('/').filter(Boolean).slice(-1)[0]! : t('{0} 个位置', [saved.length]);
  const paths = saved.map(item => item.directory_ref.relative_path || source?.root_name || '').join('\n');
  useEffect(() => {
    if (!open) return;
    const dismiss = (event: PointerEvent) => {
      const target = event.target as Node;
      if (!host.current?.contains(target) && !popover.current?.contains(target)) setOpen(false);
    };
    const keydown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { setOpen(false); trigger.current?.focus(); }
    };
    document.addEventListener('pointerdown', dismiss);
    document.addEventListener('keydown', keydown);
    return () => { document.removeEventListener('pointerdown', dismiss); document.removeEventListener('keydown', keydown); };
  }, [open]);
  useEffect(() => { if (locked || disabled || !visible) setOpen(false); }, [locked, disabled, visible]);
  useLayoutEffect(() => {
    if (!open) return;
    const update = () => {
      if (!trigger.current) return;
      const rect = trigger.current.getBoundingClientRect();
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - 8));
      const top = Math.max(8, Math.min(rect.bottom + 7, window.innerHeight - 260));
      const maxWidth = Math.max(1, Math.min(840, window.innerWidth - left - 8));
      const maxHeight = Math.max(1, window.innerHeight - top - 8);
      setPlacement(previous => previous?.left === left && previous.top === top && previous.maxWidth === maxWidth && previous.maxHeight === maxHeight
        ? previous : { left, top, maxWidth, maxHeight });
    };
    update();
    window.addEventListener('resize', update);
    document.addEventListener('scroll', update, true);
    return () => { window.removeEventListener('resize', update); document.removeEventListener('scroll', update, true); };
  }, [open]);
  const minimumWidth = Math.min(280, placement?.maxWidth ?? 840);
  const renderedWidth = Math.min(placement?.maxWidth ?? 840, Math.max(minimumWidth, width));
  const minimumHeight = Math.min(260, placement?.maxHeight ?? 900);
  const renderedHeight = Math.min(placement?.maxHeight ?? 900, Math.max(minimumHeight, height));
  const resizeWidth = (next: number) => setWidth(Math.round(Math.min(placement?.maxWidth ?? 840, Math.max(minimumWidth, next))));
  const resizeHeight = (next: number) => setHeight(Math.round(Math.min(placement?.maxHeight ?? 900, Math.max(minimumHeight, next))));
  const savedTargets: ScopeTarget[] = saved.map(item => ({ source_id: item.directory_ref.source_id, path: item.directory_ref.relative_path, file_id: item.file_ref?.file_id, expected_version: item.file_ref?.version }));
  const previousTargets: ScopeTarget[] = savedTargets.length ? savedTargets : [{ source_id: source?.id, path: '' }];
  const expanded = (next: ScopeTarget[]) => !started || previousTargets.every(old =>
    (next.length ? next : [{ path: '' }]).some(item => (item.source_id ?? source?.id) === old.source_id && (item.file_id
      ? item.file_id === old.file_id && item.expected_version === old.expected_version
      : !item.path || item.path === old.path && !old.file_id || old.path.startsWith(item.path + '/'))));
  const nextSelection = (target: ScopeTarget) => !target.path && !target.file_id ? [] : selection.some(item => item.path === target.path && item.file_id === target.file_id && (item.source_id ?? source?.id) === (target.source_id ?? source?.id))
    ? selection.filter(item => !(item.path === target.path && item.file_id === target.file_id && (item.source_id ?? source?.id) === (target.source_id ?? source?.id)))
    : [...selection.filter(item => target.file_id || (item.source_id ?? source?.id) !== (target.source_id ?? source?.id) || !item.path.startsWith(target.path + '/')), target];
  const canToggle = (target: ScopeTarget, next = nextSelection(target)) => !locked && next.length <= 1000 && expanded(next) && !(started && target.path && !next.length);
  const toggle = (target: ScopeTarget, next = nextSelection(target)) => {
    if (!canToggle(target, next)) return;
    setSaveFailed(false);
    setSelection(next);
  };
  const apply = async () => {
    if (busy || disabled || locked || !expanded(selection)) return;
    if (await onSelect(selection.length ? selection : [{ path: '' }])) {
      setOpen(false);
      trigger.current?.focus();
    }
    else setSaveFailed(true);
  };
  return <div className="composer-scope" ref={host}>
    <button ref={trigger} className="composer-scope-trigger" type="button" aria-label={t('研究范围：{0}', [name])} aria-haspopup="dialog" aria-expanded={open} disabled={!source || !workspace || busy || disabled} title={(paths || source?.root_name || '') + (locked ? ` · ${t('调查正在运行，暂不可修改研究范围。')}` : '')} onClick={() => {
      setSelection(all ? [] : saved.map(item => ({ source_id: item.directory_ref.source_id, path: item.directory_ref.relative_path, file_id: item.file_ref?.file_id, expected_version: item.file_ref?.version })));
      setSaveFailed(false); setOpen(value => !value);
    }}><FolderIcon /><span>{t('研究范围')}<span className="composer-scope-name">{name}</span></span>{busy ? <span className="loading-spinner" /> : <svg className="scope-chevron" viewBox="0 0 16 16" aria-hidden="true"><path d="m4.5 6 3.5 3.5L11.5 6" /></svg>}</button>
    {open && source && placement ? createPortal(<div ref={popover} className="composer-scope-popover research-scope-popover" role="dialog" aria-label={t('选择研究范围')} style={{ left: placement.left, top: placement.top, width: renderedWidth, height: renderedHeight }}>
      <div className="composer-scope-heading"><strong>{t('研究范围')}</strong><button className="icon-button" type="button" aria-label={t('关闭研究范围选择')} onClick={() => { setOpen(false); trigger.current?.focus(); }}><CloseIcon /></button></div>
      <p>{locked ? t('调查正在运行，暂不可修改研究范围。') : started ? t('研究已开始，可以扩大范围，不能缩小。') : t('可多选目录或文件；目录包含其下全部文件。')}</p>
      <fieldset disabled={busy || disabled}><FileTree rootName={source.root_name || source.display_name} entries={entries} admittedFileIds={new Set()} totalFiles={null} onPreview={() => {}} onLoadDirectory={onLoadDirectory} onAddDirectory={() => {}} onSelectDirectory={() => {}} canAddDirectory={false} scopeSelection={{ targets: selection, sourceId: source.id, nextSelection, canToggle, toggle }} /></fieldset>
      {selection.length >= 1000 ? <p role="status">{t('最多选择 1000 个位置。')}</p> : null}
      {saveFailed ? <p className="inline-error scope-save-error" role="alert"><span>{t('研究范围未保存，原范围保持不变。')}</span>{saveError ? <small>{saveError}</small> : null}</p> : null}
      <div className="composer-scope-actions"><button className="text-button" type="button" disabled={busy || disabled || locked || !expanded([])} onClick={() => setSelection([])}>{t('恢复全部')}</button><span>{selection.length ? t('已选择 {0} 项', [selection.length]) : t('当前资料源的全部文件')}</span><button className="primary-small" type="button" disabled={busy || disabled || locked || !expanded(selection)} onClick={() => void apply()}>{busy ? t('正在保存…') : t('应用')}</button></div>
      <div className="scope-resize-handle" role="separator" aria-label={t('调整研究范围选择框宽度')} aria-orientation="vertical" aria-valuemin={minimumWidth} aria-valuemax={placement.maxWidth} aria-valuenow={Math.round(renderedWidth)} tabIndex={0} title={t('拖动或使用方向键调整宽度')} onPointerDown={event => {
        event.preventDefault(); event.currentTarget.focus();
        resizeStart.current = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, width: renderedWidth, height: renderedHeight };
        event.currentTarget.setPointerCapture?.(event.pointerId);
      }} onPointerMove={event => {
        if (resizeStart.current?.pointerId === event.pointerId) resizeWidth(resizeStart.current.width + event.clientX - resizeStart.current.x);
      }} onPointerUp={() => { resizeStart.current = null; }} onPointerCancel={() => { resizeStart.current = null; }} onLostPointerCapture={() => { resizeStart.current = null; }} onKeyDown={event => {
        const next = event.key === 'ArrowLeft' ? renderedWidth - 24 : event.key === 'ArrowRight' ? renderedWidth + 24 : event.key === 'Home' ? minimumWidth : event.key === 'End' ? placement.maxWidth : null;
        if (next !== null) { event.preventDefault(); resizeWidth(next); }
      }}><span aria-hidden="true" /></div>
      <div className="scope-resize-handle-height" role="separator" aria-label={t('调整研究范围选择框高度')} aria-orientation="horizontal" aria-valuemin={minimumHeight} aria-valuemax={placement.maxHeight} aria-valuenow={Math.round(renderedHeight)} tabIndex={0} title={t('拖动或使用方向键调整高度')} onPointerDown={event => {
        event.preventDefault(); event.currentTarget.focus();
        resizeStart.current = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, width: renderedWidth, height: renderedHeight };
        event.currentTarget.setPointerCapture?.(event.pointerId);
      }} onPointerMove={event => {
        if (resizeStart.current?.pointerId === event.pointerId) resizeHeight(resizeStart.current.height + event.clientY - resizeStart.current.y);
      }} onPointerUp={() => { resizeStart.current = null; }} onPointerCancel={() => { resizeStart.current = null; }} onLostPointerCapture={() => { resizeStart.current = null; }} onKeyDown={event => {
        const next = event.key === 'ArrowUp' ? renderedHeight - 24 : event.key === 'ArrowDown' ? renderedHeight + 24 : event.key === 'Home' ? minimumHeight : event.key === 'End' ? placement.maxHeight : null;
        if (next !== null) { event.preventDefault(); resizeHeight(next); }
      }}><span aria-hidden="true" /></div>
    </div>, document.body) : null}
  </div>;
}

function QuestionComposer({ query, onQueryChange, onSubmit, onPause, running, pausing, state, scopeBusy, flashEnabled, onToggleFlash }: {
  scopeBusy: boolean;
  flashEnabled: boolean;
  onToggleFlash: () => void;
  query: string;
  onQueryChange: (value: string) => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
  onPause: () => void;
  running: boolean;
  pausing: boolean;
  state: LoadState;
}) {
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;
    textarea.style.height = '52px';
    if (textarea.scrollHeight > textarea.clientHeight + 1) textarea.style.height = '104px';
  }, [query]);
  return <div className="composer-wrap">
    <form className="question-form" onSubmit={onSubmit}>
      <textarea
        ref={textareaRef}
        id="investigation-question"
        aria-label={t("研究问题")}
        value={query}
        onChange={(event) => onQueryChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
            event.preventDefault();
            if (!running && state.status !== 'loading') event.currentTarget.form?.requestSubmit();
          }
        }}
        placeholder={t("继续追问，或让智能体从资料源检索更多文件…")}
        rows={2}
        required
        maxLength={2000}
        disabled={state.status === 'loading' && !running}
      />
      <div className="question-form-foot">
        <button type="button" className="language-toggle composer-mode-toggle" role="switch" aria-label={t("快速模式")} aria-checked={flashEnabled} onClick={onToggleFlash}>
          <span className="language-toggle-thumb" aria-hidden="true" />
          <span className={!flashEnabled ? 'selected' : ''}>{t("智能体")}</span>
          <span className={flashEnabled ? 'selected' : ''}>{t("快速")}</span>
        </button>
        <button className={`composer-send${running ? ' pause' : ''}`} type={running ? 'button' : 'submit'} aria-label={running ? t("暂停研究") : t("发送研究问题")} title={running ? t("暂停研究") : t("发送问题")} onClick={running ? onPause : undefined} disabled={running ? pausing : scopeBusy || state.status === 'loading' || !query.trim()}>{running ? pausing ? <span className="loading-spinner" aria-hidden="true" /> : <PauseIcon /> : state.status === 'loading' ? <span className="loading-spinner" aria-hidden="true" /> : <ArrowUpIcon />}</button>
      </div>
    </form>
  </div>;
}

interface LeftRailProps {
  activeTab: LeftTab;
  isOpen: boolean;
  mobileOpen: boolean;
  source: Source | null;
  indexStatus: IndexStatus | null;
  indexStatusError: boolean;
  sources: Source[];
  sessions: Session[];
  discardingSessionIds: Set<string>;
  selectedSession: Session | null;
  deleteTargetId: string | null;
  tree: SourceTreePage;
  treeState: LoadState;
  workspace: Workspace | null;
  scopeBusy: boolean;
  scopeControl: ReactNode;
  bootstrap: LoadState;
  onTabChange: (tab: LeftTab) => void;
  onSessionSelect: (session: Session) => void;
  onPreview: (entry: TreeEntry | WorkspaceItem) => void;
  onRetryTree: () => void;
  onLoadTreeDirectory: (path: string) => Promise<SourceTreePage>;
  onAddDirectory: (path: string, name: string) => void;
  onSelectDirectory: (path: string) => void;
  canAddDirectory: boolean;
  onNewSession: () => void;
  onDeleteSession: (session: Session) => void;
  creatingSession: boolean;
  newSessionError: string | null;
  onClose: () => void;
  onResize: (width: number) => void;
}

function LeftRail({ activeTab, isOpen, mobileOpen, source, indexStatus, indexStatusError, sources, sessions, discardingSessionIds, selectedSession, deleteTargetId, tree, treeState, workspace, scopeControl, bootstrap, onTabChange, onSessionSelect, onPreview, onRetryTree, onLoadTreeDirectory, onAddDirectory, onSelectDirectory, canAddDirectory, onNewSession, onDeleteSession, creatingSession, newSessionError, onClose, onResize }: LeftRailProps) {
  const railRef = useRef<HTMLElement | null>(null);
  const tabMenuRef = useRef<HTMLDivElement | null>(null);
  const [compactTabs, setCompactTabs] = useState(false);
  const [tabMenuOpen, setTabMenuOpen] = useState(false);
  useEffect(() => {
    if (!railRef.current || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(([entry]) => setCompactTabs(entry.contentRect.width < 310));
    observer.observe(railRef.current);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    if (!tabMenuOpen) return;
    const outside = (event: PointerEvent) => { if (!tabMenuRef.current?.contains(event.target as Node)) setTabMenuOpen(false); };
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') setTabMenuOpen(false); };
    document.addEventListener('pointerdown', outside);
    document.addEventListener('keydown', escape);
    return () => { document.removeEventListener('pointerdown', outside); document.removeEventListener('keydown', escape); };
  }, [tabMenuOpen]);
  useEffect(() => { if (!compactTabs || !isOpen) setTabMenuOpen(false); }, [compactTabs, isOpen]);
  const sourceName = source?.root_name || source?.display_name || t("资料库");
  const admittedFileIds = useMemo(() => new Set(workspace?.items.flatMap((item) => item.file_id ? [item.file_id] : []) ?? []), [workspace]);
  const workspaceFiles = getCurrentWorkspaceFileCount(workspace);
  const workspaceCapacity = workspace?.budget.file_capacity ?? 0;
  const { percent: capacityPercent, band: capacityBand } = capacityUsage(workspaceFiles, workspaceCapacity);
  const fileCount = indexStatus?.scan.files;
  const indexReady = indexStatus && ([indexStatus.sparse, indexStatus.dense].every((index) =>
    index.status === 'ready' && index.pending === 0 && index.failed === 0 && index.stale_filtered === 0
  ));
  const indexSummary = indexStatus
    ? t("{0} · {1} · {2} 个文件", [indexStatus.sparse.status === 'ready' ? t("稀疏索引已就绪") : t("稀疏索引未就绪"), indexStatus.dense.status === 'ready' ? t("语义索引已就绪") : indexStatus.dense.status === 'not_configured' ? t("语义索引未配置") : t("语义索引未就绪"), typeof fileCount === 'number' ? fileCount : '—'])
    : indexStatusError ? t("索引状态不可用") : t("正在检查索引");
  const sourceSubtitle = source ? indexSummary : t("连接项目后可浏览资料源。");
  return (
    <aside ref={railRef} id="files-sessions-panel" className={`left-rail${isOpen ? ' open' : ''}${mobileOpen ? ' mobile-open' : ''}`} aria-label={t("文件与会话")} aria-hidden={!isOpen}>
      <ResizeHandle panel="left" onResize={onResize} />
      <div className="rail-header">
        <div className="brand-lockup" aria-label="LycheeRAG"><LycheeMark /><span className="brand-name"><span>Lychee</span><strong>RAG</strong></span></div>
        <div className="rail-preferences"><LanguageToggle /><ThemeToggle /></div>
        <button className="mobile-close icon-button" type="button" aria-label={t("关闭文件与会话面板")} onClick={onClose}><CloseIcon /></button>
      </div>

      <div className="source-card">
        <DatabaseIcon />
        <div>
          <strong title={sourceName}>{sourceName}</strong>
          <span className="source-subtitle" title={sourceSubtitle}>{source ? <i className={`index-status-dot ${indexStatus ? indexReady ? 'ready' : 'not-ready' : indexStatusError ? 'not-ready' : 'loading'}`} aria-hidden="true" /> : null}<span>{sourceSubtitle}</span></span>
        </div>
      </div>

      {compactTabs ? <div ref={tabMenuRef} className="rail-tab-menu">
        <button type="button" className="tab-menu-trigger" aria-expanded={tabMenuOpen} aria-haspopup="menu" onClick={() => setTabMenuOpen((open) => !open)}><span>{activeTab === 'files' ? t("文件") : activeTab === 'topics' ? t("主题") : t("会话")}</span><span className="tab-menu-chevron" aria-hidden="true">▾</span></button>
        {tabMenuOpen ? <div className="tab-menu-popover" role="menu" aria-label={t("资料导航")}>{(['files', 'topics', 'sessions'] as const).map((tab) => <button key={tab} type="button" role="menuitem" className={tab === activeTab ? 'active' : ''} onClick={() => { onTabChange(tab); setTabMenuOpen(false); }}>{tab === 'files' ? t("文件") : tab === 'topics' ? t("主题") : t("会话")}{tab === activeTab ? <span aria-hidden="true">✓</span> : null}</button>)}</div> : null}
      </div> : <div className="segmented-tabs topic-tabs" role="tablist" aria-label={t("资料导航")}>
        {(['files', 'topics', 'sessions'] as const).map((tab) => (
          <button key={tab} className={activeTab === tab ? 'active' : ''} type="button" role="tab" aria-selected={activeTab === tab} aria-controls={`${tab}-panel`} onClick={() => onTabChange(tab)}>
            {tab === 'files' ? t("文件") : tab === 'topics' ? t("主题") : t("会话")}
          </button>
        ))}
      </div>}

      <div className="rail-content">
          <section id="files-panel" role="tabpanel" aria-label={t("文件")} hidden={activeTab !== 'files'}>
            {scopeControl}
            <p className="section-eyebrow">{t("资料源文件")}</p>
            {treeState.status === 'loading' ? <LoadingPanel title={t("正在加载资料目录…")} /> : null}
            {treeState.status === 'error' ? <ErrorPanel message={treeState.error ?? t("资料目录不可用")} onRetry={onRetryTree} /> : null}
            {treeState.status === 'ready' && tree.entries.length === 0 ? <EmptyPanel icon={<FolderIcon />} title={t("暂无资料文件")} description={t("所选资料源中没有已发现的文件。")} /> : null}
            {!source ? <EmptyPanel icon={<FolderIcon />} title={t("尚未连接资料源")} description={t("连接现有资料源后可浏览目录。")} /> : null}
            {tree.entries.length > 0 ? <FileTree key={`${source?.id ?? 'source'}:${indexStatus?.scan.generation ?? source?.scan_generation ?? 0}:${selectedSession?.id ?? ''}`} rootName={sourceName} entries={tree.entries} admittedFileIds={admittedFileIds} totalFiles={typeof fileCount === 'number' ? fileCount : null} onPreview={onPreview} onLoadDirectory={onLoadTreeDirectory} onAddDirectory={onAddDirectory} onSelectDirectory={onSelectDirectory} canAddDirectory={canAddDirectory} viewScope={source ? { sourceId: source.id, workspace: workspace?.session_id === selectedSession?.id ? workspace : null } : undefined} /> : null}
          </section>
          <section id="topics-panel" role="tabpanel" aria-label={t("主题")} hidden={activeTab !== 'topics'}>
            {source && (treeState.status === 'idle' || treeState.status === 'loading') ? <LoadingPanel title={t("正在加载资料目录…")} /> : null}
            {source && treeState.status === 'error' ? <ErrorPanel message={treeState.error ?? t("资料目录不可用")} onRetry={onRetryTree} /> : null}
            {activeTab === 'topics' && source && treeState.status === 'ready' ? <TopicNavigation key={source.id} sourceId={source.id} modelId={selectedSession?.model_id} workspace={workspace?.session_id === selectedSession?.id ? workspace : null} entries={tree.entries} admittedFileIds={admittedFileIds} onPreview={onPreview} /> : null}
            {!source ? <p className="topic-notice">{t("连接现有资料源后可浏览主题。")}</p> : null}
          </section>
          <section id="sessions-panel" role="tabpanel" aria-label={t("会话")} hidden={activeTab !== 'sessions'}>
            <div className="session-create"><button type="button" className="session-create-button" onClick={onNewSession} disabled={!source || creatingSession}><NewSessionIcon /><span>{creatingSession ? t("正在创建…") : t("新建会话")}</span></button></div>
            {newSessionError ? <p className="inline-error" role="alert">{uiMessage(newSessionError)}</p> : null}
            <p className="section-eyebrow session-list-heading">{t("最近会话")}</p>
            {bootstrap.status === 'loading' ? <LoadingPanel title={t("正在加载会话…")} /> : null}
            {bootstrap.status === 'error' ? <ErrorPanel message={bootstrap.error ?? t("会话不可用")} /> : null}
            {sessions.length === 0 ? <EmptyPanel icon={<HistoryIcon />} title={t("暂无会话")} description={t("新建会话以保存研究状态与原文证据。")} /> : null}
            {sessions.length > 0 ? <SessionList sessions={sessions} discardingSessionIds={discardingSessionIds} selectedSession={selectedSession} deleteTargetId={deleteTargetId} onSelect={onSessionSelect} onDelete={onDeleteSession} /> : null}
          </section>
      </div>

      <div className="rail-footer">
        <div className="rail-budget-line"><span>{t("工作区文件")}</span><strong>{workspaceFiles} / {workspace?.budget.file_capacity ?? '—'}</strong></div>
        <div className="rail-meter" role="progressbar" aria-label={t("工作区文件容量")} aria-valuemin={0} aria-valuemax={workspaceCapacity} aria-valuenow={workspaceFiles}>
          <span className={`rail-meter-fill ${capacityBand}`} style={{ width: `${capacityPercent}%` }} />
        </div>
      </div>
    </aside>
  );
}

interface SourceTreeNode {
  path: string;
  name: string;
  type: 'file' | 'directory';
  entry: TreeEntry | null;
  children: SourceTreeNode[];
}

function FileTree({ rootName, entries, admittedFileIds, totalFiles, onPreview, onLoadDirectory, onAddDirectory, onSelectDirectory, canAddDirectory, scopeSelection, viewScope }: { rootName: string; entries: TreeEntry[]; admittedFileIds: Set<string>; totalFiles: number | null; onPreview: (entry: TreeEntry) => void; onLoadDirectory: (path: string) => Promise<SourceTreePage>; onAddDirectory: (path: string, name: string) => void; onSelectDirectory: (path: string) => void; canAddDirectory: boolean; scopeSelection?: { targets: ScopeTarget[]; sourceId: string; nextSelection: (target: ScopeTarget) => ScopeTarget[]; canToggle: (target: ScopeTarget, next?: ScopeTarget[]) => boolean; toggle: (target: ScopeTarget, next?: ScopeTarget[]) => void }; viewScope?: { sourceId: string; workspace: Workspace | null } }) {
  const [rootExpanded, setRootExpanded] = useState(true);
  const [expandedDirectories, setExpandedDirectories] = useState<Set<string>>(() => new Set());
  const [directoryEntries, setDirectoryEntries] = useState<TreeEntry[]>([]);
  const [loadedDirectories, setLoadedDirectories] = useState<Set<string>>(() => new Set());
  const [loadingDirectories, setLoadingDirectories] = useState<Set<string>>(() => new Set());
  const [directoryErrors, setDirectoryErrors] = useState<Record<string, string>>({});
  const [directoryMenu, setDirectoryMenu] = useState<{ path: string; name: string; x: number; y: number } | null>(null);
  const pendingDirectories = useRef(new Set<string>());
  useEffect(() => {
    if (!directoryMenu) return;
    const dismiss = () => setDirectoryMenu(null);
    const onKeyDown = (event: KeyboardEvent) => { if (event.key === 'Escape') dismiss(); };
    document.addEventListener('pointerdown', dismiss);
    document.addEventListener('keydown', onKeyDown);
    window.addEventListener('scroll', dismiss, true);
    return () => {
      document.removeEventListener('pointerdown', dismiss);
      document.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('scroll', dismiss, true);
    };
  }, [directoryMenu]);
  const openDirectoryMenu = (event: MouseEvent, path: string, name: string) => {
    event.preventDefault();
    setDirectoryMenu({ path, name, x: Math.min(event.clientX, window.innerWidth - 230), y: Math.min(event.clientY, window.innerHeight - 70) });
  };
  const nodes = useMemo(() => {
    const root: SourceTreeNode[] = [];
    const byPath = new Map<string, SourceTreeNode>();
    for (const entry of [...entries, ...directoryEntries]) {
      const segments = entry.relative_path.split('/').filter(Boolean);
      let siblings = root;
      for (let index = 0; index < segments.length; index += 1) {
        const path = segments.slice(0, index + 1).join('/');
        let node = byPath.get(path);
        if (!node) {
          node = { path, name: segments[index], type: 'directory', entry: null, children: [] };
          byPath.set(path, node);
          siblings.push(node);
        }
        if (index === segments.length - 1) {
          node.type = entry.type === 'file' ? 'file' : 'directory';
          node.entry = entry;
        }
        siblings = node.children;
      }
    }
    const sort = (siblings: SourceTreeNode[]) => {
      siblings.sort((a, b) => a.type === b.type ? a.name.localeCompare(b.name, 'zh-CN', { numeric: true }) : a.type === 'directory' ? -1 : 1);
      siblings.forEach((node) => sort(node.children));
    };
    sort(root);
    return root;
  }, [entries, directoryEntries]);
  const fetchDirectory = useCallback(async (path: string) => {
    if (pendingDirectories.current.has(path)) return;
    pendingDirectories.current.add(path);
    setLoadingDirectories((current) => new Set(current).add(path));
    setDirectoryErrors((current) => { const next = { ...current }; delete next[path]; return next; });
    try {
      const page = await onLoadDirectory(path);
      setDirectoryEntries((current) => {
        const merged = new Map(current.map((entry) => [entry.relative_path, entry]));
        page.entries.forEach((entry) => merged.set(entry.relative_path, entry));
        return [...merged.values()];
      });
      setLoadedDirectories((current) => new Set(current).add(path));
    } catch (error: unknown) {
      setDirectoryErrors((current) => ({ ...current, [path]: errorMessage(error) }));
    } finally {
      pendingDirectories.current.delete(path);
      setLoadingDirectories((current) => { const next = new Set(current); next.delete(path); return next; });
    }
  }, [onLoadDirectory]);
  const viewScopeKey = researchScopeKey(viewScope?.workspace);
  useEffect(() => {
    if (!viewScope) return;
    const paths = new Set<string>();
    for (const scope of viewScope.workspace ? effectiveResearchScopes(viewScope.workspace) : []) {
      if (scope.directory_ref.source_id !== viewScope.sourceId) continue;
      const segments = scope.directory_ref.relative_path.split('/').filter(Boolean);
      const count = segments.length - (scope.file_ref ? 1 : 0);
      for (let index = 1; index <= count; index += 1) paths.add(segments.slice(0, index).join('/'));
    }
    setRootExpanded(true);
    const autoExpanded = [...paths].slice(0, 32);
    setExpandedDirectories(new Set(autoExpanded));
    autoExpanded.forEach(path => void fetchDirectory(path));
    // The key captures all fields relevant to a saved scope, without depending on
    // the frequently refreshed workspace object.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [viewScopeKey, viewScope?.sourceId, fetchDirectory]);
  const toggleDirectory = (path: string) => {
    const wasExpanded = expandedDirectories.has(path);
    setExpandedDirectories((current) => {
      const next = new Set(current);
      if (next.has(path)) next.delete(path); else next.add(path);
      return next;
    });
    if (!wasExpanded && !loadedDirectories.has(path)) void fetchDirectory(path);
  };
  const scopeTarget = (node: SourceTreeNode): ScopeTarget => ({ source_id: scopeSelection?.sourceId, path: node.path, ...(node.type === 'file' ? { file_id: node.entry?.file_id ?? undefined, expected_version: node.entry?.content_hash ?? undefined } : {}) });
  const targets = scopeSelection?.targets.filter(item => (item.source_id ?? scopeSelection.sourceId) === scopeSelection.sourceId) ?? [];
  const visible = (node: SourceTreeNode) => {
    if (!viewScope) return true;
    if (node.type === 'directory') return directoryInResearchScope(viewScope.workspace, viewScope.sourceId, node.path);
    return fileInResearchScope(viewScope.workspace, { file_id: node.entry?.file_id ?? '', source_id: viewScope.sourceId, relative_path: node.path }, viewScope.sourceId) !== false;
  };
  const scopes = viewScope?.workspace ? effectiveResearchScopes(viewScope.workspace) : [];
  const showUnfilteredCounts = !scopes.length || scopes.some(scope => scope.directory_ref.source_id === viewScope?.sourceId && !scope.directory_ref.relative_path && !scope.file_ref && scope.recursive && !scope.suffixes.length);
  const selectableNode = (node: SourceTreeNode) => node.type === 'directory' || !!(node.entry?.file_id && node.entry.content_hash);
  const coversNode = (node: SourceTreeNode): boolean => targets.some(item => item.file_id ? item.file_id === node.entry?.file_id : item.path === node.path || node.path.startsWith(item.path + '/'))
    || node.type === 'directory' && loadedDirectories.has(node.path) && node.children.some(selectableNode) && node.children.filter(selectableNode).every(coversNode);
  const renderNode = (node: SourceTreeNode) => {
    const expanded = expandedDirectories.has(node.path);
    const target = scopeTarget(node);
    const inherited = targets.find(item => !item.file_id && node.path.startsWith(item.path + '/'));
    const checked = selectableNode(node) && coversNode(node);
    let next = scopeSelection?.nextSelection(target);
    if (scopeSelection && inherited) {
      // Split the selected ancestor into its remaining siblings using loaded metadata only.
      const remaining = (siblings: SourceTreeNode[]): ScopeTarget[] => siblings.flatMap(branch => {
        if (branch.path === node.path || !selectableNode(branch)) return [];
        if (branch.path === inherited.path || inherited.path.startsWith(branch.path + '/') || node.path.startsWith(branch.path + '/')) return remaining(branch.children);
        return branch.path.startsWith(inherited.path + '/') ? [scopeTarget(branch)] : [];
      });
      next = [...scopeSelection.targets.filter(item => item !== inherited), ...remaining(nodes)];
    } else if (scopeSelection && checked && node.type === 'directory') {
      next = scopeSelection.targets.filter(item => (item.source_id ?? scopeSelection.sourceId) !== scopeSelection.sourceId || item.path !== node.path && !item.path.startsWith(node.path + '/'));
      if (!scopeSelection.canToggle(target, next) && scopeSelection.canToggle(target)) next = scopeSelection.nextSelection(target);
    }
    if (scopeSelection && !checked && node.type === 'directory' && next) {
      const mergeParents = (siblings: SourceTreeNode[]) => siblings.forEach(parent => {
        mergeParents(parent.children);
        if (!loadedDirectories.has(parent.path) || parent.children.length < 2 || !node.path.startsWith(parent.path + '/')) return;
        const underParent = (item: ScopeTarget) => (item.source_id ?? scopeSelection.sourceId) === scopeSelection.sourceId && item.path.startsWith(parent.path + '/');
        if (next!.some(item => underParent(item) && item.file_id)) return;
        if (parent.children.every(child => child.type === 'directory' && next!.some(item => underParent(item) && !item.file_id && (item.path === child.path || child.path.startsWith(item.path + '/'))))) next = [...next!.filter(item => !underParent(item)), scopeTarget(parent)];
      });
      mergeParents(nodes);
    }
    const disabled = !!scopeSelection && (!selectableNode(node) || !!inherited && !next?.length || !scopeSelection.canToggle(target, next));
    return <li key={node.path} className="tree-node">
      <div className={`tree-entry tree-${node.type}`} onContextMenu={!scopeSelection && node.type === 'directory' ? (event) => openDirectoryMenu(event, node.path, node.name) : undefined}>
        {node.type === 'file' && node.entry?.file_id ? (
          <button className="tree-file-button" type="button" aria-disabled={disabled || undefined} onClick={() => disabled ? undefined : scopeSelection ? scopeSelection.toggle(target, next) : onPreview(node.entry!)} aria-label={t(scopeSelection ? "选择文件 {0}" : "预览文件 {0}", [node.path])} title={node.path}>
            <span className="tree-chevron-placeholder" aria-hidden="true" /><FileIcon /><span className="tree-status-slot" aria-hidden="true">{admittedFileIds.has(node.entry.file_id) ? <span className="tree-workspace-indicator">✓</span> : null}</span><span className="tree-name">{sourceDisplayPath(node.name)}</span>
          </button>
        ) : (
          <button className="tree-directory" type="button" aria-expanded={expanded} aria-label={`${expanded ? t("收起") : t("展开")} ${node.path}`} onClick={() => toggleDirectory(node.path)} title={node.path}>
            <span className={`tree-chevron${expanded ? '' : ' collapsed'}`} aria-hidden="true">▾</span><FolderIcon /><span className="tree-status-slot" aria-hidden="true" /><span className="tree-name">{node.name}/</span>
          </button>
        )}
        {node.type === 'file' && typeof node.entry?.size_bytes === 'number' ? <small>{formatBytes(node.entry.size_bytes)}</small> : null}
        {node.type === 'directory' && showUnfilteredCounts && typeof node.entry?.file_count === 'number' ? <small title={t("{0} 个文件", [node.entry.file_count])}>{node.entry.file_count}</small> : null}
        {scopeSelection ? <input className="scope-checkbox" type="checkbox" aria-label={t(node.type === 'directory' ? '选择目录 {0}' : '选择文件 {0}', [node.path])} disabled={disabled} title={!selectableNode(node) ? t('没有可读取的正文版本，不能单独选择。') : inherited ? t('已包含在所选目录内') : node.path} ref={element => { if (element) element.indeterminate = node.type === 'directory' && !checked && targets.some(item => item.path.startsWith(node.path + '/')); }} checked={checked} onChange={() => scopeSelection.toggle(target, next)} /> : null}
      </div>
      {node.type === 'directory' && expanded ? <ul className="tree-group">
        {node.children.filter(visible).map(renderNode)}
        {loadingDirectories.has(node.path) ? <li className="tree-feedback">{t("正在加载…")}</li> : null}
        {directoryErrors[node.path] ? <li className="tree-feedback tree-load-error" role="alert">{directoryErrors[node.path]} <button type="button" onClick={() => void fetchDirectory(node.path)}>{t("重试")}</button></li> : null}
        {loadedDirectories.has(node.path) && node.children.filter(visible).length === 0 ? <li className="tree-feedback">{t("空目录")}</li> : null}
      </ul> : null}
    </li>;
  };
  return <ul className="file-tree" aria-label={t("资料源目录树")}>
    <li className="tree-node">
      <div className="tree-entry tree-root" onContextMenu={scopeSelection ? undefined : (event) => openDirectoryMenu(event, '', rootName)}>
        <button className="tree-directory" type="button" aria-expanded={rootExpanded} aria-label={`${rootExpanded ? t("收起") : t("展开")} ${rootName}`} onClick={() => setRootExpanded((expanded) => !expanded)} title={rootName}>
          <span className={`tree-chevron${rootExpanded ? '' : ' collapsed'}`} aria-hidden="true">▾</span><FolderIcon /><span className="tree-status-slot" aria-hidden="true" /><span className="tree-name">{rootName}/</span>
        </button>
        {totalFiles !== null && showUnfilteredCounts ? <small>{totalFiles}</small> : null}
        {scopeSelection ? <input className="scope-checkbox" type="checkbox" aria-label={t('全部语料')} checked={!scopeSelection.targets.length} disabled={!scopeSelection.canToggle({ path: '' })} onChange={() => scopeSelection.toggle({ path: '' })} /> : null}
      </div>
      {rootExpanded ? <ul className="tree-group">{nodes.filter(visible).map(renderNode)}
        {viewScope && nodes.length > 0 && nodes.every(node => !visible(node)) ? <li className="tree-feedback">{t('当前资料源没有符合研究范围的文件。')}</li> : null}
      </ul> : null}
    </li>
    {directoryMenu ? <li className="tree-context-host"><div className="tree-context-menu" role="menu" aria-label={t("操作 {0}", [directoryMenu.name])} style={{ left: Math.max(8, directoryMenu.x), top: Math.max(8, directoryMenu.y) }} onPointerDown={(event) => event.stopPropagation()}>
      <button type="button" role="menuitem" disabled={!canAddDirectory} onClick={() => { onSelectDirectory(directoryMenu.path); setDirectoryMenu(null); }}>{t("设为检索范围（不加入文件）")}</button>
      <button type="button" role="menuitem" disabled={!canAddDirectory} onClick={() => { onAddDirectory(directoryMenu.path, directoryMenu.name); setDirectoryMenu(null); }}>{t("将目录内文件加入工作区")}</button>
    </div></li> : null}
  </ul>;
}

function SessionList({ sessions, discardingSessionIds, selectedSession, deleteTargetId, onSelect, onDelete }: { sessions: Session[]; discardingSessionIds: Set<string>; selectedSession: Session | null; deleteTargetId: string | null; onSelect: (session: Session) => void; onDelete: (session: Session) => void }) {
  const [menu, setMenu] = useState<{ session: Session; x: number; y: number } | null>(null);
  useEffect(() => {
    if (!menu) return;
    const dismiss = () => setMenu(null);
    const onKeyDown = (event: KeyboardEvent) => { if (event.key === 'Escape') dismiss(); };
    document.addEventListener('pointerdown', dismiss);
    document.addEventListener('keydown', onKeyDown);
    return () => { document.removeEventListener('pointerdown', dismiss); document.removeEventListener('keydown', onKeyDown); };
  }, [menu]);
  const renderItem = (item: Session) => <li key={item.id} className={discardingSessionIds.has(item.id) ? 'session-discarding' : undefined} onContextMenu={(event) => {
    event.preventDefault();
    const railRight = event.currentTarget.closest('.left-rail')?.getBoundingClientRect().right ?? window.innerWidth;
    setMenu({ session: item, x: Math.max(8, Math.min(railRight - 226, window.innerWidth - 226)), y: Math.min(event.clientY, window.innerHeight - 70) });
  }}>
    <button type="button" className={`session-entry-button${item.id === selectedSession?.id ? ' selected' : ''}${item.id === deleteTargetId ? ' delete-target' : ''}`} onClick={() => onSelect(item)} title={item.title} aria-current={item.id === selectedSession?.id ? 'page' : undefined}>
      <span className="session-list-title">{sessionTitle(item.title)}</span>
      <span className="session-list-meta"><span>{formatSessionDate(item.updated_at ?? item.created_at)}</span><span className={`session-list-state ${item.status ?? 'idle'}`}>{statusLabel(item.status ?? 'idle')}</span></span>
    </button>
  </li>;
  return (
    <ul className="session-list" aria-label={t("会话列表")}>
      {sessions.map(renderItem)}
      {menu ? <li className="tree-context-host"><div className="tree-context-menu session-context-menu" role="menu" aria-label={t("操作 {0}", [menu.session.title])} style={{ left: Math.max(8, menu.x), top: Math.max(8, menu.y) }} onPointerDown={(event) => event.stopPropagation()}><button type="button" role="menuitem" onClick={() => { onDelete(menu.session); setMenu(null); }}><TrashIcon />{t("删除会话")}</button></div></li> : null}
    </ul>
  );
}

function formatSessionDate(value?: string): string {
  if (!value) return t("已保存");
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return t("已保存");
  const today = new Date();
  if (date.toDateString() === today.toDateString()) return t("今天");
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  if (date.toDateString() === yesterday.toDateString()) return t("昨天");
  return date.toLocaleDateString(dateLocale(), { month: 'short', day: 'numeric' });
}

interface InspectorProps {
  m2: M2State;
  indexStatus: IndexStatus | null;
  indexStatusError: boolean;
  selectedEvidence: string | null;
  activeTab: InspectorTab;
  isOpen: boolean;
  mobileOpen: boolean;
  source: Source | null;
  session: Session | null;
  workspace: Workspace | null;
  workspaceState: LoadState;
  candidates: Candidate[];
  retrievalMode: RetrievalMode;
  retrievalTopK: RetrievalTopK;
  onRetrievalMode: (mode: RetrievalMode) => void;
  onRetrievalTopK: (topK: RetrievalTopK) => void;
  candidateQuery: string;
  candidateState: LoadState;
  searchQuery: string;
  rgHits: SearchHit[];
  onlySourceId?: string;
  searchNotice: string | null;
  searchState: LoadState;
  actionError: string | null;
  onTabChange: (tab: InspectorTab) => void;
  onCandidateQueryChange: (value: string) => void;
  onCandidateSearch: () => void;
  candidateAddingId: string | null;
  onCandidateAdd: (candidate: Candidate) => void;
  onRemove: (item: WorkspaceItem) => void;
  removingItemId: string | null;
  onPreview: (entry: TreeEntry | WorkspaceItem, hit?: SearchHit) => void;
  onSearchQueryChange: (value: string) => void;
  onWorkspaceSearch: () => void;
  onDismissSearchNotice: () => void;
  onAdjustCapacity: (delta: number) => void;
  capacityUpdating: boolean;
  onClose: () => void;
  onResize: (width: number) => void;
}

function Inspector({ retrievalMode, retrievalTopK, onRetrievalMode, onRetrievalTopK, m2, indexStatus, indexStatusError, selectedEvidence, activeTab, isOpen, mobileOpen, source, session, workspace, workspaceState, candidates, candidateQuery, candidateState, searchQuery, rgHits, onlySourceId, searchNotice, searchState, actionError, onTabChange, onCandidateQueryChange, onCandidateSearch, candidateAddingId, onCandidateAdd, onRemove, removingItemId, onPreview, onSearchQueryChange, onWorkspaceSearch, onDismissSearchNotice, onAdjustCapacity, capacityUpdating, onClose, onResize }: InspectorProps) {
  const active = INSPECTOR_TABS.find((tab) => tab.id === activeTab) ?? INSPECTOR_TABS[0];
  const inspectorRef = useRef<HTMLElement | null>(null);
  const tabMenuRef = useRef<HTMLDivElement | null>(null);
  const [compactTabs, setCompactTabs] = useState(false);
  const [tabMenuOpen, setTabMenuOpen] = useState(false);

  useEffect(() => {
    if (!inspectorRef.current || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(([entry]) => setCompactTabs(entry.contentRect.width < 380));
    observer.observe(inspectorRef.current);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!tabMenuOpen) return;
    const closeOnOutside = (event: PointerEvent) => { if (!tabMenuRef.current?.contains(event.target as Node)) setTabMenuOpen(false); };
    const closeOnEscape = (event: KeyboardEvent) => { if (event.key === 'Escape') setTabMenuOpen(false); };
    document.addEventListener('pointerdown', closeOnOutside);
    document.addEventListener('keydown', closeOnEscape);
    return () => { document.removeEventListener('pointerdown', closeOnOutside); document.removeEventListener('keydown', closeOnEscape); };
  }, [tabMenuOpen]);

  useEffect(() => { if (!compactTabs) setTabMenuOpen(false); }, [compactTabs]);

  return (
    <aside id="agent-activity-panel" ref={inspectorRef} className={`inspector${isOpen ? ' open' : ''}${mobileOpen ? ' mobile-open' : ''}${compactTabs ? ' compact-tabs' : ''}`} aria-label={t("智能体活动")} aria-hidden={!isOpen}>
      <ResizeHandle panel="right" onResize={onResize} />
      <div className="inspector-header">
        <div><h2>{t("智能体活动")}</h2></div>
        <div className="inspector-header-actions"><span className={`status-badge ${session?.status ?? 'idle'}`}>{statusLabel(session?.status ?? 'idle')}</span><button className="mobile-close icon-button" type="button" aria-label={t("关闭智能体活动面板")} onClick={onClose}><CloseIcon /></button></div>
      </div>
      <div className="inspector-tabs" role="tablist" aria-label={t("活动视图")}>
        {INSPECTOR_TABS.map((tab) => <button key={tab.id} className={tab.id === activeTab ? 'active' : ''} type="button" role="tab" aria-selected={tab.id === activeTab} aria-controls={`${tab.id}-inspector-panel`} onClick={() => onTabChange(tab.id)}>{t(tab.label)}</button>)}
      </div>
      <div ref={tabMenuRef} className="inspector-tab-menu">
        <button type="button" className="tab-menu-trigger" aria-expanded={tabMenuOpen} aria-haspopup="menu" onClick={() => setTabMenuOpen((open) => !open)}><span>{t(active.label)}</span><span className="tab-menu-chevron" aria-hidden="true">▾</span></button>
        {tabMenuOpen ? <div className="tab-menu-popover" role="menu" aria-label={t("活动视图")}>{INSPECTOR_TABS.map((tab) => <button key={tab.id} type="button" role="menuitem" className={tab.id === activeTab ? 'active' : ''} onClick={() => { onTabChange(tab.id); setTabMenuOpen(false); }}>{t(tab.label)}{tab.id === activeTab ? <span aria-hidden="true">✓</span> : null}</button>)}</div> : null}
      </div>

      <fieldset className="inspector-content control-boundary" disabled={!!m2.replay || !!m2.state?.recovery_error}>
        {!session ? <section className="inspector-empty" role="tabpanel" aria-label={t(active.label)}><div className="inspector-empty-icon" aria-hidden="true"><ActivityIcon /></div><h3>{t(active.label)}</h3><p>{t(active.description)}</p><span className="empty-hint">{t("此会话尚未加载资料。")}</span></section> : null}
        {session && activeTab === 'workspace' ? <><WorkspaceCapacity workspace={workspace} onAdjustCapacity={onAdjustCapacity} capacityUpdating={capacityUpdating} /><section className="discovery-card" aria-label={t("资料源检索")}>{source ? <IndexControls sourceId={source.id} status={indexStatus} statusError={indexStatusError} mode={retrievalMode} topK={retrievalTopK} onMode={onRetrievalMode} onTopK={onRetrievalTopK} /> : null}<DiscoveryPanel mode={retrievalMode} source={source} candidates={candidates} query={candidateQuery} state={candidateState} addingId={candidateAddingId} onQueryChange={onCandidateQueryChange} onSearch={onCandidateSearch} onAdd={onCandidateAdd} onPreview={onPreview} /></section><section className="workspace-files-card" aria-label={t("工作区文件与版本")}><VersionControls sid={session.id} m2={m2} /><WorkspacePanel key={session.id} workspace={workspace} m2={m2} onlySourceId={onlySourceId} state={workspaceState} actionError={actionError} onRemove={onRemove} removingItemId={removingItemId} onPreview={onPreview} /></section></> : null}
        {session && activeTab === 'search' ? <SearchPanel query={searchQuery} hits={rgHits} notice={searchNotice} workspace={workspace} state={searchState} actionError={actionError} onQueryChange={onSearchQueryChange} onSearch={onWorkspaceSearch} onDismissNotice={onDismissSearchNotice} onPreview={onPreview} /> : null}
        {session && activeTab === 'trace' ? <TracePanel events={m2.events} paused={session.status === 'paused'} /> : null}
        {session && activeTab === 'evidence' ? <EvidencePanel sid={session.id} m2={m2} selected={selectedEvidence} /> : null}
      </fieldset>
    </aside>
  );
}

function DiscoveryPanel({ mode, source, candidates, query, state, addingId, onQueryChange, onSearch, onAdd, onPreview }: { mode: RetrievalMode; source: Source | null; candidates: Candidate[]; query: string; state: LoadState; addingId: string | null; onQueryChange: (value: string) => void; onSearch: () => void; onAdd: (candidate: Candidate) => void; onPreview: (entry: TreeEntry | WorkspaceItem) => void }) {
  return (
    <section aria-label={t("查找文件")} className="inspector-panel discovery-search">
      <form className="panel-search-form" onSubmit={(event) => { event.preventDefault(); onSearch(); }}>
        <label className="visually-hidden" htmlFor="candidate-search">{mode === 'sparse' ? t("关键词检索") : t("语义检索")}</label>
        <div><input id="candidate-search" value={query} onChange={(event) => onQueryChange(event.target.value)} placeholder={source ? (mode === 'sparse' ? t("用关键词检索资料源") : t("按语义检索资料源")) : t("请先选择资料源")} disabled={!source || state.status === 'loading'} /><button className="discovery-search-button" type="submit" disabled={!source || state.status === 'loading' || !query.trim()} aria-label={t("资料源{0}检索", [mode === 'sparse' ? t("关键词") : t("语义")])}>{state.status === 'loading' ? <span className="button-spinner" aria-hidden="true" /> : <SearchIcon />}</button></div>
      </form>
      {state.status === 'error' ? <p className="inline-error" role="alert">{state.error}</p> : null}
      {state.status === 'ready' && candidates.length === 0 ? <EmptyPanel icon={<SearchIcon />} title={t("未找到匹配")} description={t("当前资料源中没有匹配此问题的文件。")} /> : null}
      {candidates.length > 0 ? <ul className="candidate-list" aria-label={t("匹配文件")}>{candidates.map((candidate) => <CandidateCard key={candidate.id} candidate={candidate} adding={addingId === candidate.id} onAdd={onAdd} onPreview={onPreview} />)}</ul> : null}
    </section>
  );
}

function CandidateCard({ candidate, adding, onAdd, onPreview }: { candidate: Candidate; adding: boolean; onAdd: (candidate: Candidate) => void; onPreview: (entry: TreeEntry | WorkspaceItem) => void }) {
  const file = candidateFile(candidate);
  const path = sourceDisplayPath(candidatePath(candidate));
  const score = candidateScore(candidate);
  return (
    <li className={`candidate-card${candidate.admitted ? ' admitted' : ''}`}>
      <div className="candidate-card-top"><div className="candidate-info"><div className="candidate-title"><strong title={path}>{path.split('/').pop() ?? path}</strong><span className="method-tag">{candidateMethod(candidate)}</span></div><span title={path}>{path}</span></div>{score ? <span className="candidate-score"><small>{t("相关度")}</small><strong>{score}</strong></span> : null}</div>
      <div className="candidate-card-actions">
        {file ? <span className={`candidate-workspace-state${candidate.admitted ? ' admitted' : ''}`}><i aria-hidden="true" />{candidate.admitted ? t("已在工作区") : t("未加入工作区")}</span> : null}
        {file ? <button className="secondary-small" type="button" onClick={() => onPreview({ resource_type: 'file', id: candidate.id, relative_path: file.relative_path, file_id: file.file_id, source_id: file.source_id })}>{t("预览原文")}</button> : null}
        {file && !candidate.admitted ? <button className="candidate-add" type="button" disabled={adding} onClick={() => onAdd(candidate)}>{adding ? t("正在加入…") : t("加入")}</button> : null}
      </div>
    </li>
  );
}

function WorkspaceCapacity({ workspace, onAdjustCapacity, capacityUpdating }: { workspace: Workspace | null; onAdjustCapacity: (delta: number) => void; capacityUpdating: boolean }) {
  const capacity = workspace?.budget.file_capacity ?? 0;
  const count = getCurrentWorkspaceFileCount(workspace);
  const { percent, band } = capacityUsage(count, capacity);
  if (!workspace) return null;
  return <div className="budget-card"><div className="budget-card-head"><strong>{t("工作区容量")}</strong><div className="limit-stepper"><button type="button" onClick={() => onAdjustCapacity(-5)} disabled={capacityUpdating || capacity - 5 < Math.max(1, count)} aria-label={t("工作区容量减少 5")}>−</button><span>{count} / {capacity}</span><button type="button" onClick={() => onAdjustCapacity(5)} disabled={capacityUpdating} aria-label={t("工作区容量增加 5")}>+</button></div></div><div className="meter"><span className={band} style={{ width: `${percent}%` }} /></div><div className="summary-row"><span>{count}{t(" 个已加入文件")}</span><span>{Math.max(0, capacity - count)}{t(" 可用")}</span></div></div>;
}

function WorkspacePanel({ workspace, m2, onlySourceId, state, actionError, onRemove, removingItemId, onPreview }: { workspace: Workspace | null; m2: M2State; onlySourceId?: string; state: LoadState; actionError: string | null; onRemove: (item: WorkspaceItem) => void; removingItemId: string | null; onPreview: (entry: TreeEntry | WorkspaceItem) => void }) {
  const sessionId = workspace?.session_id;
  const fileItems = useMemo(() => workspace?.items.filter((item) => item.resource_type === 'file' || item.file_id) ?? [], [workspace]);
  const messages = m2.state?.session.id === sessionId ? m2.state?.messages.messages : undefined;
  const { rounds, manual, other, unassignedPassages } = useMemo(() => {
    const events = m2.events.filter(event => !event.session_id || event.session_id === sessionId);
    return workspaceFileGroups(fileItems, messages ?? [], events, onlySourceId);
  }, [fileItems, m2.events, messages, onlySourceId, sessionId]);

  const renderCard = (item: WorkspaceItem, ranges?: Map<string, SearchHit>) => {
    const actor = workspaceActor(item);
    const path = sourceDisplayPath(item.relative_path ?? item.file_id ?? t("文件"));
    const segments = path.split('/');
    const filename = segments.pop() ?? path;
    return <li key={item.id} className={`workspace-card${removingItemId === item.id ? ' removing' : ''}`}>
      <div className="workspace-card-main">
        <div className="workspace-card-info"><strong title={path}>{filename}</strong><span title={path}>{path}</span><span className={`workspace-origin ${actor.kind}`} title={item.reason}>{actor.label}</span></div>
        <div className="workspace-card-actions"><button type="button" className="secondary-small" onClick={() => onPreview(item)} disabled={!item.file_id || removingItemId === item.id} aria-label={t("预览 {0}", [path])}>{t("预览")}</button><button type="button" className="remove-small" onClick={(event) => { const card = event.currentTarget.closest('.workspace-card') as HTMLElement | null; if (card) card.style.setProperty('--workspace-card-height', `${card.offsetHeight}px`); onRemove(item); }} disabled={removingItemId !== null} aria-label={t("移出 {0} 从工作区移出", [path])}>{t("移出")}</button></div>
      </div>
      {ranges?.size ? <details className="workspace-hit-ranges">
        <summary>{t("{0} 个命中片段", [ranges.size])}</summary>
        <ul aria-label={t("命中片段行号")}>{Array.from(ranges, ([key, hit]) => <li key={key}>{hitLine(hit)}</li>)}</ul>
      </details> : null}
      {item.version_state && item.version_state !== 'valid' ? <span className="workspace-version" title={t("版本： {0}", [statusLabel(item.version_state)])}>{statusLabel(item.version_state)}</span> : null}
    </li>;
  };
  const renderGroup = (key: string | number, label: string, items: WorkspaceItem[], open: boolean, passages = unassignedPassages) => (
    <details key={key} className="workspace-file-group" open={open}>
      <summary><span>{label}</span><span className="workspace-file-count">{items.length}</span></summary>
      {items.length ? <ul className="workspace-list" aria-label={label}>{items.map(item => renderCard(item, passages.get(item.id)))}</ul>
        : <p className="workspace-group-empty">{t("本轮暂无命中文件在工作区")}</p>}
    </details>
  );

  return (
    <section id="workspace-inspector-panel" role="tabpanel" aria-label={t("工作区")} className="inspector-panel">
      {state.status === 'loading' ? <LoadingPanel title={t("正在加载工作区…")} /> : null}
      {state.status === 'error' ? <ErrorPanel message={state.error ?? t("工作区不可用")} /> : null}
      {actionError ? <p className="inline-error" role="alert">{uiMessage(actionError)}</p> : null}
      {rounds.length > 0 ? <div className="workspace-file-groups">
        {rounds.map(({ number, items, passages }) => renderGroup(number, t("第 {0} 轮命中文件", [number]), items, number === 1, passages))}
        {manual.length > 0 ? renderGroup('manual', t("手动加入"), manual, true) : null}
        {other.length > 0 ? renderGroup('other', t("其他工作区文件"), other, true) : null}
      </div> : fileItems.length > 0
        ? <ul className="workspace-list" aria-label={t("工作区文件")}>{fileItems.map(item => renderCard(item, unassignedPassages.get(item.id)))}</ul>
        : state.status === 'ready' ? <div className="empty-panel workspace-empty"><span className="empty-panel-icon" aria-hidden="true"><FolderIcon /></span><strong>{t("工作区暂无正文文件")}</strong></div> : null}
    </section>
  );
}

function SearchPanel({ query, hits, notice, workspace, state, actionError, onQueryChange, onSearch, onDismissNotice, onPreview }: { query: string; hits: SearchHit[]; notice: string | null; workspace: Workspace | null; state: LoadState; actionError: string | null; onQueryChange: (value: string) => void; onSearch: () => void; onDismissNotice: () => void; onPreview: (entry: TreeEntry | WorkspaceItem, hit?: SearchHit) => void }) {
  const listRef = useRef<HTMLUListElement | null>(null);
  const previousPositions = useRef<Map<string, number>>(new Map());
  useLayoutEffect(() => {
    const items = listRef.current?.querySelectorAll<HTMLElement>('[data-search-hit-key]') ?? [];
    const nextPositions = new Map<string, number>();
    const reduceMotion = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    items.forEach((item) => {
      const key = item.dataset.searchHitKey;
      if (!key) return;
      const nextTop = item.getBoundingClientRect().top;
      nextPositions.set(key, nextTop);
      const previousTop = previousPositions.current.get(key);
      const delta = typeof previousTop === 'number' ? previousTop - nextTop : 0;
      if (!reduceMotion && Math.abs(delta) > 0.5 && typeof item.animate === 'function') {
        item.animate(
          [{ transform: `translateY(${delta}px)` }, { transform: 'translateY(0)' }],
          { duration: 320, easing: 'cubic-bezier(.2, .72, .2, 1)' },
        );
      }
    });
    previousPositions.current = nextPositions;
  }, [hits]);
  return (
    <section id="search-inspector-panel" role="tabpanel" aria-label={t("检索")} className="inspector-panel">
      <form className="workspace-rg-form" onSubmit={(event) => { event.preventDefault(); onSearch(); }}><label className="workspace-rg-input" htmlFor="workspace-search"><SearchIcon /><input id="workspace-search" value={query} onChange={(event) => onQueryChange(event.target.value)} placeholder={t("在工作区正文中搜索文字或正则…")} disabled={state.status === 'loading'} /></label><button type="submit" disabled={state.status === 'loading' || !query.trim()} aria-label={t("搜索工作区正文")}>{state.status === 'loading' ? <span className="button-spinner" aria-hidden="true" /> : 'rg'}</button></form>
      {notice ? <div className="rg-no-results" role="status"><span>{uiMessage(notice)}</span><button type="button" aria-label={t("关闭无匹配提示")} onClick={onDismissNotice}><CloseIcon /></button></div> : null}
      <div className="rg-summary">{t("正文正则搜索只发生在 Workspace，结果保留文件版本和行号。")}</div>
      {state.status === 'error' || actionError ? <p className="inline-error" role="alert">{uiMessage(state.error ?? actionError ?? '')}</p> : null}
      {state.status === 'idle' && !hits.length ? <div className="empty-panel rg-empty"><span className="empty-panel-icon" aria-hidden="true"><SearchIcon /></span><span className="rg-empty-copy"><strong>{t("正文检索已就绪")}</strong><span>{t("请输入文字或正则表达式。")}</span></span></div> : null}
      {hits.length > 0 ? <ul ref={listRef} className="hit-list" aria-label={t("工作区检索结果")}>{hits.map((hit, index) => {
        const actor = hitActor(hit);
        const item = workspace?.items.find((entry) => entry.id === hit.item_id || entry.file_id === hit.file_id || entry.file_id === hit.resource_ref?.file_id);
        const path = sourceDisplayPath(hitPath(hit, workspace));
        const filename = path.split('/').pop() ?? path;
        const hitQuery = typeof hit.search_query === 'string' ? hit.search_query : null;
        const hitKey = searchHitIdentity(hit, index);
        return <li key={hitKey} data-search-hit-key={hitKey} className="hit-card"><div className="hit-head"><div className="hit-file"><strong title={path}>{filename}</strong><span title={path}>{path}</span></div><span className="hit-location">{hitLine(hit)}</span></div>{hitQuery ? <span className="hit-query" title={hitQuery}>rg · {hitQuery}</span> : null}<pre>{highlightedHit(hit)}</pre><div className="hit-actions"><span className={`search-origin ${actor.kind}`}>{actor.label}</span>{item ? <button className="secondary-small" type="button" onClick={() => onPreview(item, hit)}>{t("打开")}</button> : null}</div></li>;
      })}</ul> : null}
    </section>
  );
}

function PreviewDialog({ entry, preview, hit, state, addState, canAdd, workspace, defaultSourceId, onAdd, onClose }: { entry: TreeEntry | WorkspaceItem; preview: Preview | null; hit?: SearchHit; state: LoadState; addState: LoadState; canAdd: boolean; workspace: Workspace | null; defaultSourceId?: string; onAdd: () => void; onClose: () => void }) {
  const file = candidateFileFromEntry(entry);
  const withinScope = preview?.file ? fileInResearchScope(workspace, preview.file, defaultSourceId) : null;
  const hitVersion = hit?.resource_ref?.version;
  const changed = !!preview && typeof hitVersion === 'string' && preview.file.content_hash !== hitVersion;
  const highlight = useMemo(() => changed ? null : previewHighlightFromHit(hit), [changed, hit]);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => { if (preview && highlight) requestAnimationFrame(() => bodyRef.current?.querySelector('.preview-search-highlight')?.scrollIntoView?.({ block: 'center' })); }, [highlight, preview]);
  return (
    <div className="preview-overlay" role="presentation" onMouseDown={(event) => { if (event.currentTarget === event.target) onClose(); }}>
      <section className="file-preview" role="dialog" aria-modal="true" aria-labelledby="preview-title">
        <div className="preview-head"><div className="preview-title"><strong id="preview-title">{t("预览原文")}</strong><span>{sourceDisplayPath(file?.relative_path ?? t("文件预览"))}</span></div><ConvertedDocumentNotice path={file?.relative_path ?? ''} /><button className="icon-button" type="button" onClick={onClose} aria-label={t("关闭原文预览")}><CloseIcon /></button></div>
        {changed ? <p role="status">{t("文件已更新，当前预览中的行号可能与此次检索不同。")}</p> : null}
        <div ref={bodyRef} className="preview-body">{state.status === 'loading' ? <LoadingPanel title={t("正在加载预览…")} /> : null}{state.status === 'error' ? <ErrorPanel message={state.error ?? t("预览不可用")} /> : null}{file && state.status === 'ready' ? <SourcePreviewContent file={file} preview={preview} highlighted={preview && highlight?.terms.length && !isMarkdownSource(preview.file.relative_path) ? highlightedPreview(preview, highlight) : null} highlightLines={highlight ?? undefined} highlightTerms={highlight?.terms} /> : null}</div>
        <div className="preview-foot"><span>{withinScope === false ? t("文件不在当前研究范围内，请先扩大研究范围。") : t("预览不会将文件加入工作区。")}</span>{canAdd ? <button className="primary-small" type="button" disabled={addState.status === 'loading' || withinScope !== true} onClick={onAdd}>{addState.status === 'loading' ? t("正在加入…") : t("加入工作区")}</button> : null}</div>
        {addState.status === 'error' ? <p className="inline-error" role="alert">{addState.error}</p> : null}
      </section>
    </div>
  );
}

function DirectoryAdmissionDialog({ name, path, plan, state, submitting, workspace, selectedRemoveIds, onToggleRemove, onRefresh, onSubmit, onClose }: { name: string; path: string; plan: DirectoryAdmissionPlan | null; state: LoadState; submitting: boolean; workspace: Workspace | null; selectedRemoveIds: Set<string>; onToggleRemove: (id: string) => void; onRefresh: () => void; onSubmit: () => void; onClose: () => void }) {
  const directoryIds = new Set(plan?.files.map((file) => file.file_id) ?? []);
  const removable = workspace?.items.filter((item) => item.file_id && !directoryIds.has(item.file_id)) ?? [];
  const shortfall = plan ? Math.max(plan.remove_at_least, plan.active + plan.requested_new - plan.capacity, 0) : 0;
  const impossible = !!plan && (plan.requested_new > plan.capacity || shortfall > removable.length);
  const canSubmit = !!plan && plan.requested_new > 0 && !impossible && selectedRemoveIds.size >= shortfall && !submitting;
  return <div className="preview-overlay" role="presentation" onMouseDown={(event) => { if (event.currentTarget === event.target && !submitting) onClose(); }}>
    <section className="directory-admission-dialog" role="dialog" aria-modal="true" aria-labelledby="directory-admission-title">
      <div className="preview-head"><div className="preview-title"><strong id="directory-admission-title">{t("将目录内文件加入工作区")}</strong><span title={path || name}>{path || name}</span></div><button className="icon-button" type="button" onClick={onClose} disabled={submitting} aria-label={t("关闭目录文件加入确认")}><CloseIcon /></button></div>
      <div className="directory-admission-body">
        {state.status === 'loading' ? <LoadingPanel title={t("正在检查目录与工作区容量…")} /> : null}
        {state.status === 'error' ? <p className="inline-error" role="alert">{state.error}</p> : null}
        {plan ? <>
          <p><strong>{plan.eligible_files}</strong>{t(" 个可读文件 · ")}<strong>{plan.requested_new}</strong>{t(" 个待加入 · ")}<strong>{plan.eligible_files - plan.requested_new}</strong>{t(" 个已在工作区")}</p>
          {plan.skipped_files > 0 ? <p>{plan.skipped_files}{t(" 个不可用文件将跳过。")}</p> : null}
          <p>{t("工作区： ")}{plan.active} / {plan.capacity}{t(" 个文件。 ")}{shortfall > 0 ? t("请至少选择 {0} 个文件移出后再加入此目录。", [shortfall]) : t("当前容量足够。")}</p>
          {impossible ? <p className="inline-error" role="alert">{t("即使移出当前文件，此目录仍超过 ")}{plan.capacity}{t("个文件的容量限制。")}</p> : null}
          {shortfall > 0 && !impossible ? <fieldset className="directory-removal-list"><legend>{t("需要从工作区移出（")}{selectedRemoveIds.size} / {shortfall}{t(" 个）")}</legend>
            {removable.map((item) => <label key={item.id}><input type="checkbox" checked={selectedRemoveIds.has(item.id)} onChange={() => onToggleRemove(item.id)} /><span title={item.relative_path ?? item.file_id ?? ''}>{item.relative_path ?? item.file_id}</span></label>)}
          </fieldset> : null}
        </> : null}
      </div>
      <div className="directory-admission-foot"><button type="button" className="secondary-small" onClick={onRefresh} disabled={submitting || state.status === 'loading'}>{t("重新检查")}</button><div><button type="button" className="secondary-small" onClick={onClose} disabled={submitting}>{t("取消")}</button><button type="button" className="primary-small" onClick={onSubmit} disabled={!canSubmit}>{submitting ? t("正在加入…") : t("加入 {0} 个文件", [plan?.requested_new ?? 0])}</button></div></div>
    </section>
  </div>;
}

function DeleteSessionDialog({ session, error, deleting, onClose, onDelete }: { session: Session; error: string | null; deleting: boolean; onClose: () => void; onDelete: () => void }) {
  return <div className="preview-overlay" role="presentation" onMouseDown={(event) => { if (event.currentTarget === event.target && !deleting) onClose(); }}>
    <section className="delete-session-dialog" role="dialog" aria-modal="true" aria-labelledby="delete-session-title">
      <div className="preview-head"><div className="preview-title"><strong id="delete-session-title">{t("删除会话")}</strong><span title={session.title}>{session.title}</span></div><button type="button" className="icon-button" onClick={onClose} disabled={deleting} aria-label={t("关闭删除确认")}><CloseIcon /></button></div>
      <div className="delete-session-body"><p>{t("确定永久删除此会话及其研究记录吗？")}</p><p>{t("被其他研究引用的会话不能删除。")}</p>{error ? <p className="inline-error" role="alert">{error}</p> : null}</div>
      <div className="directory-admission-foot"><button type="button" className="secondary-small" onClick={onClose} disabled={deleting}>{t("取消")}</button><button type="button" className="remove-small" onClick={onDelete} disabled={deleting}>{deleting ? t("正在删除…") : t("删除会话")}</button></div>
    </section>
  </div>;
}

interface ResizeHandleProps { panel: Panel; onResize: (width: number) => void }

function ResizeHandle({ panel, onResize }: ResizeHandleProps) {
  const dragState = useRef<{ startX: number; startWidth: number } | null>(null);
  const isLeft = panel === 'left';
  const min = isLeft ? LEFT_MIN : RIGHT_MIN;
  const max = isLeft ? LEFT_MAX : RIGHT_MAX;
  const getCurrentWidth = useCallback(() => {
    const rendered = document.querySelector<HTMLElement>(isLeft ? '#files-sessions-panel' : '#agent-activity-panel')?.getBoundingClientRect().width;
    if (rendered && rendered > 0) return rendered;
    const appShell = document.querySelector<HTMLElement>('.app-shell');
    const variable = appShell?.style.getPropertyValue(isLeft ? '--left-width' : '--right-width') ?? '';
    const parsed = Number.parseFloat(variable);
    return Number.isFinite(parsed) ? parsed : isLeft ? 320 : 360;
  }, [isLeft]);

  useEffect(() => {
    const move = (event: PointerEvent) => {
      const drag = dragState.current;
      if (!drag) return;
      const delta = isLeft ? event.clientX - drag.startX : drag.startX - event.clientX;
      onResize(Math.min(max, Math.max(min, drag.startWidth + delta)));
    };
    const end = () => { dragState.current = null; document.body.classList.remove('is-resizing'); };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', end);
    return () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', end); };
  }, [isLeft, max, min, onResize]);

  return <div className={`resize-handle ${isLeft ? 'resize-left' : 'resize-right'}`} role="separator" aria-label={t("调整宽度 {0} 面板", [isLeft ? t("文件与会话") : t("智能体活动")])} aria-orientation="vertical" aria-valuemin={min} aria-valuemax={max} aria-valuenow={Math.round(getCurrentWidth())} tabIndex={0} onPointerDown={(event) => { event.preventDefault(); dragState.current = { startX: event.clientX, startWidth: getCurrentWidth() }; document.body.classList.add('is-resizing'); }} onKeyDown={(event) => { const current = getCurrentWidth(); if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') { event.preventDefault(); onResize(current + (isLeft ? -16 : 16)); } else if (event.key === 'ArrowRight' || event.key === 'ArrowUp') { event.preventDefault(); onResize(current + (isLeft ? 16 : -16)); } else if (event.key === 'Home') { event.preventDefault(); onResize(min); } else if (event.key === 'End') { event.preventDefault(); onResize(max); } }}><span aria-hidden="true" /></div>;
}

function LoadingPanel({ title }: { title: string }) { return <div className="state-panel loading-panel" role="status"><span className="loading-spinner" aria-hidden="true" /><span>{title}</span></div>; }
function ErrorPanel({ message, onRetry }: { message: string; onRetry?: () => void }) { return <div className="state-panel error-panel" role="alert"><strong>{t("加载失败")}</strong><span>{uiMessage(message)}</span>{onRetry ? <button type="button" className="text-button" onClick={onRetry}>{t("重试")}</button> : null}</div>; }
function EmptyPanel({ icon, title, description }: { icon: ReactNode; title: string; description: string }) { return <div className="empty-panel"><span className="empty-panel-icon" aria-hidden="true">{icon}</span><strong>{title}</strong><span>{description}</span></div>; }
function formatBytes(bytes: number): string { if (bytes < 1024) return `${bytes} B`; if (bytes < 1024 * 1024) return `${Math.round(bytes / 102.4) / 10} KB`; return `${Math.round(bytes / (1024 * 102.4)) / 10} MB`; }

function HealthPill({ status, version, onRetry }: { status: HealthStatus; version: string | null; onRetry: () => void }) { return <button className="health-pill" type="button" onClick={onRetry} title={t("检查后端连接")} aria-label={t("检查后端连接")}><HealthStatusIcon status={status} /><span className="health-pill-text"><strong>{healthLabel(status)}</strong>{status === 'connected' && version !== null ? <small>{t("版本 ")}{version}</small> : null}</span></button>; }
function healthLabel(status: HealthStatus): string { if (status === 'connected') return t("后端已连接"); if (status === 'checking') return t("正在连接后端"); return t("后端不可用"); }
function healthDescription(status: HealthStatus): string { if (status === 'connected') return t("后端服务已就绪；模型连接状态请查看上方智能体徽标。"); if (status === 'checking') return t("正在等待后端健康检查。"); return t("请启动现有后端服务，再重试连接。"); }
function HealthStatusIcon({ status }: { status: HealthStatus }) { return <span className={`health-dot ${status}`} aria-hidden="true" />; }

function LycheeMark() { return <svg className="lychee-mark" viewBox="0 0 20 20" shapeRendering="crispEdges" aria-hidden="true"><path d="M9 6V3h2V1h2v2h-2v3Z" fill="#78304f" /><path d="M4 6h6v1h2v2h1v6h-1v2h-2v1H5v-1H3v-2H2V9h1V7h1Z" fill="#9f2f57" /><path d="M5 7h5v1h1v2h1v5h-2v2H5v-1H4V9h1Z" fill="#e34a76" /><path d="M11 5h5v1h2v2h1v7h-1v2h-2v1h-5v-1H9v-2H8V9h1V7h2Z" fill="#793465" /><path d="M12 6h4v1h1v2h1v5h-1v2h-2v1h-4v-1h-1V8h2Z" fill="#ef6689" /><path d="M9 9h3v1h1v5h-1v2h-1v-1H9Z" fill="#b23f75" /><path d="M5 8h2v1H6v2H5Z" fill="#ffc2d3" /><path d="M13 7h2v1h-2Z" fill="#ffd0dc" /><path d="M16 13h1v1h-1Z" fill="#d94776" /><path d="M2 4h2v2H2Z" fill="#55b9d5" /><path d="M17 3h1v1h-1Z" fill="#736bdc" /></svg>; }
function PanelIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2.5" /><path d="M9 3v18" /></svg>; }
function ActivityIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12h4l2.2-6 4.2 12 2.2-6H21" /></svg>; }
function DatabaseIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><ellipse cx="12" cy="5.5" rx="7.5" ry="3" /><path d="M4.5 5.5v6c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3v-6M4.5 11.5v6c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3v-6" /></svg>; }
function FolderIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3.5 6.5h6l2 2h9v9.5a2 2 0 0 1-2 2h-15zM3.5 9h17" /></svg>; }
function FileIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 3.5h8l4 4v13H6zM14 3.5v4h4M9 12h6M9 16h6" /></svg>; }
function TrashIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4.5 7h15M9 7V4.5h6V7M7 7l.8 12h8.4L17 7M10 10v6M14 10v6" /></svg>; }
function NewSessionIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="4" width="17" height="16" rx="2.5" /><path d="M12 8v8M8 12h8" /></svg>; }
function ArrowUpIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 10 6-6 6 6M12 4v16" /></svg>; }
function PauseIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14M16 5v14" strokeWidth="3" strokeLinecap="round" /></svg>; }
function SearchIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.8" cy="10.8" r="6.2" /><path d="m16 16 4.5 4.5" /></svg>; }
function HistoryIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5v5h5M5.5 9A8 8 0 1 1 5 15M12 8v5l3 2" /></svg>; }
function ShieldIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 19 6v5c0 4.4-2.8 8-7 10-4.2-2-7-5.6-7-10V6z" /><path d="m9 12 2 2 4-4" /></svg>; }
function CloseIcon() { return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18" /></svg>; }

export default App;
