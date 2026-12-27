import type { SearchHit, WorkspaceItem } from './api/client';
import type { Message, PersistedEvent } from './api/session';
import { conversationRuns, eventRunId } from './conversationRuns';

const sourceSearchTools = new Set(['source.search_name', 'source.search_path', 'source.sparse_search', 'source.dense_search']);
const passageSearchTools = new Set(['flash.search', 'workspace.rg', 'workspace.search']);
type Passages = Map<string, SearchHit>;

export function workspaceFileGroups(items: WorkspaceItem[], messages: Message[], events: PersistedEvent[], onlySourceId?: string) {
  const { turns } = conversationRuns(messages, events);
  const questions = new Map<string, { seq: number; run?: string | null; turn?: string | null }>();
  for (const message of messages) {
    if (message.role === 'user') questions.set(message.id, { seq: message.completed_seq, run: message.run_id, turn: message.turn_id });
  }
  for (const event of events) {
    const { role, message_id: id, turn_id: turn } = event.payload;
    if (event.type === 'message.completed' && role === 'user' && typeof id === 'string' && !questions.has(id)) {
      questions.set(id, { seq: event.seq, run: eventRunId(event), turn: typeof turn === 'string' ? turn : undefined });
    }
  }
  const roundByTurn = new Map<string, number>();
  for (const [id, question] of [...questions].sort(([, a], [, b]) => a.seq - b.seq)) {
    const key = question.turn ?? turns.get(question.run ?? '') ?? question.run ?? id;
    if (!roundByTurn.has(key)) roundByTurn.set(key, roundByTurn.size + 1);
  }

  const roundFor = (event: PersistedEvent) => {
    const run = eventRunId(event);
    return run ? roundByTurn.get(turns.get(run) ?? run) : undefined;
  };
  const byItemId = new Map(items.map(item => [item.id, item]));
  const byFileId = new Map(items.filter(item => item.file_id).map(item => [item.file_id, item]));
  const byPath = new Map(items.map(item => [JSON.stringify([item.source_id, item.relative_path]), item]));
  const requestKey = (event: PersistedEvent) => JSON.stringify([eventRunId(event), event.request_id]);
  const filesByRequest = new Map<string, Set<WorkspaceItem>>();
  for (const event of events) {
    if (!event.request_id || event.actor?.kind === 'human') continue;
    let item: WorkspaceItem | undefined;
    if (event.type === 'candidate.discovered' && typeof event.payload.file_id === 'string') {
      item = byFileId.get(event.payload.file_id);
    } else if (event.type === 'workspace.item_added') {
      const added = event.payload.item as Partial<WorkspaceItem> | undefined;
      if (added?.id) item = byItemId.get(added.id);
    }
    if (!item) continue;
    const key = requestKey(event);
    const files = filesByRequest.get(key) ?? new Set<WorkspaceItem>();
    files.add(item);
    filesByRequest.set(key, files);
  }

  const rounds = Array.from(roundByTurn.values(), number => ({ number, files: new Map<string, Passages>() }));
  const matched = new Set<string>();
  const unassignedPassages = new Map<string, Passages>();
  for (const event of events) {
    if (event.type !== 'tool.completed' || event.actor?.kind === 'human') continue;
    const tool = String(event.payload.tool ?? '');
    const sourceSearch = sourceSearchTools.has(tool);
    if (!sourceSearch && !passageSearchTools.has(tool)) continue;
    const number = roundFor(event);
    const round = number === undefined ? undefined : rounds[number - 1];
    if (!round && tool !== 'flash.search') continue;

    const record = (item: WorkspaceItem, hit?: SearchHit) => {
      if (round) matched.add(item.id);
      const files = round?.files ?? unassignedPassages;
      const ranges = files.get(item.id) ?? new Map<string, SearchHit>();
      const locator = hit?.locator;
      const ref = hit?.resource_ref;
      const currentLocation = tool === 'flash.search'
        ? hit?.item_id === item.id && ref?.type === 'file' && ref.file_id === item.file_id
          && ref.source_id === item.source_id && ref.version === item.version && item.version_state === 'valid'
        : (!ref?.version || ref.version === item.version) && (!item.version_state || item.version_state === 'valid');
      if (hit && currentLocation && locator?.kind === 'lines' && typeof locator.start === 'number' && typeof locator.end === 'number') {
        const key = JSON.stringify([locator.start, locator.start_char ?? 0, locator.end, locator.end_char ?? null]);
        ranges.set(key, hit);
      }
      if (round || ranges.size) files.set(item.id, ranges);
    };

    const discovered = sourceSearch ? filesByRequest.get(requestKey(event)) : undefined;
    discovered?.forEach(item => record(item));
    // Older name/path results may provide paths without file IDs.
    const sourceId = discovered?.values().next().value?.source_id ?? onlySourceId;
    const trace = event.payload.trace as { hits?: SearchHit[] } | undefined;
    if (!Array.isArray(trace?.hits)) continue;
    for (const hit of trace.hits) {
      if (!hit || typeof hit !== 'object') continue;
      const ref = hit.resource_ref;
      const fileId = ref?.file_id ?? hit.file_id;
      const identified = byItemId.get(hit.item_id ?? '') ?? (typeof fileId === 'string' ? byFileId.get(fileId) : undefined);
      const item = identified ?? (sourceSearch && sourceId && hit.relative_path
        ? byPath.get(JSON.stringify([sourceId, hit.relative_path]))
        : undefined);
      if (!item || (fileId && fileId !== item.file_id) || (ref?.source_id && ref.source_id !== item.source_id)) continue;
      record(item, hit);
    }
  }

  // Saved Flash passages without a round remain accessible alongside grouped results.
  const ungrouped = items.filter(item => !matched.has(item.id) || unassignedPassages.has(item.id));
  return {
    rounds: rounds.map(({ number, files }) => ({ number, passages: files, items: items.filter(item => files.has(item.id)) })),
    manual: ungrouped.filter(item => item.actor?.kind === 'human'),
    other: ungrouped.filter(item => item.actor?.kind !== 'human'),
    unassignedPassages,
  };
}
