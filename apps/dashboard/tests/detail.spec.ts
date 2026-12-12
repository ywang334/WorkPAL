import {expect,test} from '@playwright/test';
import {mkdir} from 'node:fs/promises';
import {downloadArtifact,loginForBrowser} from './office-helpers';

test('同一任务在其他页面启动新执行后，当前页面切换到最新执行及真实失败阶段',async({page,request})=>{
  const taskId='10000000-0000-4000-8000-000000000001';
  const oldId='10000000-0000-4000-8000-000000000002',newId='10000000-0000-4000-8000-000000000003';
  let latest=oldId;
  const task={schema_version:'1.0',task_id:taskId,project:'执行状态切换回归',created_at:'2026-11-09T06:39:36Z',updated_at:'2026-11-09T07:44:38Z',current_version_id:null,sources:[]};
  const step=(key:string,status:string,activity:string)=>({key,role:'detail-'+key,title:key,status,activity,summary:'',characters:0});
  const runs={
    [oldId]:{schema_version:'1.0',run_id:oldId,task_id:taskId,status:'failed',stage:'parallel',created_at:'2026-11-09T06:39:52Z',updated_at:'2026-11-09T06:46:18Z',steps:[step('safety','completed','分析结果已保存'),step('cases','failed','依据编号无效或缺失：R1-CF-24')],events:[],cancel_requested:false,recoverable:false,error_code:'STRATEGY_REFERENCE_INVALID',error:'依据编号无效或缺失：R1-CF-24',version_id:null},
    [newId]:{schema_version:'1.0',run_id:newId,task_id:taskId,status:'failed',stage:'integration',created_at:'2026-11-09T07:44:38Z',updated_at:'2026-11-09T07:51:23Z',steps:[step('safety','completed','复用相同输入的已完成结果'),step('cases','completed','分析结果已保存')],events:[],cancel_requested:false,recoverable:true,error_code:'STRATEGY_CONTEXT_BUDGET',error:'完整任务超过上下文预算，请按控制子系统拆分；未发送或截断原文',version_id:null},
  };
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.route('**/api/v1/detail/tasks',route=>route.fulfill({json:{schema_version:'1.0',items:[{...task,current_run_id:latest}]}}));
  await page.route('**/api/v1/detail/tasks/'+taskId,route=>route.fulfill({json:{...task,current_run_id:latest}}));
  await page.route('**/api/v1/detail/tasks/'+taskId+'/versions',route=>route.fulfill({json:{schema_version:'1.0',items:[]}}));
  await page.route('**/api/v1/detail/runs/*',route=>route.fulfill({json:runs[route.request().url().split('/').at(-1)!]}));
  await page.goto('/#detail/'+taskId);
  await expect(page.locator('.dd-execution')).toHaveAttribute('data-run-id',oldId);
  await expect(page.locator('.cs-agents article').nth(1)).toContainText('R1-CF-24');
  latest=newId;
  await expect(page.locator('.dd-execution')).toHaveAttribute('data-run-id',newId,{timeout:10000});
  await expect(page.locator('.cs-agents article').nth(1)).toContainText('已完成');
  await expect(page.locator('.dd-execution')).not.toContainText('R1-CF-24');
  await expect(page.locator('.cs-agents article').nth(2)).toContainText('发送前检查失败');
  await expect(page.locator('.dd-execution')).toContainText('完整任务超过上下文预算');
  await expect(page.getByText('本次执行开始：',{exact:false})).toBeVisible();
});

test('四份实际产物：并发、刷新、用例、追溯、评估和Word导出',async({page,request})=>{
  test.setTimeout(120000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#detail');
  await expect(page.getByRole('heading',{name:'测控系统详细设计',exact:true,level:2})).toBeVisible();
  await page.getByRole('textbox',{name:'项目名称',exact:true}).fill('浏览器详细设计并行验证');
  await page.getByRole('button',{name:'旧版分开上传',exact:true}).click();
  const inputs=[['上传测控需求','AP1000主给水系统测控需求卡_基础审核通过版.docx'],['上传控制策略方案','控制策略方案_完整版.docx'],['上传I/O信号分配表','I-O信号分配表_完整版.xlsx'],['上传硬件配置图','硬件配置图_完整版.pdf']];
  for(const [label,file] of inputs){await page.getByLabel(label,{exact:true}).setInputFiles('../../'+file);await expect(page.locator('.dd-inputs').getByText(file,{exact:true})).toBeVisible()}
  await page.getByRole('button',{name:'开始测控系统详细设计 →'}).click();
  await expect(page.locator('.cs-agents article').nth(0)).toContainText('正在执行',{timeout:20000});
  await expect(page.locator('.cs-agents article').nth(1)).toContainText('正在执行',{timeout:10000});
  await page.reload();
  await expect(page.locator('.cs-agents article').nth(0)).toContainText('正在执行');
  const word=page.getByRole('link',{name:'下载详细设计方案（Word） ↓'});
  await expect(word).toBeVisible({timeout:60000});
  await expect(page.getByText('共 50 个用例。展开查看进入、退出、逻辑及控制输出。')).toBeVisible();
  await page.getByRole('textbox',{name:'筛选详细设计条目'}).fill('SC-OP-01');
  await page.locator('.dd-case summary').first().click();
  await expect(page.locator('.dd-case dt').getByText('进入条件',{exact:true})).toBeVisible();
  await page.getByRole('button',{name:'需求追溯',exact:true}).click();
  await page.getByRole('textbox',{name:'筛选详细设计条目'}).fill('R1-CF-01');
  await expect(page.locator('.cs-result tbody tr')).toHaveCount(1);
  await expect(page.locator('.cs-result tbody tr')).toContainText('计划验证 / 未执行');
  await page.getByRole('button',{name:'预期效果',exact:true}).click();
  await expect(page.locator('.cs-result').getByRole('heading',{name:'闭环稳态精度 证据不足',exact:true})).toBeVisible();
  await expect(page.locator('.cs-result').getByText('证据不足，待评估',{exact:false}).first()).toBeVisible();
  const download=await downloadArtifact(page,'.hw-downloads a:first-child');
  expect(download.suggestedFilename()).toBe('测控系统详细设计方案.docx');
  await mkdir('../../var/verification/detail/ui',{recursive:true});
  await page.screenshot({path:'../../var/verification/detail/ui/desktop.png',fullPage:true});
  await page.setViewportSize({width:390,height:844});
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await expect(word).toBeVisible();
  await page.screenshot({path:'../../var/verification/detail/ui/mobile.png',fullPage:true});
});

test('统一硬件Excel仅上传一次，旧版可切换',async({page,request})=>{
  test.setTimeout(60000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#detail');
  await page.getByRole('textbox',{name:'项目名称',exact:true}).fill('浏览器统一硬件输入');
  await page.getByLabel('上传测控需求',{exact:true}).setInputFiles('../../AP1000主给水系统测控需求卡_基础审核通过版.docx');
  await expect(page.locator('.dd-inputs').getByText('AP1000主给水系统测控需求卡_基础审核通过版.docx',{exact:true})).toBeVisible();
  await page.getByLabel('上传控制策略方案',{exact:true}).setInputFiles('../../控制策略方案_完整版.docx');
  await expect(page.locator('.dd-inputs').getByText('控制策略方案_完整版.docx',{exact:true})).toBeVisible();
  const uploaded: {kind:string;status:number}[]=[];
  page.on('response',async response=>{if(response.request().method()==='POST'&&/\/detail\/tasks\/[^/]+\/sources$/.test(response.url())){const body=await response.json();uploaded.push({kind:body.kind,status:response.status()})}});
  await page.getByLabel('上传统一硬件设计工作簿',{exact:true}).setInputFiles('../../stages/stages-3/物理接口与硬件设计_优化版.xlsx');
  await expect(page.getByText('工作簿已读取',{exact:false})).toBeVisible({timeout:20000});
  await expect(page.getByRole('button',{name:'开始测控系统详细设计 →',exact:true})).toBeEnabled();
  const sourceLinks=await page.locator('.dd-inputs a').evaluateAll(links=>links.map(a=>(a as HTMLAnchorElement).pathname.split('/')[5]));expect(new Set(sourceLinks).size).toBe(1);
  await expect.poll(()=>uploaded.map(r=>r.kind)).toEqual(['io']);expect(uploaded.every(r=>r.status===200)).toBe(true);
  await expect(page.getByLabel('上传硬件配置图',{exact:true})).toHaveCount(0);
  await page.getByRole('button',{name:'旧版分开上传',exact:true}).click();
  await expect(page.getByLabel('上传I/O信号分配表',{exact:true})).toBeVisible();await expect(page.getByLabel('上传硬件配置图',{exact:true})).toBeVisible();await expect(page.getByRole('button',{name:'开始测控系统详细设计 →',exact:true})).toBeDisabled();
  await expect(page.locator('.dd-inputs').getByText('控制策略方案_完整版.docx',{exact:true})).toBeVisible();
});
