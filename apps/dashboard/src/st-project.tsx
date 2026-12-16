import React, {useState} from 'react';
import type {Schema} from './workpal-api';

type Run=Schema['STRun'];
export function STProjectView({run}:{run:Run}){
  const project=run.project!;
  const [selected,setSelected]=useState(''),[tab,setTab]=useState('overview');
  const file=project.files.find(f=>f.path===selected)??project.files[0];
  const original=run.request.files?.find(f=>f.path===file?.path)?.code??run.request.code;
  const bugs=[...project.files.flatMap(f=>f.bugs),...project.integration_findings];
  return <div className="st-result">
    <h3>{run.request.title}</h3><p>{project.summary}</p>
    <p role="status">已审阅 {project.completed_units} / {project.total_units} 个源码单元{project.current_path&&` · ${project.current_path}`}</p>
    <progress aria-label="项目处理进度" value={project.completed_units} max={project.total_units||1}/>
    <p className="of-callout">源码按文件分块审查；补丁保留原始目录。独立扫描检查只覆盖受支持的语法，未调用厂商编译器，未在目标 PLC 执行。部分完成的结果请结合未完成清单使用。</p>
    <div className="st-tabs" role="tablist" aria-label="项目结果视图">{[['overview','项目概览'],['source','项目源码'],['bugs',`项目问题 (${bugs.length})`],['tests','项目测试']].map(([id,label])=><button key={id} role="tab" aria-selected={tab===id} onClick={()=>setTab(id)}>{label}</button>)}</div>
    {tab==='overview'&&<>
      <p>共 {project.files.length} 个文件、{project.symbols.length} 个 POU/类型声明、{project.dependencies.length} 条候选依赖；跨文件复核：{{pending:'待处理',completed:'已完成',failed:'部分失败',not_requested:'未选择'}[project.integration_status]}。</p>
      <details open={run.status==='partial'}><summary>源码覆盖与未完成清单</summary><ul>{project.units.map(unit=><li key={unit.id}>{unit.path}:{unit.line_start}–{unit.line_end} · 审阅：{{pending:'待处理',running:'处理中',completed:'已完成',failed:'未完成'}[unit.status]}{unit.repair_status&&unit.repair_status!=='not_requested'&&` · 补丁：${{pending:'生成中',completed:'已生成',manual:'需人工复核',withheld:'未通过校验，保留原文',failed:'生成失败'}[unit.repair_status]}`}{unit.repair_note&&<p>{unit.repair_note}</p>}{unit.error&&<p className="of-callout">{unit.error}</p>}</li>)}</ul></details>
      {project.warnings.length>0&&<details><summary>工程假设与范围说明（{project.warnings.length}）</summary><ul>{project.warnings.map((text,i)=><li key={i}>{text}</li>)}</ul></details>}
      {project.dependencies.length>0&&<details><summary>跨文件依赖索引</summary><ul>{project.dependencies.map((d,i)=><li key={i}>{String(d.source)} → {String(d.target)} / {String(d.symbol)}</li>)}</ul></details>}
    </>}
    {tab==='source'&&file&&<>
      <label>项目文件<select aria-label="项目文件" value={file.path} onChange={e=>setSelected(e.target.value)}>{project.files.map(f=><option key={f.path}>{f.path}</option>)}</select></label>
      <p>已分析 {file.reviewed_lines} / {file.total_lines} 行 · SHA-256：<span className="st-hash">{file.source_sha256}</span></p>
      {file.errors.map((error,i)=><p key={i} className="of-callout">{error}</p>)}
      <details open><summary>原始代码</summary><pre className="st-code">{original}</pre></details>
      {file.annotated_code!==null&&<details><summary>注释代码</summary><pre className="st-code">{file.annotated_code}</pre></details>}
      {file.fixed_code!==null&&<details><summary>修复建议（待工程验证）</summary><pre className="st-code">{file.fixed_code}</pre></details>}
      {file.changes&&<details open><summary>文件差异</summary><pre className="st-code">{file.changes}</pre></details>}
    </>}
    {tab==='bugs'&&<>{!bugs.length&&<p>当前没有报告问题；请结合覆盖清单判断完成范围。</p>}{bugs.map((bug,i)=><article className="st-case" key={bug.id+'-'+i}><h3>{bug.id} · {bug.title}</h3><p>{bug.path}:{bug.line_start}–{bug.line_end} · {bug.confidence==='confirmed'?'已确认':'待确认'} · {{fixed:'已给出补丁',not_fixed:'未修复',needs_context:'需要上下文'}[bug.disposition]}</p><pre className="st-code">{bug.evidence}</pre><p>{bug.explanation}</p><p>建议：{bug.suggestion}</p><p>{bug.fix_explanation}</p></article>)}</>}
    {tab==='tests'&&<>
      <p>项目测试计划需要导入目标 IDE 执行。独立单元测试优先针对已通过校验的建议版 POU；每份草稿标明被测版本，跨文件和硬件相关回归需在目标工程验证。</p>
      {project.tests.map((test,i)=><article className="st-case" key={i}><h3>{i+1}. {test.title}</h3><p>{test.paths.join('、')}</p><p>前提：{test.preconditions}</p><ol>{test.steps.map((step,j)=><li key={j}>{step}</li>)}</ol><p>预期：{test.expected}</p><small>关联问题：{test.related_bug_ids.join('、')||'无'}</small></article>)}
      {project.unit_tests.map((test,i)=><details key={i}><summary>{String(test.path)} / {String(test.name)}：{test.status==='draft'?'ST 测试草稿':test.status==='failed'?'生成未完成':'目标工程验证'}</summary><p>{String(test.note)}</p>{typeof test.test_code==='string'&&<pre className="st-code">{test.test_code}</pre>}</details>)}
    </>}
  </div>;
}
