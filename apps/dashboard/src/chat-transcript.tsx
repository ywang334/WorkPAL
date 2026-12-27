import {Children, Fragment, isValidElement, useEffect, useRef, useState} from "react";
import Markdown, {type Components} from "react-markdown";
import remarkGfm from "remark-gfm";
import {FileCards, terminal, type Execution, type ConversationMessage} from "./workpal-api";
import {Icon} from "./workpal-chat";
import {ChatQuestion} from "./chat-question";
import {ExecutionProgress} from "./execution-progress";
import {DraftCard, isSkillFile} from "./skill-author";
import type {Skill,WorkspaceFile} from "./workpal-api";

function Copy({value,label}:{value:string;label:string}) {
  const [status,setStatus]=useState(""),timer=useRef(0);
  useEffect(()=>()=>clearTimeout(timer.current),[]);
  async function copy() {
    try {
      if(navigator.clipboard?.writeText) await navigator.clipboard.writeText(value);
      else {
        const input=document.createElement("textarea"), previous=document.activeElement;
        input.value=value; input.style.position="fixed"; input.style.opacity="0"; document.body.append(input);
        try {input.select(); if(!document.execCommand("copy")) throw Error();}
        finally {input.remove(); if(previous instanceof HTMLElement) previous.focus();}
      }
      setStatus("已复制");
    } catch {setStatus("请选中文字复制");}
    clearTimeout(timer.current); timer.current=window.setTimeout(()=>setStatus(""),2000);
  }
  return <button type="button" className="wp-copy" onClick={copy} aria-label={status||label} title={status||label}><Icon name={status==="已复制"?"check":"copy"}/>{status&&<span role="status">{status}</span>}</button>;
}
const markdown:Components={
  img:()=>null,
  pre:({children})=>{
    const child=Children.toArray(children)[0];
    if(!isValidElement<{className?:string;children?:string}>(child)) return <pre>{children}</pre>;
    const language=child.props.className?.replace(/^language-/,"")||"代码";
    return <div className="wp-code"><header><span>{language}</span><Copy label="复制代码" value={String(child.props.children??"").replace(/\n$/,"")}/></header><pre>{children}</pre></div>;
  },
  table:({children})=><div className="wp-answer-table"><table>{children}</table></div>,
};
export function Answer({value}:{value:string}) {
  return <div className="of-message-body wp-prose"><Markdown remarkPlugins={[remarkGfm]} components={markdown}>{value}</Markdown></div>;
}

type ActivityProps = {run:Execution; expanded:boolean; toggle:()=>void};

function LiveActivity({run,...state}:ActivityProps) {
  const {liveText:live} = run;
  return <div className="wp-turn-activity wp-turn-active">
    <ExecutionProgress run={run} {...state}/>
    {live&&<div className="wp-live"><Answer value={live}/></div>}
    {run.questions?.map(request=>
      <ChatQuestion key={request.id} execution={run.id} request={request}/>)}
  </div>;
}

function FinishedActivity({run,...state}:ActivityProps) {
  return <div className="wp-turn-activity wp-turn-finished">
    {run.error&&run.error!==run.storage_warning&&<p className="wp-interruption" role="status">{run.error} 可调整输入后重新发送。</p>}
    {run.status==="cancelled"&&!run.error&&<p className="wp-interruption">已停止生成，可以继续提问。</p>}
    {run.status!=="succeeded"&&<FileCards files={run.files}/>}
    <ExecutionProgress run={run} {...state}/>
  </div>;
}

export function Transcript({messages,runs,review,revise}:{messages:ConversationMessage[];runs:Execution[];
  review:(skill:Skill)=>void;revise:(file:WorkspaceFile)=>void}) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  function activity(run:Execution) {
    return {run, expanded:!!expanded[run.id], toggle:()=>setExpanded(s=>({...s,[run.id]:!s[run.id]}))};
  }
  const byId=new Map(runs.map(run=>[run.id,run]));
  const active=runs.find(run=>!terminal.has(run.status));
  // An execution can include several user instructions, but only one activity.
  const last=new Map(messages.map(m=>[m.execution_id,m.id]));
  return <>{messages.map(message=>{
    const run=message.execution_id&&last.get(message.execution_id)===message.id?byId.get(message.execution_id):undefined;
    return <Fragment key={message.id}><article className={"of-message "+message.role} aria-label={message.role==="user"?"你的提问":"助手回答"}>
      {message.role==="user"?<div className="wp-user-bubble">{message.content}</div>:<Answer value={message.content}/>}
      {message.skill&&<small className="wp-used-skill"><Icon name="skills"/>{message.skill.title}</small>}
      {!!message.files.length&&<FileCards files={message.files.filter(file=>!isSkillFile(file))}/>}
      {message.files.filter(isSkillFile).map(file=><DraftCard key={file.id} file={file} review={review} revise={revise}/>)}
      {message.role==="assistant"&&<Copy value={message.content} label="复制回答"/>}
    </article>
      {run?.storage_warning&&
        <p className="wp-interruption" role="status">{run.storage_warning} <a href="#storage">去清理</a></p>}
      {run && terminal.has(run.status) && <FinishedActivity {...activity(run)}/>}
    </Fragment>;
  })}
    {/* Retain partially filled answers when a supplemental message arrives. */}
    {active && <LiveActivity key={active.id} {...activity(active)}/>}
  </>;
}
