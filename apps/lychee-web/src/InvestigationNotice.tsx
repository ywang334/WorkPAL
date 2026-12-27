import { t } from './uiLocale';
import { errorLabel } from './zh';

export function InvestigationNotice({ message, code, paused, onResume, pending = false }: {
  message: string; code?: string | null; paused: boolean;
  onResume?: () => void; pending?: boolean;
}) {
  const http = message.match(/HTTP\s+(\d{3})/iu)?.[1];
  const description = paused
    ? http === '400' ? t("模型接口未接受这次请求。材料、证据和执行记录已保留。")
      : http === '401' || http === '403' ? t("模型认证未通过。检查模型配置后可继续，已有材料和记录已保留。")
      : http === '429' ? t("模型请求暂时过于频繁。稍后可继续，已有材料和记录已保留。")
      : t("这次调查暂未完成。已有材料、证据和执行记录已保留。")
    : t("暂时无法完成同步，请检查连接后重试。");
  return <aside className="investigation-notice" role="alert" aria-label={paused ? t("调查暂时中断") : t("连接提示")}>
    <span className="investigation-notice-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8.5" /><path d="M12 7.5v5M12 16h.01" /></svg></span>
    <div className="investigation-notice-body">
      <strong>{paused ? t("调查暂时中断") : t("连接暂时不稳定")}</strong>
      <p>{description}</p>
      <details className="investigation-notice-details"><summary>{t("错误详情")}</summary><p>{errorLabel(message, code)}</p>{code ? <code>{code}</code> : null}</details>
    </div>
    {onResume ? <button type="button" className="investigation-resume" disabled={pending} onClick={onResume}>{pending ? t("正在继续…") : t("继续调查")}<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M4 10h12M11 5l5 5-5 5" /></svg></button> : null}
  </aside>;
}
