import { t } from './uiLocale';
import { useEffect, useState } from 'react';
import { newRequestId, request } from './api/client';
import type { components } from './api/generated';
import { statusLabel } from './zh';

export type RetrievalMode = 'sparse' | 'dense';
export type RetrievalTopK = 5 | 10 | 15 | 20;
type Status = components['schemas']['IndexStatus'];
type Operation = components['schemas']['IndexOperation'];

export function IndexControls({ sourceId, status, statusError, mode, topK, onMode, onTopK }: {
  sourceId: string;
  status: Status | null;
  statusError: boolean;
  mode: RetrievalMode;
  topK: RetrievalTopK;
  onMode: (mode: RetrievalMode) => void;
  onTopK: (topK: RetrievalTopK) => void;
}) {
  const [operation, setOperation] = useState<Operation | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [partial, setPartial] = useState(false);
  const [cancelRequested, setCancelRequested] = useState(false);
  const [activeAction, setActiveAction] = useState<'scan' | 'sparse' | 'dense' | null>(null);
  useEffect(() => {
    setOperation(null); setBusy(false); setCancelRequested(false); setActiveAction(null);
  }, [sourceId]);
  useEffect(() => {
    if (!operation || !['queued', 'running'].includes(operation.status)) return;
    let active = true;
    const timer = setInterval(() => {
      void request<Operation>(`/operations/${operation.operation_id}`).then(next => {
        if (active) {
          const running = ['queued', 'running'].includes(next.status);
          setOperation(next); setBusy(running);
          if (!running) setCancelRequested(false);
        }
      }).catch(e => { if (active) { setError(e.message); setBusy(false); } });
    }, 500);
    return () => { active = false; clearInterval(timer); };
  }, [operation]);
  useEffect(() => {
    if (!error) return;
    const timer = window.setTimeout(() => setError(''), 10000);
    return () => window.clearTimeout(timer);
  }, [error]);
  useEffect(() => {
    if (!operation || ['queued', 'running'].includes(operation.status)) return;
    setBusy(false);
    setCancelRequested(false);
    const timer = window.setTimeout(() => setOperation(null), 10000);
    return () => window.clearTimeout(timer);
  }, [operation]);
  async function build(kinds: Array<'sparse' | 'dense'> | null) {
    const kind = kinds?.[0] ?? null;
    setError(''); setOperation(null); setCancelRequested(false);
    setActiveAction(kind ?? 'scan');
    const current = kind ? status?.[kind] : null;
    if (kind && current?.status === 'ready' && current.pending === 0 && current.failed === 0 && current.stale_filtered === 0) {
      setBusy(false);
      setOperation({ operation_id: `local-${kind}-${Date.now()}`, status: 'succeeded', phase: kind,
        result: { [kind]: { indexed: current.indexed, reused: current.indexed, encoded: 0 } } });
      return;
    }
    setBusy(true);
    try {
      const result = await request<Operation>(`/sources/${sourceId}/${kinds ? 'reindex' : 'scan'}`, {
        method: 'POST', body: JSON.stringify({ request_id: newRequestId(),
          ...(kinds ? { kinds, force: false, allow_partial: partial } : {}) }),
      });
      setOperation(result);
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); setBusy(false); }
  }
  const builtResults = operation?.result && typeof operation.result === 'object'
    ? Object.values(operation.result).filter((value): value is Record<string, unknown> => !!value && typeof value === 'object')
    : [];
  const reusedAll = builtResults.length > 0 && builtResults.every(value => Number(value.indexed ?? 0) === Number(value.reused ?? -1));
  const actionLabel = activeAction === 'sparse' ? t("关键词") : activeAction === 'dense' ? t("语义") : t("资料源");
  const terminalOperation = !!operation && !['queued', 'running'].includes(operation.status);
  return <section className="index-controls" aria-label={t("资料源索引")}>
    <div className="index-controls-head"><div className="source-retrieval-copy"><strong>{t("资料源检索")}</strong><span>{t("先检索资料源，再选择需要阅读的文件。")}</span></div>
      <div className="retrieval-count-picker" role="group" aria-label={t("检索结果数量")}>{([5, 10, 15, 20] as const).map((value) => <button key={value} type="button" className={topK === value ? 'active' : ''} aria-pressed={topK === value} onClick={() => onTopK(value)}>{value}</button>)}</div>
    </div>
    <div className="retrieval-mode-picker" role="group" aria-label={t("检索方式")}>
        <button type="button" className={mode === 'sparse' ? 'active' : ''} aria-pressed={mode === 'sparse'} onClick={() => onMode('sparse')}><strong>{t("关键词")}</strong><small>BM25S</small></button>
        <button type="button" className={mode === 'dense' ? 'active' : ''} aria-pressed={mode === 'dense'} onClick={() => onMode('dense')}><strong>{t("语义")}</strong><small>{t("语义向量")}</small></button>
    </div>
    <div className="index-status-grid">
    {status && (['sparse', 'dense'] as const).map(kind => {
      const index = status[kind];
      const percent = index.coverage == null ? 0 : Math.round(index.coverage * 100);
      const isReady = index.status === 'ready' && index.pending === 0 && index.failed === 0 && index.stale_filtered === 0;
      const details = t("失败 {0} · 待处理 {1} · 已排除 {2} · 已变化 {3}{4}", [index.failed, index.pending, index.excluded, index.stale_filtered, index.generation ? t(" · 索引版本 {0} · 目录版本 {1}", [index.generation, index.catalog_generation]) : '']);
      return <div key={kind} className={`index-status-card${isReady ? ' ready' : ''}`} data-testid={`index-${kind}`} title={details}>
        <div className="index-status-head"><strong>{kind === 'sparse' ? t("关键词") : t("语义")}</strong><span className={`index-state ${isReady ? 'ready' : ''}`}><i />{isReady ? t("已就绪") : statusLabel(index.status)}</span></div>
        <div className="index-coverage"><span style={{ width: `${Math.max(0, Math.min(100, percent))}%` }} /></div>
        <small>{index.indexed}/{index.eligible}{t(" 个文件 · ")}{index.coverage == null ? t("覆盖率不可用") : t("{0}% 覆盖率", [percent])}{index.excluded ? t(" · {0} 个已排除", [index.excluded]) : ''}</small>
        {(index.failed > 0 || index.pending > 0 || index.stale_filtered > 0) && <small className="index-warning">{index.failed}{t(" 个失败 · ")}{index.pending}{t(" 个待处理 · ")}{index.stale_filtered}{t(" 个已变化")}</small>}
        {!isReady && index.last_error_code && <small className="index-warning" role="status">{index.last_error_code}</small>}
      </div>;
    })}
    </div>
    {statusError ? <p className="inline-error" role="status">{t("索引状态不可用")}</p> : null}
    {status && status[mode].status !== 'ready' ? <p className="index-readiness-notice" role="status"><svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="7.5" /><path d="M10 9v4M10 6.2h.01" /></svg><span>{status[mode].status === 'not_configured' ? t("语义检索尚未配置，可切换关键词检索。") : t("当前{0}索引未就绪，请先点击下方构建按钮。目录统计不需要正文检索索引。", [mode === 'sparse' ? t("关键词") : t("语义")])}</span></p> : null}
    <div className="index-actions">
      <button className="index-action-scan" type="button" disabled={busy} onClick={() => void build(null)}>{t("扫描资料源")}</button>
      <button className="index-action-sparse" type="button" disabled={busy} onClick={() => void build(['sparse'])}>{t("构建关键词索引")}</button>
      <button className="index-action-dense" type="button" disabled={busy} onClick={() => void build(['dense'])}>{t("构建语义索引")}</button>
    </div>
    <details className="index-advanced"><summary>{t("索引选项")}</summary><label><input type="checkbox" checked={partial} onChange={e => setPartial(e.target.checked)} />{t(" 允许启用不完整索引")}</label><small>{t("覆盖率对应当前目录快照；资料变化后请重新扫描。")}</small></details>
    {operation && <div className={`index-operation-row${terminalOperation ? ' terminal' : ''}`}><p className={`index-operation ${operation.status}`} role="status"><i aria-hidden="true" />
      {operation.status === 'succeeded' ? t("构建完成{0}", [reusedAll ? t(" · 已是最新") : ''])
        : operation.status === 'queued' || operation.status === 'running' ? `${actionLabel} ${operation.status === 'queued' ? t("排队中") : t("正在构建…")}`
          : operation.status === 'cancelled' ? t("已取消构建")
            : t("构建失败{0}", [operation.error ? ` · ${String(operation.error.code)}` : ''])}</p>
      {busy && <button className="index-cancel" type="button" aria-label={t("取消索引构建")} disabled={cancelRequested} onClick={() => {
        setCancelRequested(true);
        void request<Operation>(`/operations/${operation.operation_id}/cancel`, {
          method: 'POST', body: JSON.stringify({ request_id: newRequestId() }),
        }).then(next => {
          const running = ['queued', 'running'].includes(next.status);
          setOperation(next); setBusy(running);
          if (!running) setCancelRequested(false);
        }).catch(e => { setError(e.message); setCancelRequested(false); });
      }}>{cancelRequested ? t("正在取消…") : t("取消")}</button>}</div>}
    {error && <p className="index-error" role="alert">{error}</p>}
  </section>;
}
