import {useEffect,useRef,useState} from 'react';
import {workpalApi,type Schema} from './workpal-api';

type Version=Schema['CardVersion'];
type Advice=Schema['CardAdvice'];
type Entry=Schema['CardFeedbackEntry'];
type Source=Schema['CardSourceInfo'];
export function RequirementsFeedback({version,sources,blocked,focus,onRun}:{version:Version;sources:Source[];blocked:boolean;focus?:string|null;onRun:(run:Schema['CardRun'])=>void}){
  const [advice,setAdvice]=useState<Advice|null>(null),[entries,setEntries]=useState<Record<string,Entry>>({});
  const [sourceIds,setSourceIds]=useState<string[]>([]),[confirmed,setConfirmed]=useState(false);
  const [error,setError]=useState(''),[notice,setNotice]=useState(''),[busy,setBusy]=useState(false);
  const [query,setQuery]=useState('');
  const pending=useRef<{body:string;key:string}|null>(null);
  const path=`/requirements/tasks/${version.task_id}/versions/${version.version_id}`;
  useEffect(()=>{
    let alive=true;setAdvice(null);setError('');setNotice('');setEntries({});setConfirmed(false);setSourceIds([]);pending.current=null;
    void workpalApi<Advice>(path+'/advice').then(value=>{if(alive){setAdvice(value);setEntries(Object.fromEntries(value.draft.entries.map(entry=>[entry.issue_id,entry])));setSourceIds(value.draft.approved_source_ids);setConfirmed(value.draft.confirm_design_inputs)}}).catch(e=>{if(alive)setError(e.message)});
    return()=>{alive=false};
  },[path]);
  function edit(issueId:string,text:string,evidenceIds?:string[]){setEntries(previous=>({...previous,[issueId]:{issue_id:issueId,text,evidence_ids:evidenceIds??previous[issueId]?.evidence_ids??[]}}));setNotice('')}
  function adoptAll(){if(!advice)return;setEntries(Object.fromEntries(advice.items.map(item=>[item.issue_id,{issue_id:item.issue_id,text:item.options[0].content,evidence_ids:item.options[0].evidence_ids}])));setNotice('建议已填入，可逐项修改。')}
  const body:Schema['CardFeedback']={schema_version:'1.0',review_mode:'basic',version_id:version.version_id,entries:Object.values(entries).filter(entry=>entry.text.trim()),approved_source_ids:sourceIds,confirm_design_inputs:confirmed};
  async function submit(refine:boolean){
    setBusy(true);setError('');setNotice('');
    try{
      if(refine){
        const serialized=JSON.stringify(body);
        if(pending.current?.body!==serialized)pending.current={body:serialized,key:crypto.randomUUID?.()||String(Date.now())};
        const value=await workpalApi<Schema['CardRun']>(path+'/refine',body,'POST',pending.current.key);
        pending.current=null;onRun(value);
      }else{await workpalApi<Schema['CardFeedback']>(path+'/feedback',body,'PUT');setNotice('补充内容已保存。')}
    }catch(e){setError((e as Error).message)}finally{setBusy(false)}
  }
  const eligible=sources.filter(source=>source.role==='design_source'&&!source.detached&&['readable','partial'].includes(source.status));
  const items=advice?.items.filter(item=>!query||(item.title+item.issue_id).includes(query))||[];
  return <section className="rq-feedback" aria-label="审核问题补充">
    <div className="rq-feedback-heading"><div><h3>处理审核问题</h3><p>选择建议或填写项目内容，确认后重新生成需求。</p></div><button type="button" disabled={busy||!advice} onClick={adoptAll}>采纳全部建议</button></div>
    {error&&<p className="error" role="alert">{error}</p>}{notice&&<p className="rq-notice" role="status">{notice}</p>}
    {!advice?<p>正在读取问题与资料依据…</p>:<fieldset disabled={busy}>
      <div className="rq-feedback-search"><input type="search" aria-label="搜索待补充问题" placeholder="搜索问题" value={query} onChange={event=>setQuery(event.target.value)}/><span>已填写 {body.entries.length} / {advice.items.length}</span></div>
      <div className="rq-feedback-items">{items.map((item,index)=>{
        const entry=entries[item.issue_id];
        return <details className={'rq-feedback-item '+(entry?.text.trim()?'filled':'')} key={item.issue_id} open={focus===item.issue_id||!focus&&index===0} data-issue-id={item.issue_id}>
          <summary><span>{item.title}</span><b>{entry?.text.trim()?'已填写':item.kind==='system'?'系统重新整理':'待补充'}</b></summary>
          <div className="rq-feedback-editor"><div className="rq-advice-options" role="group" aria-label={'建议 '+item.issue_id}>{item.options.map(option=><div className="rq-advice-option" key={option.id}>
            <button type="button" aria-label={'采纳 '+item.issue_id+' '+option.id} onClick={()=>edit(item.issue_id,option.content,option.evidence_ids)}>{option.label}</button>
            <p>{option.content}</p>
            {option.source_file&&<details className="rq-advice-evidence"><summary>{option.source_file} · {option.locator}</summary><blockquote>{option.excerpt||option.content}</blockquote></details>}
          </div>)}</div>
          <label>补充内容<textarea aria-label={'补充内容 '+item.issue_id} maxLength={2000} rows={5} value={entry?.text||''} placeholder="采纳上方建议，也可以直接填写或修改。" onChange={event=>edit(item.issue_id,event.target.value)}/></label>
          {entry&&<button className="rq-feedback-clear" type="button" onClick={()=>setEntries(previous=>Object.fromEntries(Object.entries(previous).filter(([id])=>id!==item.issue_id)))}>清除此项</button>}
          </div></details>})}</div>
      {eligible.length>0&&<div className="rq-feedback-sources"><h4>项目设计依据</h4>{eligible.map(source=><label key={source.source_id}><input type="checkbox" checked={sourceIds.includes(source.source_id)} onChange={event=>setSourceIds(old=>event.target.checked?[...old,source.source_id]:old.filter(id=>id!==source.source_id))}/><span>{source.name}</span></label>)}</div>}
      <label className="rq-feedback-confirm"><input type="checkbox" checked={confirmed} onChange={event=>setConfirmed(event.target.checked)}/><span>我确认所选资料和填写内容可作为本项目的设计输入</span></label>
      <div className="rq-feedback-actions"><button type="button" onClick={()=>void submit(false)}>保存补充内容</button><button className="of-primary" type="button" disabled={blocked||(!body.entries.length&&!sourceIds.length)||sourceIds.length>0&&!confirmed} onClick={()=>void submit(true)}>{busy?'正在提交…':'提交补充并审核'}</button></div>
    </fieldset>}
  </section>;
}
