import {useId, useState} from "react";
import {elapsedLabel, executionLabels, terminal, type Execution} from "./workpal-api";
import {Icon} from "./workpal-chat";

function statusText(event: Execution["events"][number]) {
  const label = String(event.summary || event.label || "");
  if (label === "等待模型回应" || label === "等待模型回复") return "正在思考";
  if (label === "任务已排队") return "已收到请求，等待开始处理";
  return label;
}

function activeSummary(run: Execution) {
  if (run.disconnected) return "正在重新连接";
  const latest = run.events.at(-1);
  const label = latest && statusText(latest);
  if (run.status === "queued") {
    const receipt = label?.startsWith("已收到文件") ? label : "已收到请求";
    return receipt + "，正在排队";
  }
  if (run.activity === "tool" && (!label || label === "正在思考")) return "正在执行工具";
  return label || executionLabels[run.status];
}

export function ExecutionProgress({run}: {run: Execution}) {
  const [expanded, setExpanded] = useState(false);
  const listId = useId();
  const active = !terminal.has(run.status);
  const elapsed = active ? "" : elapsedLabel(run);
  const summary = active
    ? activeSummary(run)
    : run.status === "succeeded" && elapsed ? elapsed : [executionLabels[run.status], elapsed].filter(Boolean).join(" · ");

  return <>
    <button type="button" className={active ? "wp-progress wp-turn-head" : "wp-progress"}
      aria-label={summary} aria-expanded={expanded} aria-controls={listId} onClick={()=>setExpanded(!expanded)}>
      {active && <span className="wp-pulse" aria-hidden="true"/>}
      <span role={active ? "status" : undefined}>{summary}</span>
      <Icon name={expanded ? "down" : "chevron"}/>
    </button>
    <div id={listId} hidden={!expanded}>
      {expanded && <ol className="wp-steps" aria-label="执行步骤">
        {run.events.map((event, i)=>{
          const text = statusText(event);
          if (i && text === statusText(run.events[i-1])) return null;
          return <li key={i}><time dateTime={String(event.time)}>{new Date(String(event.time)).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit",second:"2-digit"})}</time>{text}</li>;
        })}
      </ol>}
    </div>
  </>;
}
