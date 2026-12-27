/** Transport helpers; M2 views consume generated OpenAPI types. */
import { errorLabel } from '../zh';

export type HealthStatus = 'checking' | 'connected' | 'unavailable';

export interface ApiMeta {
  request_id?: string;
  duration_ms?: number;
  revisions?: { session?: number; workspace?: number };
  [key: string]: unknown;
}

export interface ApiErrorDetail {
  code?: string;
  message?: string;
  retryable?: boolean;
  details?: unknown;
}

export interface ApiEnvelope<T> {
  schema_version?: number;
  ok: boolean;
  data: T | null;
  meta?: ApiMeta;
  error?: ApiErrorDetail | null;
}

export interface HealthData {
  status: string;
  schema_version?: number;
  version: string;
}

export interface Project {
  id: string;
  name: string;
  settings?: Record<string, unknown>;
  created_at?: string;
}

export interface Source {
  id: string;
  project_id: string;
  display_name: string;
  root_name?: string | null;
  scan_generation?: number;
  status?: string;
  created_at?: string;
}

export interface Session {
  model_id?: string | null;
  backend?: "mock" | "codex" | "native";
  id: string;
  project_id: string;
  title: string;
  status?: string;
  revision: number;
  created_at?: string;
  updated_at?: string;
}

export interface TreeEntry {
  source_id?: string | null;
  type: 'file' | 'directory' | string;
  relative_path: string;
  depth?: number;
  parent_path?: string;
  file_id?: string | null;
  content_hash?: string | null;
  size_bytes?: number | null;
  media_type?: string | null;
  status?: string | null;
  file_count?: number | null;
  workspace_item_id?: string | null;
  admission_status?: string | null;
}

export interface FileView {
  file_id: string;
  source_id: string;
  relative_path: string;
  content_hash?: string | null;
  size_bytes?: number;
  mtime_ns?: number;
  media_type?: string;
  status?: string;
}

export interface Candidate {
  id: string;
  resource_type?: 'file' | 'directory' | string;
  file?: FileView | null;
  directory_path?: string | null;
  discoveries?: Array<Record<string, unknown>>;
  admitted?: boolean;
  created_at?: string;
  /** Compatibility with the transport-neutral tool result. */
  resource_ref?: Record<string, unknown> | null;
  directory_ref?: Record<string, unknown> | null;
}

export interface WorkspaceItem {
  target_session_id?: string | null;
  checkpoint_id?: string | null;
  scope?: string | null;
  id: string;
  resource_type?: 'file' | 'session' | string;
  file_id?: string | null;
  source_id?: string | null;
  relative_path?: string | null;
  version?: string | null;
  reason?: string;
  actor?: Record<string, unknown>;
  version_state?: string;
  admitted_at?: string;
  resource_ref?: Record<string, unknown>;
}

export interface Budget {
  file_capacity: number;
  session_capacity?: number;
  max_read_chars?: number;
  max_file_read_chars?: number;
  max_session_read_chars?: number;
  max_tool_calls?: number;
  max_retrieval_calls?: number;
  max_response_chars?: number;
  tool_timeout_seconds?: number;
  read_chars_used?: number;
  file_read_chars_used?: number;
  session_read_chars_used?: number;
  tool_calls_used?: number;
  retrieval_calls_used?: number;
  reserved_read_chars?: number;
}

export interface DirectoryScope {
  id: string;
  directory_ref: { source_id: string; relative_path: string };
  file_ref?: { type: 'file'; source_id: string; file_id: string; version: string } | null;
  exclusive?: boolean;
  recursive: boolean;
  suffixes: string[];
  query_id: string;
  total_files: number;
  scan_generation: number;
  scan_complete: boolean;
  reason: string;
  actor: Record<string, unknown>;
  queried_at: string;
}

export interface Workspace {
  id: string;
  session_id: string;
  revision: number;
  items: WorkspaceItem[];
  directory_scopes?: DirectoryScope[];
  scope_locked?: boolean;
  budget: Budget;
}

export interface SessionSnapshot {
  session: Session;
  workspace: Workspace;
  through_seq: number;
}

export interface Preview {
  file: FileView;
  lines?: Array<Record<string, unknown>>;
  text: string;
  eof?: boolean;
}

export interface SearchHit {
  item_id?: string;
  resource_ref?: Record<string, unknown>;
  locator?: { kind?: string; start?: number; end?: number; [key: string]: unknown };
  text?: string;
  match_spans?: Array<[number, number]>; // Unicode code-point offsets, as returned by the backend.
  receipt_id?: string;
  relative_path?: string;
  file_id?: string;
  line?: number;
  start_line?: number;
  end_line?: number;
  [key: string]: unknown;
}

export interface MockStep {
  tool: string;
  request_id: string;
  ok: boolean;
  summary: string;
  [key: string]: unknown;
}

export interface MockInvestigation {
  answer: string;
  steps: MockStep[];
  workspace_revision: number;
  read_receipt_ids: string[];
  [key: string]: unknown;
}

export interface ToolResult {
  [key: string]: unknown;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly detail: ApiErrorDetail | null;

  constructor(message: string, status: number, code: string | null = null, detail: ApiErrorDetail | null = null) {
    super(errorLabel(message, code));
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

export const API_BASE = '/api/v1/lychee';

function makeRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  // The fallback is only for older test/browser runtimes. Keep UUID shape
  // because the public contract validates request_id as a UUID string.
  const hex = (length: number) => Array.from({ length }, () => Math.floor(Math.random() * 16).toString(16)).join('');
  return `${hex(8)}-${hex(4)}-4${hex(3)}-${((8 + Math.floor(Math.random() * 4)).toString(16))}${hex(3)}-${hex(12)}`;
}

export function newRequestId(): string {
  return makeRequestId();
}

export async function request<T>(path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<T> {
  await ensureHumanSession();
  const headers = new Headers(init.headers);
  if (init.method && !['GET', 'HEAD'].includes(init.method)) {
    headers.set('X-CSRF-Token', csrfToken!);
    headers.set('Idempotency-Key', newRequestId());
  }
  headers.set('Accept', 'application/json');
  if (init.body !== undefined && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
  const response = await fetch(`${API_BASE}${path}`, { ...init, headers, signal: init.signal ?? signal });
  if (response.status === 401) authExpired();
  let envelope: ApiEnvelope<T> | null = null;
  try {
    envelope = (await response.json()) as ApiEnvelope<T>;
  } catch {
    throw new ApiError(`Request failed with HTTP ${response.status}`, response.status);
  }

  if (!response.ok || envelope.ok !== true || envelope.data === null) {
    const detail = envelope.error ?? null;
    throw new ApiError(
      detail?.message ?? `Request failed with HTTP ${response.status}`,
      response.status,
      detail?.code ?? null,
      detail,
    );
  }
  return envelope.data;
}

function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: 'GET' }, signal);
}

function post<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: 'POST', body: JSON.stringify(body) }, signal);
}

function patch<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: 'PATCH', body: JSON.stringify(body) }, signal);
}

export function getHealth(signal?: AbortSignal): Promise<ApiEnvelope<HealthData>> {
  // Health is the one call for which the UI needs the complete envelope in
  // order to preserve the existing connected/unavailable status behavior.
  return fetch(`${API_BASE}/health`, {
    method: 'GET',
    headers: { Accept: 'application/json' },
    signal,
  }).then(async (response) => {
    const envelope = (await response.json()) as ApiEnvelope<HealthData>;
    if (!response.ok || envelope.ok !== true || envelope.data === null) {
      const detail = envelope.error ?? null;
      throw new ApiError(
        detail?.message ?? `Health request failed with HTTP ${response.status}`,
        response.status,
        detail?.code ?? null,
        detail,
      );
    }
    return envelope;
  });
}

export async function getProjects(signal?: AbortSignal): Promise<Project[]> {
  const data = await get<{ projects?: Project[] }>('/projects', signal);
  return data.projects ?? [];
}

export async function getSources(projectId: string, signal?: AbortSignal): Promise<Source[]> {
  const data = await get<{ sources?: Source[] }>(`/projects/${encodeURIComponent(projectId)}/sources`, signal);
  return data.sources ?? [];
}

export async function getSessions(projectId: string, signal?: AbortSignal): Promise<Session[]> {
  const data = await get<{ sessions?: Session[] }>(`/projects/${encodeURIComponent(projectId)}/sessions`, signal);
  return data.sessions ?? [];
}

export async function getSourceTree(sourceId: string, options: { path?: string; depth?: number } = {}, signal?: AbortSignal): Promise<{ entries: TreeEntry[]; scan_complete?: boolean; next_cursor?: string | null }> {
  const query = new URLSearchParams({ path: options.path ?? '', depth: String(options.depth ?? 0) });
  return get<{ entries: TreeEntry[]; scan_complete?: boolean; next_cursor?: string | null }>(`/sources/${encodeURIComponent(sourceId)}/tree?${query}`, signal);
}

export interface DirectoryAdmissionPlan {
  path: string;
  snapshot: string;
  files: Array<{ file_id: string; relative_path: string; content_hash: string; already_admitted: boolean }>;
  total_files: number;
  eligible_files: number;
  skipped_files: number;
  requested_new: number;
  active: number;
  capacity: number;
  remove_at_least: number;
  workspace_revision: number;
}

export interface DirectoryAdmissionResult {
  added: number;
  removed: number;
  unchanged: number;
  workspace_revision: number;
}

function directoryAdmissionPath(sessionId: string, sourceId: string): string {
  return `/sessions/${encodeURIComponent(sessionId)}/sources/${encodeURIComponent(sourceId)}/directory-admission`;
}

export function getDirectoryAdmissionPlan(sessionId: string, sourceId: string, path: string, signal?: AbortSignal): Promise<DirectoryAdmissionPlan> {
  return get<DirectoryAdmissionPlan>(`${directoryAdmissionPath(sessionId, sourceId)}?path=${encodeURIComponent(path)}`, signal);
}

export function addDirectoryToWorkspace(sessionId: string, sourceId: string, plan: DirectoryAdmissionPlan, removeItemIds: string[], requestId = makeRequestId()): Promise<DirectoryAdmissionResult> {
  return post<DirectoryAdmissionResult>(directoryAdmissionPath(sessionId, sourceId), {
    request_id: requestId,
    path: plan.path,
    expected_revision: plan.workspace_revision,
    expected_snapshot: plan.snapshot,
    remove_item_ids: removeItemIds,
  });
}

export async function getPreview(sourceId: string, fileId: string, signal?: AbortSignal): Promise<Preview> {
  const params = new URLSearchParams({ file_id: fileId, full: 'true' });
  return get<Preview>(`/human/sources/${encodeURIComponent(sourceId)}/preview?${params}`, signal);
}

export function sourceImageUrl(sourceId: string, path: string, documentFileId?: string, version?: string): string {
  const params = new URLSearchParams({ path });
  if (documentFileId) params.set('document_file_id', documentFileId);
  if (version) params.set('version', version);
  return `${API_BASE}/human/sources/${encodeURIComponent(sourceId)}/image?${params}`;
}

export async function searchSourceForHuman(
  sessionId: string,
  sourceId: string,
  kind: 'sparse' | 'dense',
  queryText: string,
  topK: 5 | 10 | 15 | 20,
  signal?: AbortSignal,
): Promise<{ candidates: Candidate[] }> {
  const query = new URLSearchParams({ kind, query: queryText, top_k: String(topK) });
  return get<{ candidates: Candidate[] }>(`/human/sessions/${encodeURIComponent(sessionId)}/sources/${encodeURIComponent(sourceId)}/search?${query}`, signal);
}

export async function getWorkspace(sessionId: string, signal?: AbortSignal): Promise<Workspace> {
  return get<Workspace>(`/sessions/${encodeURIComponent(sessionId)}/workspace`, signal);
}

/** Call the shared REST dispatcher. Each tool request gets one stable id. */
export async function callTool(
  sessionId: string,
  tool: string,
  args: Record<string, unknown>,
  requestId = makeRequestId(),
  signal?: AbortSignal,
): Promise<ToolResult> {
  const argumentsWithId = args.request_id === undefined ? { request_id: requestId, ...args } : args;
  return post<ToolResult>(`/sessions/${encodeURIComponent(sessionId)}/tool-calls`, {
    request_id: requestId,
    tool,
    arguments: argumentsWithId,
  }, signal);
}

export async function updateBudgets(
  sessionId: string,
  expectedRevision: number,
  changes: Record<string, number>,
  requestId = makeRequestId(),
  signal?: AbortSignal,
): Promise<SessionSnapshot> {
  return patch<SessionSnapshot>(`/sessions/${encodeURIComponent(sessionId)}/budgets`, {
    request_id: requestId,
    expected_revision: expectedRevision,
    changes,
  }, signal);
}

export async function mockInvestigate(
  sessionId: string,
  expectedRevision: number,
  query: string,
  requestId = makeRequestId(),
  signal?: AbortSignal,
): Promise<MockInvestigation> {
  return post<MockInvestigation>(`/sessions/${encodeURIComponent(sessionId)}/mock-investigate`, {
    request_id: requestId,
    expected_revision: expectedRevision,
    query,
  }, signal);
}

let csrfToken: string | null = null;
let authPending: Promise<void> | null = null;
function authExpired() {
  if (window.parent !== window) window.parent.dispatchEvent(new Event('workpal-auth-expired'));
}

async function ensureHumanSession(): Promise<void> {
  if (csrfToken) return;
  if (!authPending) authPending = fetch('/api/v1/csrf-token', { credentials: 'same-origin' })
    .then(async response => {
      if (response.status === 401) authExpired();
      if (!response.ok) throw new Error('WorkPAL 登录已失效，请重新登录。');
      const body = await response.json();
      csrfToken = body.token;
    }).finally(() => { authPending = null; });
  return authPending;
}

export const createSession = (projectId: string, backend: 'mock' | 'codex' | 'native' = 'native', signal?: AbortSignal) => post<Session>(`/projects/${encodeURIComponent(projectId)}/sessions`, { request_id: newRequestId(), title: '新的研究', backend }, signal);

export function deleteSession(sessionId: string, expectedRevision: number, requestId = newRequestId(), keepalive = false): Promise<{ deleted_session_id: string }> {
  return request<{ deleted_session_id: string }>(`/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
    keepalive,
    body: JSON.stringify({ request_id: requestId, expected_revision: expectedRevision }),
  });
}
