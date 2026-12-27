import type { Message, PersistedEvent } from './api/session';

export function eventRunId(event: PersistedEvent) {
  const run = event.type.startsWith('message.')
    ? event.payload.run_id ?? event.run_id
    : event.run_id ?? event.payload.run_id;
  return typeof run === 'string' && run ? run : undefined;
}

export function conversationRuns(messages: Message[], events: PersistedEvent[]) {
  const turns = new Map<string, string>();
  const flashRuns = new Set<string>();
  messages.forEach(message => {
    if (!message.run_id) return;
    if (message.turn_id) turns.set(message.run_id, message.turn_id);
    if (message.mode === 'flash') flashRuns.add(message.run_id);
  });
  let pausedTurn: string | undefined;
  events.forEach(event => {
    const run = eventRunId(event);
    if (!run) return;
    if (event.type === 'message.completed' && typeof event.payload.turn_id === 'string') {
      turns.set(run, event.payload.turn_id);
    }
    if (event.type !== 'session.status_changed') return;
    if (event.payload.mode === 'flash') flashRuns.add(run);
    if (typeof event.payload.turn_id === 'string') turns.set(run, event.payload.turn_id);
    const parent = event.payload.resumed_from_run_id;
    if (typeof parent === 'string' && turns.has(parent)) turns.set(run, turns.get(parent)!);
    // Compatibility with saved runs that predate explicit resume links.
    if (event.payload.from === 'paused' && event.payload.to === 'running' && !turns.has(run) && pausedTurn) turns.set(run, pausedTurn);
    if (event.payload.to === 'paused') pausedTurn = turns.get(run) ?? run;
  });
  const groups = new Map<string, string[]>();
  turns.forEach((turn, run) => groups.set(turn, [...(groups.get(turn) ?? []), run]));
  return { turns, groups, flashRuns };
}
