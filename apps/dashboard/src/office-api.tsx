import type { components } from "./api.generated";
import {FileGroup,Icon} from "./workpal-chat";

export type Schema = components["schemas"];
export type Resource = Schema["ResourceInfo"];
export type Skill = Schema["SkillContent"];
export type Agent = Schema["AgentContent"];
export type OfficeFile = Schema["FileInfo"];
export type Execution = Schema["ExecutionInfo"];
export type User = Schema["UserInfo"];
export type Conversation = Schema["ConversationInfo"];
export type OfficeMessage = Schema["OfficeMessage"];
export type Tool = Schema["ToolInfo"];

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
  ) {
    super(message);
  }
}

export function isTransientReadError(error: unknown): boolean {
  return error instanceof ApiError && [502, 503, 504].includes(error.status);
}

export async function officeApi<T>(
  path: string,
  body?: unknown,
  method?: string,
  key?: string,
): Promise<T> {
  const headers: Record<string, string> = {};
  const write = method ? method !== "GET" : body !== undefined;
  if (write) {
    const auth = await officeApi<Schema["AuthInfo"]>("/auth/me");
    headers["X-CSRF-Token"] = auth.csrf_token;
    headers["Idempotency-Key"] =
      key ??
      crypto.randomUUID?.() ??
      Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
        b.toString(16).padStart(2, "0"),
      ).join("");
    if (!(body instanceof FormData))
      headers["Content-Type"] = "application/json";
  }
  const response = await fetch("/api/v1" + path, {
    method: method ?? (write ? "POST" : "GET"),
    headers,
    body:
      body === undefined
        ? undefined
        : body instanceof FormData
          ? body
          : JSON.stringify(body),
  });
  // Gateways answer timeouts with an empty 502/504; never surface a raw JSON parse error.
  const text = await response.text();
  let data: any = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null;
  }
  if (data === null) {
    if (response.ok && !text) return undefined as T;
    throw new ApiError(
      response.status === 502 || response.status === 504
        ? "服务暂时没有响应，请稍后重试。"
        : response.ok
          ? "服务返回了无法识别的内容，请稍后重试。"
          : `服务暂时不可用（${response.status}），请稍后重试。`,
      response.status,
    );
  }
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith("/auth/"))
      window.dispatchEvent(new Event("office-auth-expired"));
    throw new ApiError(data.error?.message ?? "请求失败", response.status);
  }
  return data;
}

function fileSize(bytes:number) {
  if(bytes<1024)return bytes+" B";
  if(bytes<1024*1024)return (bytes/1024).toFixed(1)+" KB";
  return (bytes/1024/1024).toFixed(1)+" MB";
}

export function FileCards({ files }: { files: OfficeFile[] }) {
  if(!files.length)return null;
  return (
    <FileGroup files={files} render={()=><div className="of-files">
      {files.map((file) => {
        const extension=file.name.match(/\.([a-zA-Z0-9]{1,5})$/)?.[1].toUpperCase();
        return (
        <a className="of-file" href={file.download_url} key={file.id} download>
          <span className="of-file-icon" data-ext={extension} aria-hidden="true">{extension||<Icon name="file"/>}</span>
          <span>
            <strong>{file.name}</strong>
            <small>{fileSize(file.size)} · 下载文件</small>
          </span>
          <Icon name="download"/>
        </a>
        );
      })}
    </div>}/>
  );
}

export const terminal = new Set([
  "succeeded",
  "failed",
  "cancelled",
  "interrupted",
]);
export function elapsedLabel(run: Execution) {
  const end = run.finished_at || run.events.at(-1)?.time;
  const milliseconds = Date.parse(String(end)) - Date.parse(run.created_at);
  if (!Number.isFinite(milliseconds) || milliseconds < 0) return "";
  const seconds = Math.floor(milliseconds / 1000);
  if (!seconds) return "已用时不足 1 秒";
  const duration = seconds >= 60 ? Math.floor(seconds / 60) + " 分 " + seconds % 60 + " 秒" : seconds + " 秒";
  return "已用时 " + duration;
}

export const executionLabels: Record<string, string> = {
  queued: "排队中",
  running: "处理中",
  succeeded: "已完成",
  failed: "处理失败",
  cancelled: "已取消",
  interrupted: "已中断",
};

export function ReviewNote({review}:{review:unknown}) {
  if (!review || typeof review !== "object" || !("summary" in review) || typeof review.summary !== "string") return null;
  const flagged = "concern" in review && review.concern === true;
  const unavailable = "status" in review && review.status === "unavailable";
  const label = flagged ? "抽样核验发现疑点" : unavailable ? "模型核验未完成" :
    "method" in review && review.method === "visual" ? "图文抽样核验" : "文本抽样核验";
  return <details className="wp-review" open={flagged || unavailable || undefined}><summary>{label}</summary><p>{review.summary}</p></details>;
}
