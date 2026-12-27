import { t } from './uiLocale';
const STATUS_LABELS: Record<string, string> = {
  idle: '空闲', running: '进行中', activated: '已启动', preparing: '准备中', generating: '正在生成',
  paused: '已暂停', stopping: '正在暂停', stopped: '已停止', cancelled: '已取消', interrupted: '已中断',
  completed: '已完成', succeeded: '已完成', failed: '失败', error: '错误', queued: '排队中',
  ready: '已就绪', not_ready: '未建立', not_configured: '未配置', building: '构建中', partial: '覆盖不完整',
  stale: '版本已变化', changed: '版本已变化', valid: '有效', missing: '文件不存在', forbidden: '无权访问',
  unsupported: '不支持此格式', unknown: '未知', pending: '待处理', needs_revalidation: '待校验',
};

const ERROR_LABELS: Record<string, string> = {
  INDEX_NOT_READY: '检索索引尚未就绪。请先构建所选方式的索引；目录统计不需要正文检索索引。',
  CAPACITY_EXCEEDED: '工作区容量不足。请明确移出不需要的文件，或增加容量；目录统计不会占用文件容量。',
  PERMISSION_DENIED: '当前没有执行此操作的权限。',
  RESOURCE_NOT_FOUND: '所需资料或会话不存在，请刷新并确认当前资料源。',
  REVISION_CONFLICT: '资料状态已变化，请刷新后重试。',
  UNAUTHENTICATED: '本地会话认证已失效，请刷新页面重新连接。',
  BACKEND_UNAVAILABLE: '模型后端不可用。请检查模型接口与连接配置。',
  BUDGET_EXCEEDED: '本次研究的调用或读取预算已用完。',
  DEADLINE_EXCEEDED: '请求超时，请稍后重试。',
  REQUEST_IN_PROGRESS: '此请求仍在处理中，请勿重复提交。',
};

const PERMISSION_ERROR_LABELS: Record<string, string> = {
  'Cross-origin request rejected.': '请求来源校验失败。请检查反向代理是否保留原始 Host（包括端口）。',
  'Cross-site request rejected.': '请求被跨站安全校验拒绝。请从本站页面重新发起操作。',
  'Agent credentials cannot access Human REST endpoints.': '认证类型不匹配。请检查反向代理是否向用户接口转发了 Authorization 请求头。',
  'CSRF token is missing or invalid.': '页面安全令牌已失效。请刷新页面后重试。',
};

export function statusLabel(value: string | null | undefined): string {
  return value ? t(STATUS_LABELS[value] ?? value) : t("未知");
}

export function errorLabel(message: string, code?: string | null): string {
  if (/[\u4e00-\u9fff]/u.test(message)) return t(message);
  if (code === 'PERMISSION_DENIED') {
    // Permission errors also cover proxy/session checks, not just Source access.
    const label = PERMISSION_ERROR_LABELS[message];
    return label ? t(label) : message || t(ERROR_LABELS.PERMISSION_DENIED);
  }
  if (code && ERROR_LABELS[code]) return t(ERROR_LABELS[code]);
  if (message === 'Failed to fetch' || message === 'fetch failed') return t("无法连接后端，请检查服务和网络连接。");
  const http = message.match(/^Request failed with HTTP (\d+)$/u);
  return http ? t("请求失败（HTTP {0}）", [http[1]]) : message;
}
