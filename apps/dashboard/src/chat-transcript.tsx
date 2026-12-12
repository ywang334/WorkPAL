import {Children, Fragment, isValidElement, useEffect, useRef, useState} from "react";
import Markdown, {type Components} from "react-markdown";
import remarkGfm from "remark-gfm";
import {FileCards, ReviewNote, terminal, type Execution, type OfficeMessage} from "./office-api";
import {Icon} from "./workpal-chat";
import {ExecutionProgress} from "./execution-progress";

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

function LiveActivity({run,showText}:{run:Execution;showText:boolean}) {
  const [live,setLive]=useState(""),[lost,setLost]=useState(false);
  useEffect(()=>{
    const source=new EventSource("/api/v1/executions/"+encodeURIComponent(run.id)+"/output");
    source.onmessage=e=>{try {
      const update=JSON.parse(e.data);
      if(typeof update.text==="string" && update.text.trim())setLive(update.text);
      setLost(false);
    } catch {setLost(true);}};
    source.onopen=()=>setLost(false);
    source.onerror=()=>setLost(true);
    return ()=>source.close();
  },[run.id]);
  return <div className="wp-turn-activity wp-turn-active">
    <ExecutionProgress run={run}/>
    {lost&&<small role="status">正在重新连接</small>}
    {showText&&live&&<div className="wp-live"><Answer value={live}/></div>}
  </div>;
}

function FinishedActivity({run}:{run:Execution}) {
  return <div className="wp-turn-activity wp-turn-finished">
    {run.error&&<p className="wp-interruption" role="status">{run.error} 可调整输入后重新发送。</p>}
    {run.status==="cancelled"&&!run.error&&<p className="wp-interruption">已停止生成，可以继续提问。</p>}
    {run.status!=="succeeded"&&<FileCards files={run.files}/>}
    <ReviewNote review={run.result?.review}/>
    <ExecutionProgress run={run}/>
  </div>;
}

export function Transcript({messages,runs}:{messages:OfficeMessage[];runs:Execution[]}) {
  const byId=new Map(runs.map(run=>[run.id,run]));
  const answered=new Set(messages.filter(m=>m.role==="assistant").map(m=>m.execution_id));
  return <>{messages.map(message=>{
    const run=message.execution_id?byId.get(message.execution_id):undefined;
    const hasAnswer=answered.has(message.execution_id);
    return <Fragment key={message.id}><article className={"of-message "+message.role} aria-label={message.role==="user"?"你的提问":"助手回答"}>
      {message.role==="user"?<div className="wp-user-bubble">{message.content}</div>:<Answer value={message.content}/>}
      {message.skill&&<small className="wp-used-skill"><Icon name="skills"/>{message.skill.title}</small>}
      {message.tools?.map(t=><small className="wp-used-skill" key={t.id}><Icon name="tools"/>{t.title}</small>)}
      {!!message.files.length&&<FileCards files={message.files}/>}
      {message.role==="assistant"&&<Copy value={message.content} label="复制回答"/>}
    </article>
      {run && !terminal.has(run.status) && message.role==="user" && <LiveActivity run={run} showText={!hasAnswer}/>}
      {run && terminal.has(run.status) && (message.role==="assistant" || !hasAnswer) && <FinishedActivity run={run}/>}
    </Fragment>;
  })}</>;
}
