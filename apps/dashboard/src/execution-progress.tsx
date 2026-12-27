import {useEffect, useId, useState} from "react";
import {elapsedLabel, executionLabels, terminal, workpalApi, type Execution, type Schema} from "./workpal-api";
import {Icon} from "./workpal-chat";

function statusText(event: Execution["events"][number]) {
  const label = String(event.summary || event.label || "");
  if (label === "等待模型回应" || label === "等待模型回复") return "正在思考";
  if (label === "任务已排队") return "已收到请求，等待开始处理";
  return label;
}

function activeSummary(run: Execution) {
  if (run.status === "paused") return "管理员已暂停任务";
  if (run.questions?.length) return "等待你确认";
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

type Note = Schema["ExecutionNote"];
type Step = Execution["events"][number] & {note?: Note};

function timeline(events: Execution["events"], notes: Note[]) {
  const steps: Step[] = [];
  for (const event of events) {
    const previous = steps.at(-1);
    if (previous && !event.question_id && statusText(previous) === statusText(event)) continue;
    steps.push({...event});
  }
  // Keep each note beside the activity that produced it, even when several
  // assistant messages fall within the same second.
  let index = 0;
  for (const note of notes) {
    while (index < steps.length && String(steps[index].time) <= note.time) index++;
    const previous = steps[index-1];
    const label = note.kind === "reasoning" ? "正在思考" : "正在生成回答";
    if (previous && !previous.note && statusText(previous) === label) previous.note = note;
    else if (steps[index] && statusText(steps[index]) === label) steps[index++].note = note;
    else steps.splice(index++, 0, {time:note.time, label, note});
  }
  return steps;
}

function ExecutionSteps({run}: {run: Execution}) {
  const [notes, setNotes] = useState<Note[]>([]);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(()=>{
    let closed = false, timer = 0;
    async function load() {
      try {
        const value = await workpalApi<Note[]>("/executions/"+encodeURIComponent(run.id)+"/notes");
        if (!closed) { setNotes(value); setFailed(false); }
      } catch {
        if (!closed) setFailed(true);
      }
      if (!closed && run.status === "running") timer = window.setTimeout(load, 1500);
    }
    if (run.status !== "queued") void load();
    return ()=>{closed = true; window.clearTimeout(timer);};
  },[run.id,run.status,retry]);

  return <>
    <ol className="wp-steps" aria-label="执行步骤">
      {timeline(run.events, notes).map((event,i)=>{
        const {note} = event;
        const label = note ? (note.kind === "reasoning" ? "思考" : "阶段回复") : statusText(event);
        const confirmations = event.confirmation as {question:string; answers:string[]}[] | undefined;
        return <li key={i}>
          <time dateTime={String(event.time)}>{new Date(String(event.time)).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit",second:"2-digit"})}</time>{label}
          {note && <div className="wp-step-note">{note.text}</div>}
          {confirmations?.map((reply,index)=><div key={index} className="wp-confirmation">
            {reply.question} <strong>{reply.answers.join("、")}</strong>
          </div>)}
        </li>;
      })}
    </ol>
    {failed && <button className="wp-progress" onClick={()=>setRetry(v=>v+1)}>未能读取详细内容，点击重试</button>}
  </>;
}

export function ExecutionProgress({run,expanded:controlled,toggle}: {run: Execution; expanded?:boolean; toggle?:()=>void}) {
  const [open,setOpen] = useState(false);
  const expanded = controlled ?? open;
  const listId = useId();
  const active = !terminal.has(run.status);
  const elapsed = active ? "" : elapsedLabel(run);
  const summary = active
    ? activeSummary(run)
    : run.status === "succeeded" && elapsed ? elapsed : [executionLabels[run.status], elapsed].filter(Boolean).join(" · ");

  return <>
    <button type="button" className={active ? "wp-progress wp-turn-head" : "wp-progress"}
      aria-label={summary} aria-expanded={expanded} aria-controls={listId} onClick={toggle ?? (()=>setOpen(!open))}>
      {active && <span className="wp-pulse" aria-hidden="true"/>}
      <span role={active ? "status" : undefined}>{summary}</span>
      <Icon name={expanded ? "down" : "chevron"}/>
    </button>
    <div id={listId} hidden={!expanded}>
      {expanded && <ExecutionSteps key={run.id} run={run}/>}
    </div>
  </>;
}
