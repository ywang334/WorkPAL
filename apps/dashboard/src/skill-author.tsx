import {useEffect, useRef, useState} from "react";
import {ChatQuestion} from "./chat-question";
import {useExecutionFeed} from "./execution-feed";
import {ExecutionProgress} from "./execution-progress";
import {Icon} from "./workpal-chat";
import {
  terminal, workpalApi, type Conversation, type Execution, type Resource, type Skill, type WorkspaceFile,
} from "./workpal-api";
import "./skill-author.css";

export const isSkillFile = (file:WorkspaceFile) => /\.skill$/i.test(file.name);
const preview = (file:WorkspaceFile) => workpalApi<Skill>("/files/"+encodeURIComponent(file.id)+"/skill");
const paths = (skill:Skill) => Object.keys(skill.files).sort();

function mainDocument(s:Skill) {
  const body = [s.applicability && "## 适用条件\n\n"+s.applicability.trim(),
    s.inputs && "## 输入要求\n\n"+s.inputs.trim(),s.instructions.trim(),
    s.exceptions && "## 异常处理\n\n"+s.exceptions.trim(),
    s.output_format && "## 输出要求\n\n"+s.output_format.trim()].filter(Boolean);
  return ["---","name: "+s.name,"description: "+JSON.stringify(s.description.trim()),
    "---","","# "+s.title.trim(),"",body.join("\n\n")].join("\n");
}

export function SkillPreview({skill}:{skill:Skill}) {
  const [file,setFile] = useState("SKILL.md");
  const selected = paths(skill).includes(file) ? file : "SKILL.md";
  return <section className="sk-preview" aria-label="Skill 文件预览">
    <div className="sk-path"><Icon name="folder"/><strong>{skill.name}/</strong>
      <small>{paths(skill).length+1} 个文件</small></div>
    <div className="sk-tabs">{["SKILL.md",...paths(skill)].map(path=>
      <button type="button" key={path} aria-pressed={path===selected} onClick={()=>setFile(path)}>{path}</button>
    )}</div>
    <pre tabIndex={0} key={selected}>{selected==="SKILL.md"?mainDocument(skill):skill.files[selected]}</pre>
  </section>;
}

export function SkillFiles({skill,change}:{skill:Skill;change:(s:Skill)=>void}) {
  const [adding,setAdding]=useState(false),[path,setPath]=useState(""),[error,setError]=useState("");
  const [active,setActive]=useState("");
  const files=paths(skill);
  const selected=files.includes(active)?active:files[0];
  function add(){
    const name=path.trim();
    if(!name||name.split("/").some(p=>!p||p.startsWith(".")||p.trim()!==p)||
       /[\\:]/.test(name)||/(^|\/)skill\.md$/i.test(name)||files.some(f=>f.toLowerCase()===name.toLowerCase())){
      setError("请填写未使用的相对路径，例如 scripts/report.py。");return;
    }
    change({...skill,files:{...skill.files,[name]:""}});
    setAdding(false);setPath("");setActive(name);setError("");
  }
  return <div className="sk-files">
    <div className="sk-row"><strong>参考文件与脚本</strong>
      <button type="button" onClick={()=>{setAdding(!adding);setError("");}}>
        <Icon name={adding?"close":"plus"}/>{adding?"取消添加":"添加文件"}</button></div>
    {!files.length&&!adding&&<small>可选。使用 UTF-8 文本，在步骤中说明如何引用文件。</small>}
    {adding&&<div className="sk-row"><input aria-label="相对路径" value={path} placeholder="scripts/report.py 或 references/示例.md"
      onChange={e=>setPath(e.target.value)} onKeyDown={e=>{if(e.key==="Enter"){e.preventDefault();add();}}}/>
      <button type="button" onClick={add}>确认添加</button></div>}
    {error&&<p role="alert">{error}</p>}
    {selected&&<>
      <div className="sk-row"><select aria-label="选择附带文件" value={selected} onChange={e=>setActive(e.target.value)}>
        {files.map(f=><option key={f}>{f}</option>)}</select>
        <button type="button" onClick={()=>{
          const next={...skill.files};delete next[selected];change({...skill,files:next});
        }}>移除文件</button></div>
      <textarea key={selected} spellCheck={false} aria-label={"编辑 "+selected} rows={9} value={skill.files[selected]}
        onChange={e=>change({...skill,files:{...skill.files,[selected]:e.target.value}})}/>
    </>}
  </div>;
}

type Review = {review:(skill:Skill)=>void;revise:(file:WorkspaceFile)=>void};
export function DraftCard({file,review,revise}:Review & {file:WorkspaceFile}) {
  const [error,setError]=useState(""),[loading,setLoading]=useState(false);
  async function open() {
    setError("");setLoading(true);
    try {review(await preview(file));}catch(e){setError((e as Error).message);}
    finally {setLoading(false);}
  }
  return <div className="sk-draft">
    <div className="sk-row"><Icon name="skills"/><strong>Skill 草稿</strong><a download href={file.download_url}>
      <Icon name="download"/>{file.name}</a></div>
    <div className="sk-row"><button type="button" onClick={()=>revise(file)}>继续打磨</button>
      <button className="lib-primary" type="button" disabled={loading} onClick={()=>void open()}>
        {loading?"正在读取…":"审阅与发布"}<Icon name="arrow"/></button></div>
    {error&&<p role="alert">{error}</p>}
  </div>;
}

const modes = {
  draft: ["生成草稿","根据需求起草完整 Skill。"],
  refine: ["优化表述","优化触发描述和操作说明，保留原意、已有规则和文件。不要新增脚本。"],
  script: ["补充脚本","针对可重复的确定性步骤编写并试跑通用脚本，在说明中写明用法。"],
};
type Mode=keyof typeof modes;
type AssistProps={skill:Skill;creator:Resource;apply:(value:Skill)=>void;refresh:()=>void};
export function SkillAssist({skill,creator,apply,refresh}:AssistProps) {
  const [open,setOpen]=useState(false), [brief,setBrief]=useState(""), [mode,setMode]=useState<Mode>("draft");
  const [thread,setThread]=useState(""), [run,setRun]=useState<Execution|null>(null);
  const [pending,setPending]=useState(false), [error,setError]=useState(""), [note,setNote]=useState("");
  const [proposal,setProposal]=useState<Skill|null>(null), [ignored,setIgnored]=useState<string[]>([]);
  const [useText,setUseText]=useState(true);
  const [undo,setUndo]=useState<{before:Skill;after:Skill}|null>(null);
  const [base,setBase]=useState("");
  const busy=pending || !!run && !terminal.has(run.status);
  const hasText=!!(brief.trim()||skill.title.trim()||skill.description.trim()||skill.instructions.trim());
  const content=JSON.stringify(skill);
  const section=useRef<HTMLDivElement>(null);
  const alive=useRef(false);
  useEffect(()=>{alive.current=true;return ()=>{alive.current=false;};},[]);
  useExecutionFeed(run,next=>setRun(next),setError);
  useEffect(()=>{
    if(!run || !terminal.has(run.status))return;
    let current=true;
    refresh();
    setNote(String(run.result?.message??""));
    const file=run.files.find(isSkillFile);
    if(run.status!=="succeeded")setError(run.error||"已停止生成，原内容已保留。");
    else if(!file)setError("助手还没有交付 .skill 文件。请补充说明或在对话中继续。");
    else {
      setPending(true);
      preview(file).then(s=>{if(current){setProposal(s);setIgnored([]);setUseText(true);}})
        .catch(e=>{if(current)setError(e.message);})
        .finally(()=>{if(current)setPending(false);});
    }
    return ()=>{current=false;};
  },[run]);
  async function generate(){
    if(busy||!hasText)return;
    setError("");setPending(true);setNote("");setBase(content);setRun(null);
    try{
      const id=thread || (await workpalApi<Conversation>("/conversations",{agent_id:"builtin-agent-general-assistant"})).id;
      if(!alive.current)return;
      setThread(id);
      const message=[
        "使用 skill-creator 创建 Skill。"+modes[mode][1],
        brief.trim(), "保留必要的输入、边界和检查方法，交付一份完整的 .skill 草稿供我审阅。",
        (skill.title||skill.description||skill.instructions||paths(skill).length) ?
          "当前编辑内容（仅供改写，按此版本为准）\n"+content : "",
      ].filter(Boolean).join("\n");
      const result=await workpalApi<Execution>("/conversations/"+id+"/messages",{
        content:message,skill:{id:creator.id,version:creator.published_version},
      });
      setRun(result);refresh();
    }catch(e){setError((e as Error).message);}
    finally{setPending(false);}
  }
  async function stop(){
    try{if(run) setRun(await workpalApi<Execution>("/executions/"+run.id+"/cancel",undefined,"POST"));}
    catch(e){setError((e as Error).message);}
  }
  function accept(){
    if(!proposal)return;
    const files={...skill.files};
    for(const path of paths(proposal))if(!ignored.includes(path))files[path]=proposal.files[path];
    const after={...(useText||!canKeepText?proposal:skill),name:skill.name||proposal.name,files};
    setUndo({before:skill,after});
    apply(after);
    setProposal(null);setBrief("");setRun(null);setNote("");setOpen(false);
  }
  function dismiss(){
    setProposal(null);setNote("");setRun(null);setError("");
    section.current?.scrollIntoView({block:"nearest"});
  }
  const changed=base!==content;
  const canKeepText=!!(skill.title.trim()&&skill.description.trim()&&skill.instructions.trim());
  return <div ref={section} className="sk-assist">
    <button className="sk-toggle" type="button" aria-expanded={open} onClick={()=>setOpen(!open)}>
      <Icon name="pencil"/><strong>AI 辅助</strong><span>{busy?"正在准备建议":proposal?"有一份建议待审阅":"起草、润色或生成脚本"}</span>
      <Icon name={open?"down":"chevron"}/></button>
    {!open&&undo&&skill===undo.after&&<div className="sk-row sk-undo"><span>已填入建议，尚未保存</span>
      <button type="button" onClick={()=>{apply(undo.before);setUndo(null);}}>撤销采纳</button></div>}
    {open&&<div className="sk-body">
      {!proposal&&<>
        <div className="sk-tabs">{(Object.keys(modes) as Mode[]).map(k=>
          <button type="button" key={k} disabled={busy} aria-pressed={mode===k} onClick={()=>setMode(k)}>{modes[k][0]}</button>)}</div>
        <textarea aria-label="给创建助手的要求" value={brief} disabled={busy} rows={3} onChange={e=>setBrief(e.target.value)}
          placeholder={mode==="draft"?"例如，每周从各组进度表提取延期项，按负责人汇总，并注明来源。":"说明想改进的部分，或直接使用下方已填写的内容"}/>
        <small>使用当前模型和一条独立对话。只有采纳后才会填入编辑器。</small>
      </>}
      {busy&&run&&<>
        <ExecutionProgress run={run}/>
        {run.questions?.map(q=><ChatQuestion key={q.id} request={q} execution={run.id}/>)}
      </>}
      {note&&<p className="sk-note">{note}</p>}
      {error&&<p role="alert">{error}</p>}
      {proposal&&<>
        <strong>审阅建议</strong>
        <SkillPreview skill={skill.name?{...proposal,name:skill.name}:proposal}/>
        {(canKeepText||paths(proposal).length>0)&&<div className="sk-selection">
          <small>勾选要采纳的内容。未勾选的部分保持原样。</small>
          {canKeepText&&<label><input type="checkbox" checked={useText}
            onChange={e=>setUseText(e.target.checked)}/>名称、用途和操作说明</label>}
          {paths(proposal).map(p=><label key={p}><input type="checkbox" checked={!ignored.includes(p)}
            onChange={e=>setIgnored(e.target.checked?ignored.filter(n=>n!==p):[...ignored,p])}/>{p}</label>)}
          {(!!ignored.length||!useText)&&<small>请在下一步核对说明中引用的文件。</small>}
        </div>}
        {changed&&<p role="status">生成期间编辑内容有变化。采纳将替换当前说明。</p>}
      </>}
      <div className="sk-row">
        {thread&&<a href={"#work/"+thread} target="_blank" rel="noreferrer">查看辅助对话</a>}
        {proposal?<><button type="button" onClick={dismiss}>不采纳</button>
          <button className="lib-primary" type="button" disabled={canKeepText&&!useText&&ignored.length===paths(proposal).length}
            onClick={accept}>{changed&&useText?"替换当前说明":"采纳建议"}</button></>:
          busy?<button type="button" disabled={pending} onClick={()=>void stop()}>{pending?"正在准备…":"停止生成"}</button>:
          <button type="button" className="lib-primary" disabled={!hasText} onClick={()=>void generate()}>生成建议<Icon name="arrow"/></button>}
      </div>
    </div>}
  </div>;
}
