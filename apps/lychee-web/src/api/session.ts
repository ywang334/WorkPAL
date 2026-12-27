import { callTool, newRequestId, request, type DirectoryScope, type SessionSnapshot } from './client';
import type { components } from './generated';

export type Message = components['schemas']['MessageView'];
export type Evidence = components['schemas']['EvidenceView'];
export type Snapshot = SessionSnapshot & Pick<components['schemas']['SessionSnapshotData'], 'import_policy'> & {
  messages: { messages: Message[]; next_after_seq: number | null };
  control_operation?: { status: string; phase?: string; error?: { code: string; message: string } | null } | null;
  current_run?: { id: string; epoch: number; phase?: string; status: string; model?: string; mode?: 'agent' | 'flash' } | null;
  recovery_error: string | null;
  task: Record<string, unknown>;
};
export interface Checkpoint { id: string; through_seq: number; core_hash: string; created_at: string }
export interface PersistedEvent {
  event_id?: string;
  session_id?: string;
  seq: number;
  run_id?: string | null;
  request_id?: string;
  type: string;
  actor?: { kind?: string };
  payload: Record<string, unknown>;
  created_at?: string;
}
export interface Replay {
  through_seq: number; core_hash: string; read_only: boolean;
  messages: Message[]; workspace_item_count: number; evidence_count: number;
  directory_scopes?: DirectoryScope[];
  message_count: number; next_after_seq: number | null;
}
const base = (sid: string) => `/sessions/${encodeURIComponent(sid)}`;
export const snapshot = (sid: string) => request<Snapshot>(base(sid));
export const evidence = (sid: string, cursor?: string) => request<{ evidence: Evidence[]; next_cursor: string | null }>(`${base(sid)}/evidence${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`);
export const checkpoints = (sid: string) => request<{ checkpoints: Checkpoint[] }>(`${base(sid)}/checkpoints`);
export const events = (sid: string, after: number, limit = 100) => request<{ events: PersistedEvent[]; through_seq: number; next_after_seq: number }>(`${base(sid)}/events?after_seq=${after}&limit=${limit}`);
export const messages = (sid: string, after: number) => request<{ messages: Message[]; next_after_seq: number | null }>(`${base(sid)}/messages?after_seq=${after}`);
export const replay = (sid: string, through: number, after = 0) => request<Replay>(`${base(sid)}/replay?through_seq=${through}&after_seq=${after}`);
export const evidencePreview = (sid: string, eid: string) => request<{ text: string; full_text?: string | null; relative_path: string | null; locator: Record<string, unknown> }>(`${base(sid)}/evidence/${eid}/preview`);
export const control = (sid: string, action: string, revision: number, extra: Record<string, unknown> = {}) => request<Record<string, unknown>>(`${base(sid)}/${action}`, { method: 'POST', body: JSON.stringify({ request_id: newRequestId(), expected_revision: revision, ...extra }) });
export const checkpoint = (sid: string, revision: number) => callTool(sid, 'session.checkpoint', { expected_revision: revision });
