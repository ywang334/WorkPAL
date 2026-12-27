import { dateLocale, t } from './uiLocale';
import { useEffect, useRef, useState } from 'react';
import { newRequestId, request, type HealthStatus, type Session } from './api/client';
import type { components } from './api/generated';

type ModelState = 'checking' | 'connected' | 'unavailable' | 'unknown';
type Models = components['schemas']['ModelListData'];
type Model = components['schemas']['ModelView'];
interface Connection {
  backend: string;
  models: Model[];
  defaultId?: string;
  status: 'checking' | 'ready' | 'unknown';
  error?: string;
  checkedAt?: Date;
}

const labels: Record<ModelState, string> = {
  checking: '正在检查模型', connected: '模型已连接',
  unavailable: '模型未连接', unknown: '模型状态未知',
};

export function ModelConnection({ backend, healthStatus, session, onSelected }: {
  backend: string; healthStatus: HealthStatus; session?: Session | null;
  onSelected?: (session: Session) => void;
}) {
  const [connection, setConnection] = useState<Connection>({ backend, models: [], status: 'checking' });
  const [refresh, setRefresh] = useState(0);
  const [open, setOpen] = useState(false);
  const [selecting, setSelecting] = useState<string | null>(null);
  const [selectionError, setSelectionError] = useState<string | null>(null);
  const container = useRef<HTMLDivElement>(null);
  const selectionController = useRef<AbortController>();
  const needsModel = backend === 'native' || backend === 'codex';

  useEffect(() => {
    if (!needsModel || healthStatus !== 'connected') return;
    setConnection({ backend, models: [], status: 'checking' });
    let active = true;
    let controller: AbortController | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const check = async () => {
      if (timer) clearTimeout(timer);
      controller?.abort();
      const current = new AbortController();
      controller = current;
      try {
        let result: Models;
        if (backend === 'native') {
          result = await request<Models>('/models', { method: 'GET' }, current.signal);
        } else {
          const legacy = await request<{ backends: Array<{ id: string; available: boolean; model?: string; error?: string }> }>('/backends', { method: 'GET' }, current.signal);
          const entry = legacy.backends.find((item) => item.id === backend);
          if (!entry) throw new Error(t("模型连接检查未返回有效结果"));
          result = { default_model_id: 'codex', models: [{ id: 'codex', name: entry.model ?? 'Codex', model: entry.model ?? 'Codex', available: entry.available, error: entry.error }] };
        }
        if (!active || current.signal.aborted) return;
        if (!Array.isArray(result.models) || !result.default_model_id) throw new Error(t("模型连接检查未返回有效结果"));
        setConnection({ backend, models: result.models, defaultId: result.default_model_id, status: 'ready', checkedAt: new Date() });
      } catch (error) {
        if (!active || current.signal.aborted) return;
        setConnection({ backend, models: [], status: 'unknown', error: error instanceof Error ? error.message : String(error), checkedAt: new Date() });
      } finally {
        if (active && !current.signal.aborted) timer = setTimeout(() => void check(), 30_000);
      }
    };
    const onVisible = () => { if (document.visibilityState !== 'hidden') void check(); };
    void check();
    window.addEventListener('focus', onVisible);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      active = false; controller?.abort();
      if (timer) clearTimeout(timer);
      window.removeEventListener('focus', onVisible);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [backend, healthStatus, needsModel, refresh]);

  useEffect(() => {
    setSelecting(null); setSelectionError(null);
    return () => selectionController.current?.abort();
  }, [session?.id]);

  useEffect(() => {
    if (!open) return;
    const onPointer = (event: PointerEvent) => {
      if (event.target instanceof Node && !container.current?.contains(event.target)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setOpen(false); };
    document.addEventListener('pointerdown', onPointer);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('pointerdown', onPointer);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const current = connection.backend === backend && healthStatus === 'connected' ? connection : undefined;
  const selectedId = backend === 'native' ? session?.model_id ?? current?.defaultId : current?.defaultId;
  const selected = current?.models.find((model) => model.id === selectedId);
  const status: ModelState = healthStatus !== 'connected'
    ? healthStatus === 'checking' ? 'checking' : 'unknown'
    : !current || current.status === 'checking' ? 'checking'
    : current.status === 'unknown' || !selected ? 'unknown'
    : selected.available ? 'connected' : 'unavailable';
  const label = needsModel ? t(labels[status]) : t("无需模型");
  const backendLabel = backend === 'native' ? t("LycheeRAG 智能体") : backend === 'codex' ? 'Codex' : t("模拟后端");
  const busy = session?.status === 'running';
  const selectModel = async (id: string) => {
    if (!session || !onSelected || backend !== 'native' || busy || selecting) return;
    const controller = new AbortController();
    selectionController.current?.abort();
    selectionController.current = controller;
    setSelecting(id); setSelectionError(null);
    try {
      const next = await request<Session>('/sessions/' + encodeURIComponent(session.id) + '/model', {
        method: 'POST', body: JSON.stringify({ request_id: newRequestId(), expected_revision: session.revision, model_id: id }),
      }, controller.signal);
      if (controller.signal.aborted) return;
      if (next.id !== session.id || next.model_id !== id) throw new Error(t("模型切换未返回有效会话"));
      onSelected(next);
    } catch (error) {
      if (!controller.signal.aborted) setSelectionError(error instanceof Error ? error.message : String(error));
    } finally {
      if (!controller.signal.aborted) setSelecting(null);
    }
  };

  return <div className="model-connection" ref={container}>
    <button className="runtime-badge model-connection-button" type="button" onClick={() => setOpen((value) => !value)} aria-label={t("查看模型连接：") + label} aria-expanded={open} title={backendLabel + ' · ' + (selected?.name ? t(selected.name) : label)}>
      <span className={'health-dot model-dot ' + (needsModel ? status : 'unknown')} aria-hidden="true" />
      <span className="model-connection-text"><strong>{backendLabel}</strong><small role="status" aria-live="polite">{selected ? t(selected.name) + ' · ' + (selected.available ? t("已连接") : t("未连接")) : label}</small></span>
      <svg className="model-menu-chevron" viewBox="0 0 20 20" aria-hidden="true"><path d="m5.5 8 4.5 4.5L14.5 8" /></svg>
    </button>
    {open ? <section className="model-connection-details" aria-label={t("模型连接详情")}>
      <div className="model-connection-heading"><strong>{backend === 'native' ? t("选择模型") : label}</strong><span className="model-connection-summary">{label}</span></div>
      <div className="model-option-list" aria-label={t("可配置模型")}>
        {current?.models.map((model) => <button type="button" className={'model-option' + (model.id === selectedId ? ' selected' : '')} key={model.id} aria-label={t("切换到 ") + t(model.name)} aria-pressed={model.id === selectedId} disabled={backend !== 'native' || !session || !onSelected || busy || !!selecting} onClick={() => void selectModel(model.id)}>
          <span className={'health-dot model-dot ' + (model.available ? 'connected' : 'unavailable')} aria-hidden="true" />
          <span className="model-option-text"><strong>{t(model.name)}</strong><small>{model.available ? t("可用") : t("未连接")}{model.id === selectedId ? t(" · 当前模型") : ''}</small></span>
          {selecting === model.id ? <span className="loading-spinner" aria-label={t("正在切换模型")} /> : model.id === selectedId ? <span className="model-option-check" aria-hidden="true">✓</span> : null}
        </button>)}
      </div>
      {status === 'unavailable' ? <p>{t("所选模型未连接。切换模型不会自动启动服务。")}</p> : null}
      {selected?.error || current?.error ? <p className="model-connection-error">{selected?.error ?? current?.error}</p> : null}
      {status === 'checking' ? <p>{t("正在检查模型端点…")}</p> : null}
      {busy ? <p>{t("请先暂停当前调查，再切换模型。")}</p> : null}
      {selectionError ? <p className="model-connection-error" role="alert">{selectionError}</p> : null}
      <div className="model-connection-footer">
        <small>{current?.checkedAt ? t("检查于 ") + current.checkedAt.toLocaleTimeString(dateLocale(), { hour12: false }) : t("等待连接检查")}</small>
        {needsModel ? <button type="button" className="text-button" disabled={healthStatus !== 'connected' || status === 'checking' || !!selecting} onClick={() => setRefresh((value) => value + 1)}>{t("重新检查")}</button> : null}
      </div>
    </section> : null}
  </div>;
}
