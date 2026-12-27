import { useEffect, useState } from 'react';
import { t } from './uiLocale';
import type { PersistedEvent } from './api/session';
import { errorLabel, statusLabel } from './zh';

interface TraceChild {
  seq: number;
  path: string;
  action: 'added' | 'removed';
}

interface TraceEntry {
  key: string;
  seq: number;
  requestId: string;
  actor: string;
  tool: string | null;
  status: 'completed' | 'running' | 'failed';
  startedAt: string | null;
  endedAt: string | null;
  children: TraceChild[];
  reason: string | null;
  trace: Record<string, unknown>;
}

const TOOL_LABELS: Record<string, string> = {
  'source.inventory': '查询目录元数据',
  'source.directory_stats': '统计目录文件',
  'workspace.scope': '设置目录检索范围',
  'source.search_name': '匹配文件名',
  'source.search_path': '匹配资料路径',
  'source.browse': '浏览资料目录',
  'workspace.add': '加入工作区',
  'workspace.list': '列出工作区文件',
  'workspace.remove': '移出工作区',
  'workspace.read': '读取原文',
  'workspace.read_many': '批量读取原文',
  'workspace.rg': '搜索工作区正文',
  'workspace.search': '检索工作区',
  'workspace.status': '检查工作区状态',
  'source.sparse_search': '资料源关键词检索',
  'source.dense_search': '资料源语义检索',
  'retrieval.sparse': '关键词检索',
  'retrieval.dense': '语义检索',
  'evidence.commit': '保存原文证据',
  'evidence.commit_many': '批量保存证据',
  'evidence.verify': '校验证据版本',
};

function sourceSearchTool(method: unknown) {
  if (method === 'sparse') return 'source.sparse_search';
  if (method === 'dense') return 'source.dense_search';
  return null;
}

export function sourceSearchLabel(method: unknown): string {
  if (method === 'mixed') return t("资料源语义与关键词检索");
  const tool = sourceSearchTool(method);
  return t(tool ? TOOL_LABELS[tool] : "资料源检索");
}

function actorLabel(kind: string): string {
  if (kind === 'human') return t("用户");
  if (kind === 'agent') return t("智能体");
  return t("系统");
}

function compactNumber(value: number): string {
  if (value < 1_000) return String(value);
  if (value < 1_000_000) return `${(value / 1_000).toFixed(value >= 100_000 ? 0 : 1)}k`;
  return t("{0}分钟", [(value / 1_000_000).toFixed(1)]);
}

function formatDuration(milliseconds: number): string {
  if (milliseconds < 1_000) return t("{0}毫秒", [Math.max(1, Math.round(milliseconds))]);
  if (milliseconds < 60_000) return t("{0}秒", [(milliseconds / 1_000).toFixed(milliseconds >= 10_000 ? 1 : 2)]);
  const minutes = Math.floor(milliseconds / 60_000);
  const seconds = Math.round((milliseconds % 60_000) / 1_000);
  return t("{0}分钟 {1}秒", [minutes, seconds]);
}

function eventTime(event: PersistedEvent): string | null {
  return typeof event.created_at === 'string' ? event.created_at : null;
}

function duration(entry: TraceEntry): number {
  if (!entry.startedAt || !entry.endedAt) return 0;
  const start = Date.parse(entry.startedAt);
  const end = Date.parse(entry.endedAt);
  return Number.isFinite(start) && Number.isFinite(end) ? Math.max(0, end - start) : 0;
}

function itemPath(event: PersistedEvent, knownPaths: Map<string, string>): string {
  const item = event.payload.item as Record<string, unknown> | undefined;
  const direct = item?.relative_path;
  const itemId = event.type === 'workspace.item_removed' ? event.payload.item_id : item?.id;
  if (typeof direct === 'string') {
    if (typeof itemId === 'string') knownPaths.set(itemId, direct);
    return direct;
  }
  if (typeof itemId === 'string') return knownPaths.get(itemId) ?? itemId;
  return t("工作区文件");
}

function traceEntries(events: PersistedEvent[]): TraceEntry[] {
  const knownPaths = new Map<string, string>();
  events.forEach((event) => {
    if (event.type !== 'workspace.item_added') return;
    const item = event.payload.item as Record<string, unknown> | undefined;
    if (typeof item?.id === 'string' && typeof item.relative_path === 'string') knownPaths.set(item.id, item.relative_path);
  });

  const groups = new Map<string, TraceEntry>();
  events.forEach((event) => {
    const isTool = event.type === 'tool.started' || event.type === 'tool.completed' || event.type === 'tool.failed';
    const isItem = event.type === 'workspace.item_added' || event.type === 'workspace.item_removed';
    if (!isTool && !isItem) return;
    const requestId = event.request_id ?? `event-${event.seq}`;
    let entry = groups.get(requestId);
    if (!entry) {
      entry = {
        key: requestId,
        seq: event.seq,
        requestId,
        actor: event.actor?.kind ?? 'system',
        tool: null,
        status: isTool && event.type === 'tool.started' ? 'running' : 'completed',
        startedAt: eventTime(event),
        endedAt: eventTime(event),
        children: [],
        reason: null,
        trace: {},
      };
      groups.set(requestId, entry);
    }
    entry.seq = Math.min(entry.seq, event.seq);
    if (event.actor?.kind) entry.actor = event.actor.kind;
    if (typeof event.payload.tool === 'string') entry.tool = event.payload.tool;
    if (event.payload.trace && typeof event.payload.trace === 'object') {
      entry.trace = { ...entry.trace, ...(event.payload.trace as Record<string, unknown>) };
    }
    if (event.type === 'tool.started') {
      entry.tool = typeof event.payload.tool === 'string' ? event.payload.tool : entry.tool;
      entry.status = 'running';
      entry.startedAt = eventTime(event) ?? entry.startedAt;
    } else if (event.type === 'tool.completed') {
      entry.status = 'completed';
      entry.endedAt = eventTime(event) ?? entry.endedAt;
    } else if (event.type === 'tool.failed') {
      entry.status = 'failed';
      entry.endedAt = eventTime(event) ?? entry.endedAt;
      const error = event.payload.error;
      if (error && typeof error === 'object') {
        const value = error as Record<string, unknown>;
        entry.trace = {
          ...entry.trace,
          error_code: typeof value.code === 'string' ? value.code : undefined,
          error_message: typeof value.message === 'string' ? value.message : undefined,
          error_retryable: typeof value.retryable === 'boolean' ? value.retryable : undefined,
        };
      }
    } else {
      const item = event.payload.item as Record<string, unknown> | undefined;
      const reason = event.payload.reason ?? item?.reason;
      if (typeof reason === 'string') entry.reason = reason;
      entry.children.push({
        seq: event.seq,
        path: itemPath(event, knownPaths),
        action: event.type === 'workspace.item_added' ? 'added' : 'removed',
      });
      entry.endedAt = eventTime(event) ?? entry.endedAt;
    }
  });
  return [...groups.values()].sort((left, right) => left.seq - right.seq);
}

function folderName(reason: string | null): string | null {
  if (!reason) return null;
  const match = reason.match(/(?:Source directory:|资料源目录：)\s*(.+)$/iu);
  return match?.[1]?.trim() || null;
}

function entryTitle(entry: TraceEntry): string {
  if (entry.tool === 'flash.search') return sourceSearchLabel(entry.trace.method);
  const added = entry.children.filter((child) => child.action === 'added').length;
  const removed = entry.children.filter((child) => child.action === 'removed').length;
  if (removed > 1 && (entry.reason?.includes('Cleared all Workspace') || entry.reason?.includes('用户主动清空工作区'))) return t("清空工作区文件");
  const folder = folderName(entry.reason);
  if (added > 1 && folder) return t("加入目录文件 · {0}", [folder]);
  if (entry.tool === 'workspace.add' && added === 1) return t("加入文件到工作区");
  if (entry.tool === 'workspace.remove' && removed === 1) return t("从工作区移出文件");
  if (entry.tool) return t(TOOL_LABELS[entry.tool] ?? entry.tool.replaceAll('.', ' '));
  if (added) return added > 1 ? t("加入多个文件到工作区") : t("加入文件到工作区");
  if (removed) return removed > 1 ? t("从工作区移出多个文件") : t("从工作区移出文件");
  return t("工作区变化");
}

function entryCall(entry: TraceEntry): string {
  const files = entry.children.length;
  if (entry.tool) return `${entry.tool}(…)`;
  if (entry.children[0]?.action === 'removed') return `workspace.remove(${files} ${files === 1 ? t("个文件") : t("个文件")})`;
  return `workspace.add(${files} ${files === 1 ? t("个文件") : t("个文件")})`;
}

const TOOL_ACTIONS: Record<string, string> = {
  'source.inventory': '查看目录里有哪些文件',
  'source.directory_stats': '统计目录里的文件数量',
  'source.tree': '查看资料源的目录结构',
  'source.list': '查看资料源中的文件和目录',
  'source.browse': '浏览资料源目录',
  'source.stat': '查看指定文件的信息',
  'source.index_status': '检查资料是否已经可以检索',
  'source.search_name': '按文件名查找资料源文件',
  'source.search_path': '按路径查找资料源文件',
  'source.sparse_search': '用关键词查找资料源文件',
  'source.dense_search': '按意思查找相关资料源文件',
  'retrieval.sparse': '用关键词查找资料',
  'retrieval.dense': '按意思查找相关资料',
  'workspace.scope': '设置后续查找资料的目录范围',
  'workspace.add': '将资料加入工作区',
  'workspace.remove': '将资料移出工作区',
  'workspace.list': '查看工作区里有哪些资料',
  'workspace.tree': '查看工作区的目录结构',
  'workspace.status': '查看工作区容量和剩余用量',
  'workspace.read': '读取工作区中的原文',
  'workspace.read_many': '读取多个工作区文件的正文',
  'workspace.rg': '在工作区正文中查找匹配内容',
  'workspace.search': '在工作区正文中搜索相关内容',
  'workspace.refresh': '获取工作区资料的最新版本',
  'evidence.commit': '保存原文作为回答依据',
  'evidence.commit_many': '批量保存原文作为回答依据',
  'evidence.list': '查看已经保存的原文证据',
  'evidence.verify': '检查证据对应的原文是否有变化',
  'session.list': '查看已有的历史调查',
  'session.search': '查找相关的历史调查',
  'session.get': '查看历史调查的信息',
  'session.attach': '将历史调查加入工作区供本次研究参考',
  'session.checkpoint': '保存当前调查进度',
  'session.resume': '恢复之前保存的调查上下文',
  'session.fork': '从已有调查创建独立的研究',
  'task.update': '更新当前研究的目标和进度',
};

const SEARCH_EXPLANATIONS: Record<string, string> = {
  'source.search_name': '按文件名查找“{0}”：{1}。',
  'source.search_path': '按文件路径查找“{0}”：{1}。',
  'source.sparse_search': '用关键词“{0}”查找资料源：{1}。',
  'source.dense_search': '查找与“{0}”意思相关的资料源文件：{1}。',
  'retrieval.sparse': '用关键词“{0}”查找资料：{1}。',
  'retrieval.dense': '查找与“{0}”意思相关的资料：{1}。',
  'workspace.rg': '在工作区正文中查找“{0}”：{1}。',
  'workspace.search': '在工作区正文中搜索“{0}”：{1}。',
};

const FAILURE_EXPLANATIONS: Record<string, string> = {
  NOT_ADMITTED: '所需文件还没加入工作区，暂时无法访问正文。',
  QUOTE_NOT_COVERED: '引用位置与已读取的原文范围不一致，需要重新确认引用位置。',
  RANGE_INVALID: '请求的行号或续读位置无效，需要按文件的实际范围重新读取。',
  CURSOR_INVALID: '列表的续看位置已经失效，需要重新获取列表。',
  CAPACITY_EXCEEDED: '工作区剩余位置不够，需要先移出不需要的资料或增加容量。',
  INDEX_NOT_READY: '资料还不能用这种方式检索，需要先完成对应的索引构建。',
  STALE_RESOURCE: '原文件版本已变化，需要更新后重试。',
  REVISION_CONFLICT: '操作期间工作区或会话已发生变化，需要刷新后重试。',
  PERMISSION_DENIED: '当前没有访问这些资料或执行此操作的权限。',
  RESOURCE_NOT_FOUND: '需要的资料或会话不存在，可能已被移除。',
  UNSUPPORTED_FORMAT: '这个文件格式暂时不支持读取正文。',
  INVALID_ARGUMENT: '提供的参数不符合要求，需要调整后重试。',
  BUDGET_EXCEEDED: '本次研究可用的读取或调用额度已用完。',
  TOOL_BUDGET_EXCEEDED: '本次研究可用的工具调用次数已用完。',
  RETRIEVAL_BUDGET_EXCEEDED: '本次研究可用的检索次数已用完。',
  READ_BUDGET_EXCEEDED: '本次研究可用的原文读取额度已用完。',
  BACKEND_UNAVAILABLE: '服务暂时无法连接，需要检查连接后重试。',
  DEADLINE_EXCEEDED: '这次操作等待超时，尚未取得结果。',
  REQUEST_IN_PROGRESS: '同一个请求还在处理中，暂时不能重复执行。',
  RUN_NOT_ACTIVE: '研究已暂停或结束，当前操作不能继续。',
};

function entryExplanation(entry: TraceEntry, paused = false): string {
  const { trace, tool } = entry;
  const notes: string[] = [];
  const added = entry.children.filter(child => child.action === 'added').length;
  const removed = entry.children.filter(child => child.action === 'removed').length;
  const actionTool = tool === 'flash.search' ? sourceSearchTool(trace.method) : tool;
  const action = t(TOOL_ACTIONS[actionTool ?? ''] ?? (tool === 'flash.search' ? '搜索资料源' : removed ? '将资料移出工作区' : added ? '将资料加入工作区' : '执行此操作'));
  let text: string;
  if (entry.status === 'running') {
    text = paused ? t('这一步已暂停，尚未返回结果：{0}。', [action]) : t('正在{0}，请稍候。', [action]);
  } else if (entry.status === 'failed') {
    const reason = typeof trace.error_code === 'string' ? FAILURE_EXPLANATIONS[trace.error_code] : undefined;
    text = t('这次没能{0}。{1}', [action, reason ? t(reason) : t('具体原因见下方错误信息。')]);
  } else if (tool === 'flash.search' && typeof trace.hit_count === 'number') {
    text = t('检索“{0}”，返回 {1} 个片段。', [String(trace.query ?? ''), trace.hit_count]);
  } else {
    text = t('已{0}。', [action]);

    const count = tool === 'workspace.rg' || tool === 'workspace.search' ? trace.hit_count : trace.result_count;
    if (tool && SEARCH_EXPLANATIONS[tool]) {
      const outcome = typeof count !== 'number' ? t('已返回检索结果，数量未记录')
        : tool.startsWith('workspace.')
          ? count === 1 ? t('找到一处匹配') : count ? t('找到 {0} 处匹配', [count]) : t('没有找到匹配内容')
          : count === 1 ? t('找到一个文件') : count ? t('找到 {0} 个文件', [count]) : t('没有找到匹配文件');
      text = typeof trace.query === 'string' && trace.query
        ? t(SEARCH_EXPLANATIONS[tool], [trace.query, outcome]) : t('已{0}。{1}。', [action, outcome]);
      if (tool.startsWith('workspace.') && typeof trace.searched_item_count === 'number') notes.push(t('本次实际搜索了 {0} 个文件。', [trace.searched_item_count]));
      if (tool.startsWith('source.') && typeof trace.top_k === 'number') notes.push(t('本次最多返回 {0} 个文件。', [trace.top_k]));
      if (trace.incomplete === true) notes.push(t('搜索尚未覆盖全部文件。'));
    } else if (['source.inventory', 'source.directory_stats', 'workspace.scope'].includes(tool ?? '') && typeof trace.total_files === 'number') {
      const path = typeof trace.directory_path === 'string' && trace.directory_path ? trace.directory_path : t('资料源根目录');
      text = t('查看了目录“{0}”，当前统计到 {1} 个文件。', [path, trace.total_files]);
      if (trace.scan_complete === false) notes.push(t('目录统计尚不完整，这不是全部文件的数量。'));
      if (tool !== 'source.directory_stats') notes.push(t('该目录已保存为后续查找资料的范围。'));
    } else if (tool === 'source.index_status' && typeof trace.sparse_status === 'string' && typeof trace.dense_status === 'string') {
      text = t('检索可用性检查：关键词检索{0}，语义检索{1}。', [statusLabel(trace.sparse_status), statusLabel(trace.dense_status)]);
    } else if (tool === 'workspace.read' || tool === 'workspace.read_many') {
      if (tool === 'workspace.read_many' && typeof trace.read_count === 'number') {
        text = typeof trace.returned_chars === 'number'
          ? t('读取了 {0} 个文件的正文，共 {1} 个字符。', [trace.read_count, trace.returned_chars])
          : t('读取了 {0} 个文件的正文。', [trace.read_count]);
      } else if (typeof trace.relative_path === 'string') {
        const locator = trace.locator as { start?: number; end?: number } | undefined;
        text = typeof locator?.start === 'number' && typeof locator.end === 'number'
          ? t('读取了“{0}”第 {1}–{2} 行的原文。', [trace.relative_path, locator.start, locator.end])
          : t('读取了“{0}”的原文。', [trace.relative_path]);
      }
      if (trace.truncated === true || (Array.isArray(trace.reads) && trace.reads.some(read => read?.truncated === true))) notes.push(t('部分正文未读完，仍可继续读取。'));
    } else if (tool === 'evidence.commit_many' && typeof trace.committed_evidence_count === 'number') {
      text = t('保存了 {0} 条原文证据，供回答引用。', [trace.committed_evidence_count]);
    } else if (tool === 'evidence.commit') {
      text = t('保存了一条原文证据，供回答引用。');
    } else if (tool === 'evidence.verify' && typeof trace.evidence_count === 'number') {
      text = t('检查了 {0} 条证据对应的原文版本。', [trace.evidence_count]);
      const states = trace.version_states as Record<string, number> | undefined;
      const changed = Object.entries(states ?? {}).filter(([state]) => state !== 'valid').reduce((sum, [, count]) => sum + (typeof count === 'number' ? count : 0), 0);
      if (changed) notes.push(t('其中 {0} 条的原文已变化或无法访问。', [changed]));
      else if (states?.valid === trace.evidence_count && trace.evidence_count > 0) notes.push(t('原文版本均未变化。'));
    } else if (typeof trace.listed_item_count === 'number') {
      text = tool === 'workspace.list' ? t('列出了工作区中的 {0} 项资料。', [trace.listed_item_count])
        : tool === 'session.list' ? t('列出了 {0} 条历史调查。', [trace.listed_item_count])
          : tool === 'evidence.list' ? t('列出了 {0} 条已保存的证据。', [trace.listed_item_count])
            : t('列出了 {0} 个文件或目录。', [trace.listed_item_count]);
      if (trace.has_more === true) notes.push(t('还有更多资料可继续查看。'));
    } else if (tool === 'workspace.status' && typeof trace.active_file_count === 'number' && typeof trace.file_capacity === 'number') {
      text = t('工作区已有 {0} 个文件，还能加入 {1} 个。', [trace.active_file_count, Math.max(0, trace.file_capacity - trace.active_file_count)]);
    } else if (tool === 'workspace.add' || (!tool && added)) {
      text = t('已处理将资料加入工作区的请求。');
      if (typeof trace.unchanged_item_count === 'number' && trace.unchanged_item_count > 0) notes.push(t('其中 {0} 项资料已在工作区，无需重复加入。', [trace.unchanged_item_count]));
    } else if (tool === 'workspace.remove' || (!tool && removed)) {
      text = t('已处理从工作区移出资料的请求。');
    }
  }
  if (entry.status === 'completed' && typeof trace.result_count === 'number' && trace.result_count > 0 && typeof trace.new_file_count === 'number' && typeof trace.existing_file_count === 'number') {
    notes.push(t('其中 {0} 个是本次新加入，{1} 个原已在工作区。', [trace.new_file_count, trace.existing_file_count]));
    const images = typeof trace.image_not_admitted_count === 'number' ? trace.image_not_admitted_count : 0;
    if (images > 0) notes.push(t('另有 {0} 个是图片，智能体目前只读取文本，因此未加入工作区。', [images]));
    const other = typeof trace.not_admitted_file_count === 'number' ? trace.not_admitted_file_count - images : 0;
    if (other > 0) notes.push(t('另有 {0} 个匹配文件未在本次检索中自动加入。', [other]));
  } else if (added && tool !== 'session.attach') {
    notes.push(t('已将 {0} 个新文件加入工作区。', [added]));
    if (entry.status === 'completed' && tool?.startsWith('source.') && typeof trace.result_count === 'number' && trace.result_count > added) notes.push(t('其余 {0} 个文件是否已在工作区，暂未确认。', [trace.result_count - added]));
  }
  if (removed) notes.push(t('已从工作区移出 {0} 项资料，原始资料仍保留。', [removed]));
  return [text, ...notes].join(' ');
}

interface TraceDetail { label: string; value: string }

function budgetDetail(value: unknown): string | null {
  if (!value || typeof value !== 'object') return null;
  const pair = value as Record<string, unknown>;
  return typeof pair.used === 'number' && typeof pair.max === 'number'
    ? `${compactNumber(pair.used)} / ${compactNumber(pair.max)}` : null;
}

function entryDetails(entry: TraceEntry): TraceDetail[] {
  const trace = entry.trace;
  const details: TraceDetail[] = [];
  if (typeof trace.error_message === 'string') details.push({ label: t("错误"), value: entry.tool === 'flash.search' ? trace.error_message : errorLabel(trace.error_message, typeof trace.error_code === 'string' ? trace.error_code : undefined) });
  if (typeof trace.error_code === 'string') details.push({ label: t("错误代码"), value: trace.error_code });
  if (typeof trace.query === 'string' && trace.query) details.push({ label: t("检索词"), value: trace.query });
  if (typeof trace.fallback_reason === 'string' && trace.fallback_reason) details.push({ label: t("Dense 回退原因"), value: trace.fallback_reason });
  if (Array.isArray(trace.incomplete_sources)) {
    const unfinished = trace.incomplete_sources.flatMap(source => {
      if (!source || typeof source.display_name !== 'string') return [];
      const reason = source.reason === 'deadline' ? t("检索截止") : t("索引不可用");
      return [`${source.display_name} · ${reason}`];
    });
    if (unfinished.length) details.push({ label: t("未查完的资料源"), value: unfinished.join('；') });
  }
  if (entry.tool === 'flash.search' && Array.isArray(trace.skipped_items)) {
    const skipped = trace.skipped_items.flatMap(item => {
      if (!item || typeof item.relative_path !== 'string') return [];
      const code = typeof item.reason === 'string' ? item.reason : '';
      const explanation = FAILURE_EXPLANATIONS[code];
      const reason = code === 'RESOURCE_MISSING' ? statusLabel('missing') : explanation ? t(explanation) : code;
      return [item.relative_path + (reason ? ` · ${reason}` : '')];
    });
    if (skipped.length) details.push({ label: t("跳过的候选片段"), value: skipped.join('；') });
  }
  if (typeof trace.match_mode === 'string' && trace.match_mode) details.push({ label: t("匹配方式"), value: trace.match_mode === 'literal' ? t("字面匹配") : trace.match_mode });
  if (typeof trace.result_count === 'number') details.push({ label: t("结果"), value: `${trace.result_count} ${trace.result_count === 1 ? t("项匹配") : t("项匹配")}${typeof trace.top_k === 'number' ? t(" · 请求前 {0}", [trace.top_k]) : ''}` });
  if (typeof trace.score_kind === 'string') details.push({ label: t("评分方式"), value: trace.score_kind });
  if (typeof trace.generation === 'string') details.push({ label: t("索引"), value: trace.generation });
  const added = entry.children.filter(child => child.action === 'added').length;
  const removed = entry.children.filter(child => child.action === 'removed').length;
  if (added) details.push({ label: t("工作区"), value: t("{0} 个文件已加入", [added]) });
  if (typeof trace.existing_file_count === 'number' && trace.existing_file_count > 0) details.push({ label: t("已在工作区"), value: t("{0} 个文件，无需重复加入", [trace.existing_file_count]) });
  if (typeof trace.not_admitted_file_count === 'number' && trace.not_admitted_file_count > 0) details.push({ label: t("本次未加入"), value: t("{0} 个文件", [trace.not_admitted_file_count]) });
  if (removed) details.push({ label: t("工作区"), value: t("{0} 个文件已移出", [removed]) });
  if (typeof trace.relative_path === 'string') details.push({ label: t("文件"), value: trace.relative_path });
  const locator = trace.locator && typeof trace.locator === 'object' ? trace.locator as Record<string, unknown> : null;
  if (typeof locator?.start === 'number' && typeof locator.end === 'number') details.push({ label: t("行号"), value: `${locator.start}–${locator.end}` });
  if (typeof trace.returned_chars === 'number') details.push({ label: t("读取"), value: t("{0} 个字符{1}{2}", [compactNumber(trace.returned_chars), trace.eof === true ? t(" · 文件结尾") : '', trace.truncated === true ? t(" · 已截断") : '']) });
  if (typeof trace.read_count === 'number') details.push({ label: t("文件"), value: t("{0} 个已读取", [trace.read_count]) });
  if (typeof trace.hit_count === 'number') details.push({ label: t("匹配"), value: `${trace.hit_count}${trace.incomplete === true ? t(" · 覆盖不完整") : ''}` });
  if (typeof trace.searched_item_count === 'number') details.push({ label: t("检索范围"), value: `${trace.searched_item_count} ${trace.searched_item_count === 1 ? t("个文件") : t("个文件")}` });
  if (typeof trace.listed_item_count === 'number') details.push({ label: t("已列出"), value: `${trace.listed_item_count} ${trace.listed_item_count === 1 ? t("项") : t("项")}${trace.has_more === true ? t(" · 还有更多") : ''}` });
  if (typeof trace.active_file_count === 'number' && typeof trace.file_capacity === 'number') details.push({ label: t("工作区"), value: t("{0} / {1} 个文件", [trace.active_file_count, trace.file_capacity]) });
  if (typeof trace.evidence_id === 'string') details.push({ label: t("证据编号"), value: trace.evidence_id });
  if (typeof trace.committed_evidence_count === 'number') details.push({ label: t("证据"), value: t("{0} 条已保存", [trace.committed_evidence_count]) });
  if (typeof trace.claim === 'string' && trace.claim) details.push({ label: t("结论"), value: trace.claim });
  if (typeof trace.version_state === 'string') details.push({ label: t("版本"), value: statusLabel(trace.version_state) });
  if (typeof trace.evidence_count === 'number') {
    const states = trace.version_states && typeof trace.version_states === 'object' ? trace.version_states as Record<string, unknown> : {};
    const valid = typeof states.valid === 'number' ? t(" · {0} 条有效", [states.valid]) : '';
    const changed = Object.entries(states).filter(([state]) => state !== 'valid').reduce((sum, [, count]) => sum + (typeof count === 'number' ? count : 0), 0);
    details.push({ label: t("证据"), value: t("{0} 条已检查{1}{2}", [trace.evidence_count, valid, changed ? t(" · {0} 条已变化", [changed]) : '']) });
  }
  const read = budgetDetail(trace.read);
  const toolCalls = budgetDetail(trace.tool_calls);
  const retrieval = budgetDetail(trace.retrieval_calls);
  if (read) details.push({ label: t("读取预算"), value: t("{0} 个字符", [read]) });
  if (toolCalls) details.push({ label: t("工具调用"), value: toolCalls });
  if (retrieval) details.push({ label: t("检索调用"), value: retrieval });
  if (typeof trace.file_capacity === 'number' && typeof trace.active_file_count !== 'number') details.push({ label: t("文件容量"), value: String(trace.file_capacity) });
  if (typeof trace.workspace_revision === 'number') details.push({ label: t("修订版本"), value: String(trace.workspace_revision) });
  return details;
}

function TraceDetails({ entry }: { entry: TraceEntry }) {
  const details = entryDetails(entry);
  const hits = Array.isArray(entry.trace.hits) ? entry.trace.hits.filter((hit): hit is Record<string, unknown> => !!hit && typeof hit === 'object') : [];
  const listedItems = Array.isArray(entry.trace.items) ? entry.trace.items.filter((item): item is Record<string, unknown> => !!item && typeof item === 'object') : [];
  const batchReads = Array.isArray(entry.trace.reads) ? entry.trace.reads.filter((item): item is Record<string, unknown> => !!item && typeof item === 'object') : [];
  const evidenceItems = Array.isArray(entry.trace.evidence_items) ? entry.trace.evidence_items.filter((item): item is Record<string, unknown> => !!item && typeof item === 'object') : [];
  return <>{details.length ? <dl className="trace-detail-grid">{details.map(detail => <div key={`${detail.label}-${detail.value}`}><dt>{detail.label}</dt><dd title={detail.value}>{detail.value}</dd></div>)}</dl> : null}
    {hits.length ? <ol className="trace-search-results">{hits.map((hit, index) => {
      const path = typeof hit.relative_path === 'string' ? hit.relative_path : t("工作区文件");
      const locator = hit.locator && typeof hit.locator === 'object' ? hit.locator as Record<string, unknown> : null;
      const lines = typeof locator?.start === 'number' ? t("行号 {0}{1}", [locator.start, typeof locator.end === 'number' && locator.end !== locator.start ? `–${locator.end}` : '']) : typeof hit.match_kind === 'string' ? hit.match_kind : t("匹配文件");
      const detail = entry.trace.method === 'mixed' && hit.method ? `${sourceSearchLabel(hit.method)} · ${lines}` : lines;
      return <li key={`${path}-${lines}-${index}`}><div><strong title={path}>{path}</strong><span>{detail}</span></div>{typeof hit.text === 'string' && hit.text ? <p>{hit.text}</p> : null}</li>;
    })}</ol> : null}
    {listedItems.length ? <ul className="trace-resource-list">{listedItems.map((item, index) => {
      const path = typeof item.relative_path === 'string' ? item.relative_path : typeof item.resource_type === 'string' ? item.resource_type : t("工作区资料");
      const actor = item.actor === 'agent' ? t("智能体") : item.actor === 'human' ? t("用户") : t("系统");
      const state = typeof item.version_state === 'string' ? statusLabel(item.version_state) : null;
      return <li key={`${path}-${index}`}><strong title={path}>{path}</strong><span>{[actor, state].filter(Boolean).join(' · ')}</span></li>;
    })}</ul> : null}
    {batchReads.length ? <ul className="trace-resource-list">{batchReads.map((item, index) => {
      const path = typeof item.relative_path === 'string' ? item.relative_path : t("工作区文件");
      const locator = item.locator && typeof item.locator === 'object' ? item.locator as Record<string, unknown> : null;
      const range = typeof locator?.start === 'number' && typeof locator.end === 'number' ? t("行号 {0}–{1}", [locator.start, locator.end]) : t("读取");
      const chars = typeof item.returned_chars === 'number' ? t(" · {0} 个字符", [compactNumber(item.returned_chars)]) : '';
      return <li key={`${path}-${index}`}><strong title={path}>{path}</strong><span>{range}{chars}</span></li>;
    })}</ul> : null}
    {evidenceItems.length ? <ul className="trace-resource-list trace-evidence-list">{evidenceItems.map((item, index) => {
      const path = typeof item.relative_path === 'string' ? item.relative_path : t("证据");
      const claim = typeof item.claim === 'string' ? item.claim : typeof item.evidence_id === 'string' ? item.evidence_id : t("已保存");
      return <li key={`${path}-${index}`}><strong title={path}>{path}</strong><p>{claim}</p></li>;
    })}</ul> : null}
    {entry.children.length ? <ul className="trace-children">{entry.children.map(child => <li key={`${child.seq}-${child.path}`}><span aria-hidden="true">{child.action === 'added' ? '+' : '−'}</span><span title={child.path}>{child.path}</span></li>)}</ul> : null}</>;
}

function totalTokens(events: PersistedEvent[]): number | null {
  const byRun = new Map<string, number>();
  events.forEach((event) => {
    if (event.type !== 'backend.usage') return;
    const usage = event.payload.usage as Record<string, unknown> | undefined;
    const reported = usage?.reported as Record<string, unknown> | undefined;
    const total = reported?.total as Record<string, unknown> | undefined;
    const value = usage?.total_tokens ?? total?.totalTokens;
    const runId = event.run_id ?? (typeof event.payload.run_id === 'string' ? event.payload.run_id : `event-${event.seq}`);
    if (typeof value === 'number') byRun.set(runId, Math.max(byRun.get(runId) ?? 0, value));
  });
  return byRun.size ? [...byRun.values()].reduce((sum, value) => sum + value, 0) : null;
}

function traceElapsed(events: PersistedEvent[]): number {
  const times = events.map(event => eventTime(event)).filter((value): value is string => value !== null)
    .map(value => Date.parse(value)).filter(Number.isFinite);
  return times.length > 1 ? Math.max(...times) - Math.min(...times) : 0;
}

// Only this small label ticks; tool details and token totals remain event-driven.
function TraceElapsed({ elapsed, activeSince }: { elapsed: number; activeSince: number | null }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (activeSince === null) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [activeSince]);
  const milliseconds = elapsed + (activeSince === null ? 0 : Math.max(0, now - activeSince));
  return milliseconds > 0 ? <> · {formatDuration(milliseconds)}</> : null;
}

function ActivityIcon() {
  return <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M2.8 10h3l1.5-4.2 3.1 8.4 1.9-5.1 1.1 2.4h3.8" /></svg>;
}

function operationKind(entry: TraceEntry): 'browse' | 'search' | 'read' | 'add' | 'remove' | 'evidence' | 'verify' | 'tool' {
  const tool = entry.tool ?? '';
  if (tool === 'source.browse' || tool === 'source.tree') return 'browse';
  if (tool.includes('search') || tool.startsWith('retrieval.')) return 'search';
  if (tool === 'workspace.read' || tool === 'workspace.read_many') return 'read';
  if (tool === 'workspace.add' || (!tool && entry.children.some(child => child.action === 'added'))) return 'add';
  if (tool === 'workspace.remove' || (!tool && entry.children.some(child => child.action === 'removed'))) return 'remove';
  if (tool === 'evidence.commit' || tool === 'evidence.commit_many') return 'evidence';
  if (tool === 'evidence.verify') return 'verify';
  return 'tool';
}

function OperationIcon({ entry }: { entry: TraceEntry }) {
  const kind = operationKind(entry);
  if (kind === 'browse') return <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M2.8 6.2h5l1.5 1.7h7.9v7.4H2.8zM2.8 6.2V4.7h5.1l1.4 1.5" /></svg>;
  if (kind === 'search') return <svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="8.6" cy="8.6" r="4.8" /><path d="m12.2 12.2 4.2 4.2" /></svg>;
  if (kind === 'read') return <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M4.2 3.2h8l3.1 3.1v10.5H4.2zM12.2 3.2v3.2h3.1M6.8 10h5.8M6.8 13h4.2" /></svg>;
  if (kind === 'add') return <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3.2 5.2h5l1.4 1.6h7.2v8H3.2zM10 9v4M8 11h4" /></svg>;
  if (kind === 'remove') return <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M5.2 6.3h9.6M7 6.3V4.5h6v1.8M6.3 6.3l.7 9.2h6l.7-9.2M8.8 9v4M11.2 9v4" /></svg>;
  if (kind === 'evidence') return <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M5 3.5h10v13l-5-3-5 3zM7.4 8.2l1.7 1.7 3.5-3.5" /></svg>;
  if (kind === 'verify') return <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 2.8 16 5v4.4c0 3.6-2.4 6-6 7.8-3.6-1.8-6-4.2-6-7.8V5zM7.2 9.8l1.8 1.8 3.8-4" /></svg>;
  return <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M4 6.2h12M4 10h12M4 13.8h8" /></svg>;
}

export function MessageTrace({ events, runId, runIds, active = false, paused = false }: { events: PersistedEvent[]; runId?: string | null; runIds?: string[]; active?: boolean; paused?: boolean }) {
  const ids = new Set(runIds ?? (runId ? [runId] : []));
  const runEvents = events.filter(event => ids.has(String(event.run_id ?? event.payload.run_id)));
  const entries = traceEntries(runEvents);
  const elapsed = [...ids].reduce((sum, id) => sum + traceElapsed(runEvents.filter(event => (event.run_id ?? event.payload.run_id) === id)), 0);
  const currentRunId = runId ?? runIds?.slice(-1)[0];
  const currentTimes = active && !paused ? runEvents
    .filter(event => (event.run_id ?? event.payload.run_id) === currentRunId)
    .map(event => Date.parse(event.created_at ?? '')).filter(Number.isFinite) : [];
  const activeSince = currentTimes.length ? Math.max(...currentTimes) : null;
  const tokens = totalTokens(runEvents);
  const summary = entries.length
    ? `${entries.length} ${t("次调用")}`
    : active ? t("处理中") : t("暂无工具调用");

  return <details className={`agent-trace${active ? ' active' : ''}${paused ? ' paused' : ''}`} open={active || undefined}>
    <summary><span className="trace-summary-icon"><ActivityIcon /></span><span className="trace-summary-name">{t("执行过程")}</span><span className="trace-summary-meta">{summary}<TraceElapsed elapsed={elapsed} activeSince={activeSince} />{tokens === null ? '' : t(" · {0} 词元", [compactNumber(tokens)])}</span></summary>
    <div className="process-stack">
      {!entries.length && active ? <div className="process-live"><span className="process-icon tool"><ActivityIcon /></span><span className="process-name">{t("准备研究")}</span><span className="process-meta">{t("执行中")}</span></div> : null}
      {!entries.length && !active ? <p className="process-empty">{t("此回答没有已记录的工具调用。")}</p> : entries.map(entry => <details key={entry.key} className={`process ${entry.status === 'completed' ? 'done' : entry.status === 'running' && paused ? 'paused' : entry.status}`}>
        <summary><span className={`process-icon ${operationKind(entry)}`}><OperationIcon entry={entry} /></span><span className="process-name">{entryTitle(entry)}</span><span className="process-meta">{entry.status === 'completed' ? t("完成") : entry.status === 'failed' ? t("失败") : paused ? t("已暂停") : t("执行中")}</span></summary>
        <div className="process-body"><div className="process-context">{[actorLabel(entry.actor), duration(entry) ? formatDuration(duration(entry)) : null, entry.children.length ? t("{0} {1} 工作区", [entry.children.length, entry.children[0]?.action === 'removed' ? t("移出") : t("加入")]) : null].filter(Boolean).join(' · ')}</div><div className="code-line">{entryCall(entry)}</div>
          <p className="trace-explanation">{entryExplanation(entry, paused)}</p>
          <TraceDetails entry={entry} />
        </div>
      </details>)}
    </div>
  </details>;
}

export function TracePanel({ events, paused = false }: { events: PersistedEvent[]; paused?: boolean }) {
  const entries = traceEntries(events);
  const elapsed = entries.reduce((sum, entry) => sum + duration(entry), 0);
  const tokens = totalTokens(events);
  if (!entries.length) return <section id="trace-inspector-panel" role="tabpanel" aria-label={t("执行记录")} className="inspector-empty trace-empty"><div className="inspector-empty-icon" aria-hidden="true">⌁</div><h3>{t("暂无执行记录")}</h3><p>{t("这里展示检索、原文读取、工作区变化和证据提交的实际工具记录。")}</p></section>;

  return <section id="trace-inspector-panel" role="tabpanel" aria-label={t("执行记录")} className="trace-panel">
    <div className="trace-overview" aria-label={t("执行统计")}>
      <div><span>{t("总计")}</span><strong>{formatDuration(elapsed)} · {entries.length} {entries.length === 1 ? t("次调用") : t("次调用")}</strong></div>
      <div><span>{t("词元")}</span><strong>{tokens === null ? '—' : compactNumber(tokens)}</strong></div>
    </div>
    <ol className="trace-timeline">
      {entries.map((entry) => {
        const elapsedEntry = duration(entry);
        const details = entryDetails(entry);
        const meta = [actorLabel(entry.actor), entry.tool === 'flash.search' ? statusLabel(entry.status) : null, elapsedEntry || (entry.tool === 'flash.search' && entry.status !== 'running') ? formatDuration(elapsedEntry) : null, entry.children.length ? t("{0} {1} 工作区", [entry.children.length, entry.children[0]?.action === 'removed' ? t("移出") : t("加入")]) : null].filter(Boolean).join(' · ');
        const content = <>
          <span className={`trace-status-dot ${entry.status}`} aria-hidden="true">{entry.status === 'failed' ? '!' : entry.status === 'running' ? '' : '✓'}</span>
          <div className="trace-entry-main"><div className="trace-entry-heading"><strong>{entryTitle(entry)}</strong><span className={`trace-actor ${entry.actor}`}>{actorLabel(entry.actor)}</span></div><span className="trace-entry-meta">{meta}</span><code>{entryCall(entry)}</code><p className="trace-explanation">{entryExplanation(entry, paused)}</p></div>
        </>;
        return <li key={entry.key} className={`trace-entry ${entry.status}`}>
          {entry.children.length || details.length ? <details><summary>{content}</summary><TraceDetails entry={entry} /></details> : <div className="trace-entry-row">{content}</div>}
        </li>;
      })}
    </ol>
  </section>;
}
