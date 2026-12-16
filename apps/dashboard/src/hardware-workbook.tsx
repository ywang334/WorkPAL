import React, {useState} from 'react';
import type {Schema} from './workpal-api';

type Workbook=Schema['HardwareWorkbook'];
type Row=Record<string,unknown>;
export function cell(value:unknown):string {
  if(Array.isArray(value))return value.map(cell).join('、');
  if(typeof value==='boolean')return value?'是':'否';
  return typeof value==='string'||typeof value==='number'?String(value):'—';
}
const kindNames:Record<string,string>={communication:'通信',software:'内部变量',protection:'独立保护',input:'输入',output:'输出',internal:'内部'};
const kindName=(value:unknown)=>kindNames[cell(value)]||cell(value);
const columns:{[key:string]:[string,string][]}={
  modules:[['模块号','id'],['柜号','cabinet'],['分支 / 槽位','position'],['规格','model'],['基础 / 全选占用','usage'],['容量 / 全选备用','capacitySpare']],
};
function Table({headers,children}:{headers:string[];children:React.ReactNode}){
  return <div className="cs-table hw-ledger-table"><table><thead><tr>{headers.map(h=><th key={h} scope="col">{h}</th>)}</tr></thead><tbody>{children}</tbody></table></div>;
}
export function HardwareWorkbookView({workbook:w,input}:{workbook:Workbook;input:Schema['HardwareInput']}){
  const [tab,setTab]=useState('io'),[query,setQuery]=useState(''),[scenario,setScenario]=useState('all'),[kind,setKind]=useState('all'),[page,setPage]=useState(1);
  const rows=w.rows;
  const facts=new Map(input.facts.map(f=>[f.id,f]));
  const base=rows.filter(r=>r.base===true).length,all=rows.filter(r=>r.upper===true).length;
  const tabs=[['io','物理I/O'],['logical','通信与内部变量'],['protection','独立保护接口'],['hardware','硬件配置'],['review','审查与待确认'],['source','输入追溯']];
  function changeTab(value:string){setTab(value);setQuery('');setKind('all');setScenario('all');setPage(1)}
  const candidates=rows.filter(r=>tab==='io'?r.upper===true:tab==='logical'?['communication','software'].includes(cell(r.kind)):tab==='protection'?r.kind==='protection':false);
  const filtered=candidates.filter(r=>
    (kind==='all'||(tab==='io'?r.io_type:r.kind)===kind)&&
    (scenario==='all'||scenario==='base'&&r.base===true||scenario==='alternative'&&r.kind==='communication'&&r.upper===true||scenario==='conditional'&&r.kind!=='communication'&&r.base!==true)&&
    (!query||[r.tag,r.device,r.name,r.system,r.address,r.station].map(cell).join(' ').toLowerCase().includes(query.toLowerCase())));
  const pages=Math.max(1,Math.ceil(filtered.length/25)),current=Math.min(page,pages),shown=filtered.slice((current-1)*25,current*25);
  function details(r:Row){
    const fields:[string,unknown][]=[['系统 / 功能域',`${cell(r.system)} / ${cell(r.domain)}`],['量程 / 状态',r.range],['精度 / 分辨率',r.accuracy],['更新要求',r.timing],['故障处理',r.failure],['用途',r.purpose],['独立性',r.independence],['工程说明',r.note]];
    return <details className="hw-row-details"><summary>参数与依据</summary><dl>{fields.map(([label,value])=><React.Fragment key={label}><dt>{label}</dt><dd>{cell(value)||'待确认'}</dd></React.Fragment>)}</dl><details><summary>查看关联原文</summary>{(Array.isArray(r.refs)?r.refs:[]).map(ref=>{const f=facts.get(cell(ref));return <p key={cell(ref)}><strong>{cell(ref)} · {f?.locator||'来源编号'}</strong><br/>{f?.text||'见完整工作簿输入追溯'}</p>})}</details></details>;
  }
  const communication=rows.filter(r=>r.kind==='communication').length,software=rows.filter(r=>r.kind==='software').length,protection=rows.filter(r=>r.kind==='protection').length;
  return <div className="hw-workbook">
    <div className="hw-metrics hw-workbook-metrics" aria-label="设计场景统计">{[[rows.length,'逻辑接口'],[base,'基础硬接线'],[all,'本版候选全选'],[w.modules.length,'I/O模块']].map(([value,label])=><span key={label}><strong>{value}</strong>{label}</span>)}</div>
    <p className="hw-caption">通信 {communication} 项 · 内部变量 {software} 项 · 独立保护 {protection} 项。候选全选包含条件性及互斥硬接线备选，不代表最终安装规模。</p>
    <nav className="cs-tabs" aria-label="硬件设计结果">{tabs.map(([key,title])=><button key={key} className={tab===key?'selected':''} aria-pressed={tab===key} onClick={()=>changeTab(key)}>{title}</button>)}</nav>
    {['io','logical','protection'].includes(tab)&&<>
      <div className="hw-filter"><input aria-label="筛选接口台账" placeholder="搜索位号、完整名称、设备或预地址" value={query} onChange={e=>{setQuery(e.target.value);setPage(1)}}/>
        {tab!=='protection'&&<label>类型<select aria-label="接口类型" value={kind} onChange={e=>{setKind(e.target.value);setPage(1)}}><option value="all">全部类型</option>{(tab==='io'?['AI','DI','AO','DO']:['communication','software']).map(k=><option key={k} value={k}>{kindName(k)}</option>)}</select></label>}
        {tab==='io'&&<label>场景<select aria-label="接口配置场景" value={scenario} onChange={e=>{setScenario(e.target.value);setPage(1)}}><option value="all">全部候选</option><option value="base">基础硬接线</option><option value="alternative">通信的硬接线备选</option><option value="conditional">条件性配置</option></select></label>}
      </div>
      {tab==='protection'&&<p className="hw-caption">独立保护的测量、执行与责任边界单独登记，不占普通I/O；过程只读镜像在通信或物理接口中查看。</p>}
      <p className="hw-row-count">共 {filtered.length} 项，显示 {filtered.length?(current-1)*25+1:0}–{Math.min(current*25,filtered.length)} 项。</p>
      <Table headers={tab==='io'?['设备与完整信号名称','I/O / 制式','配置场景','模块 / 通道','项目预地址与端子']:tab==='logical'?['设备与完整信号名称','类别 / 方向','来源 / 协议','内容与失效处理','硬接线备选']:['设备与完整信号名称','方向与边界','接口要求','故障处理']}>
        {shown.map(r=><tr key={cell(r.id)}><td><strong>{cell(r.name)}</strong><p>{cell(r.device)}</p><code>{cell(r.tag)}</code>{details(r)}</td>
          {tab==='io'?<><td>{cell(r.io_type)}<p>{cell(r.electrical)}</p></td><td><span className={'cs-badge '+(r.base===true?'matched':'conditional')}>{r.base===true?'基础硬接线':r.kind==='communication'?'通信互斥备选':'条件性配置'}</span><p>{cell(r.status)}</p></td><td>{cell(r.module)} / CH{cell(r.channel)}</td><td><code>{cell(r.address)}</code><p>{cell(r.terminal)}</p></td></>:
          tab==='logical'?<><td>{kindName(r.kind)}<p>{kindName(r.direction)}</p></td><td>{r.kind==='software'?'内部计算或组合状态':cell(r.station)}<p>{r.kind==='software'?'不占物理通道':cell(r.protocol)}</p></td><td>{cell(r.range)}<p>{cell(r.failure)}</p></td><td>{r.upper===true?<>{cell(r.io_type)}<p>与通信择一配置</p><code>{cell(r.address)}</code></>:'无普通硬接线备选'}</td></>:
          <><td>{kindName(r.direction)}<p>{cell(r.independence)}</p></td><td>{cell(r.electrical)}<p>{cell(r.timing)}</p></td><td>{cell(r.failure)}<p>不计普通I/O</p></td></>}
        </tr>)}
      </Table>
      {!filtered.length&&<p className="hw-empty">当前筛选条件下没有接口。</p>}
      {pages>1&&<div className="hw-pagination" aria-label="接口分页"><button disabled={current===1} onClick={()=>setPage(current-1)}>上一页</button><span>第 {current} / {pages} 页</span><button disabled={current===pages} onClick={()=>setPage(current+1)}>下一页</button></div>}
    </>}
    {tab==='hardware'&&<>
      <p className="hw-caption">模块、机柜分支槽位、端子及BOM均由同一台账生成；下表为项目预分配，实际型号及安装条件按目录与冻结事项确认。</p>
      <details className="cs-detail"><summary>控制器、供电、网络与冗余方案</summary>{[['控制器',w.topology.controller],['选型依据',w.topology.controller_basis],['容量边界',w.topology.capacity_basis],['供电',w.topology.power],['网络',w.topology.network],['冗余',w.topology.redundancy]].map(([title,content])=><div key={title}><h4>{title}</h4><p>{content}</p></div>)}</details>
      <Table headers={columns.modules.map(c=>c[0])}>{w.modules.map(m=><tr key={cell(m.id)}><td><strong>{cell(m.id)}</strong><p>{cell(m.scenario)}</p></td><td>{cell(m.cabinet)}</td><td>{cell(m.branch)} / {cell(m.slot)}<p>底座 {cell(m.base)} / {cell(m.base_slot)}</p></td><td>{cell(m.model)}<p>{cell(m.partition)}</p></td><td>{cell(m.base_used)} / {cell(m.used)}</td><td>{cell(m.capacity)} / {cell(m.spare)}</td></tr>)}</Table>
      <h4>规格与依据</h4>{w.topology.specs.map(s=><details className="cs-detail" key={s.id}><summary>{s.model} · {s.channels}通道 · {s.status==='supplied'?'输入目录规格':'功能规格建议'}</summary><p>{s.electrical}</p><p>{s.basis}</p></details>)}
    </>}
    {tab==='review'&&<>
      <article className="cs-detail hw-review-summary"><h4>{w.review.verdict==='pass'?'内容复审通过':'内容复审 · 有待修订项'}</h4><p>{w.review.summary}</p><small>内容复审与工程批准、厂家确认及现场验证分别记录。</small></article>
      {w.review.findings.map(f=><article className="cs-detail" key={f.id}><h4>{f.id}<span className="cs-badge">{f.severity==='major'?'需修订':'追踪补充'}</span></h4><p>{f.reason}</p><p>处理：{f.action}</p><small>{f.refs.join('、')}</small></article>)}
      <h4>待提资与冻结条件 · {w.open_items.length} 项</h4>{w.open_items.map((item,i)=><details className="cs-detail" key={item.id+i}><summary>{item.topic}</summary><p>{item.action}</p><small>责任方：{item.owner} · {item.refs.join('、')}</small></details>)}
      <details className="cs-detail"><summary>程序一致性校核</summary><ul>{w.checks.map(check=><li key={check}>{check}</li>)}</ul></details>
    </>}
    {tab==='source'&&<><p>{input.name}</p><code className="hw-hash">{input.sha256}</code><p>{input.facts.length} 条原文已保留。各接口展开“参数与依据”可查看对应原文；完整记录包含在Excel的输入追溯工作表。</p>{input.lineage.map((s,i)=><p key={i}>{s}</p>)}</>}
  </div>;
}
