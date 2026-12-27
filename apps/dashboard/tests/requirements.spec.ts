import {newRegistrationCode} from './office-helpers';
import {expect,test} from '@playwright/test';
import {readFileSync,mkdtempSync,writeFileSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {spawnSync} from 'node:child_process';

test.beforeEach(async({page,request})=>{
  // This suite retains the parallel-v2 compatibility cases, including its
  // five-role activity and failure fixtures. The new document default is
  // exercised end to end in requirements-document.spec.ts.
  await page.route('**/api/v1/requirements/tasks/*/runs',async route=>{
    if(route.request().method()!=='POST')return route.continue();
    const body=route.request().postDataJSON();
    if(body.operation==='generate'&&body.workflow_version==='document-v3'){
      return route.continue({postData:JSON.stringify({...body,workflow_version:'parallel-v2',review_mode:'basic'})});
    }
    return route.continue();
  });
  const auth=await (await request.get('/api/v1/auth/me')).json();
  const headers={Origin:'http://127.0.0.1:18001','X-CSRF-Token':auth.csrf_token};
  const credentials={username:'rq-'+Date.now()+'-'+Math.random().toString(16).slice(2,8),password:'requirements-member-password'};
  const registered=await request.post('/api/v1/auth/register',{data:{...credentials,registration_code:await newRegistrationCode(),display_name:'测控需求验证成员'},headers});
  expect(registered.status()).toBe(201);expect((await registered.json()).is_admin).toBe(false);
  expect((await request.post('/api/v1/auth/login',{data:credentials,headers})).status()).toBe(200);
  await page.context().addCookies((await request.storageState()).cookies);
});
const reference=readFileSync('../../AP1000主给水系统测控资料_完整版.md');
async function completed(page:import('@playwright/test').Page){
  await expect(page.locator('.rq-status')).toContainText('执行完成',{timeout:30000});
  await expect(page.getByRole('link',{name:'下载测控需求（Word） ↓'})).toBeVisible();
}

test('测控需求：从头、历史半成品、手工 Word 修订及版本隔离',async({page})=>{
  test.setTimeout(120000);
  await page.goto('/');
  await page.locator('.of-sidebar nav').getByRole('button',{name:'控制需求分析',exact:true}).click();
  await expect(page.locator('.of-topbar h1')).toHaveText('控制需求分析');
  const name='AP1000 浏览器测控需求 '+Date.now();
  await page.getByLabel('项目名称',{exact:true}).fill(name);
  await page.getByLabel('本次需求').fill('依据公开参考整理主给水需求；保护定值无批准依据，不能编造。');
  await expect(page.getByLabel('模块名称',{exact:true})).toHaveCount(0);
  await expect(page.getByLabel('设计基线 / 资料版本')).toHaveCount(0);
  await expect(page.getByLabel('系统边界与关注范围')).toHaveCount(0);
  await expect(page.getByLabel('新增资料性质')).toHaveCount(0);
  await expect(page.getByLabel('资料修订号（选填）')).toHaveCount(0);
  await page.getByRole('button',{name:'＋ 添加附件',exact:true}).click();
  await page.getByLabel('上传测控资料',{exact:true}).setInputFiles({name:'AP1000主给水系统测控资料_完整版.md',mimeType:'text/markdown',buffer:reference});
  await expect(page.getByText('已接收 1 个文件。',{exact:false})).toBeVisible();
  await expect(page.locator('.rq-attachments')).toContainText('AP1000主给水系统测控资料_完整版.md');
  await page.screenshot({path:'../../var/verification/requirements/screenshots/new.png',fullPage:true});
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  await completed(page);
  const firstUrl=page.url();const firstHref=await page.getByRole('link',{name:'下载测控需求（Word） ↓'}).getAttribute('href');
  const first=await page.request.get(firstHref!);expect(first.status()).toBe(200);
  await expect(page.getByText('待补充草稿 / 半成品',{exact:false})).toBeVisible();
  await page.getByRole('tab',{name:'证据表',exact:true}).click();
  await expect(page.locator('.rq-evidence')).toContainText('AP1000主给水系统测控资料_完整版.md');
  await page.getByRole('tab',{name:/遗留问题 \(/}).click();
  await expect(page.locator('.rq-issues')).toContainText('缺少项目批准');
  await page.screenshot({path:'../../var/verification/requirements/screenshots/issues.png',fullPage:true});
  await page.locator('.rq-issue').first().click();
  await expect(page.getByRole('dialog',{name:'遗留问题详情'})).toContainText('所需资料');
  await page.getByRole('dialog',{name:'遗留问题详情'}).getByRole('button',{name:'基于此需求完善',exact:true}).click();
  await expect(page.getByRole('button',{name:'取消聚焦',exact:true})).toBeVisible();
  await expect(page.getByLabel('本次需求')).toHaveValue(/ISS-/);
  await page.getByRole('button',{name:'移除已有需求',exact:true}).click();
  await expect(page.getByRole('button',{name:'取消聚焦',exact:true})).toHaveCount(0);
  await page.goto(firstUrl);await page.reload();await completed(page);
  await page.getByRole('tab',{name:'分析与版本变化'}).click();
  await expect(page.locator('.rq-rounds > article')).toHaveCount(1);
  await page.locator('.rq-audit-pieces').first().locator('summary').click();
  await expect(page.locator('.rq-audit-piece').first()).toContainText('基础审核');
  await page.reload();await completed(page);expect(page.url()).toBe(firstUrl);
  await page.getByRole('button',{name:'基于此需求完善',exact:true}).click();
  await expect(page.getByRole('button',{name:'完善测控需求',exact:true})).toBeVisible();
  await page.getByLabel('本次需求').fill('补充功能：新增异常监视及人工恢复条件。');
  await page.getByRole('button',{name:'完善测控需求',exact:true}).click();await completed(page);
  await expect(page.locator('.rq-requirement').first()).toContainText('补充功能');
  await page.getByRole('tab',{name:'分析与版本变化'}).click();
  await page.getByRole('button',{name:'查看版本差异',exact:true}).click();
  await page.locator('.rq-comparison').first().locator('summary').click();
  await expect(page.locator('.rq-comparison').first()).toContainText('基础版本');
  await expect(page.locator('.rq-comparison').first()).toContainText('本次补充功能');
  await page.getByRole('tab',{name:'需求内容',exact:true}).click();
  const secondHref=await page.getByRole('link',{name:'下载测控需求（Word） ↓'}).getAttribute('href');expect(secondHref).not.toBe(firstHref);
  const directory=mkdtempSync(join(tmpdir(),'requirements-word-'));
  try{
    const file=join(directory,'手工半成品.docx');writeFileSync(file,await first.body());
    const edited=spawnSync('../../.venv/bin/python',['-c',"from docx import Document;import sys;d=Document(sys.argv[1]);d.add_paragraph('手工修订：增加需保留的给水监视功能。');d.save(sys.argv[1])",file]);
    expect(edited.status,edited.stderr.toString()).toBe(0);
    await page.getByRole('button',{name:'＋ 新建测控需求',exact:true}).click();
    await page.getByLabel('项目名称',{exact:true}).fill(name+' 上传修订');
    await page.getByRole('button',{name:'＋ 添加附件',exact:true}).click();
    await page.getByLabel('上传已有测控需求').setInputFiles(file);
    await page.getByLabel('本次需求').fill('完善实际上传的文件，保留手工修订。');
    await page.getByRole('button',{name:'完善测控需求',exact:true}).click();await completed(page);
    await expect(page.locator('.rq-requirement').first()).toContainText('手工修订：增加需保留');
    await page.getByRole('tab',{name:'分析与版本变化'}).click();
    await page.getByRole('button',{name:'查看版本差异',exact:true}).click();
    await expect(page.locator('summary').filter({hasText:'本次上传的基础需求实际文本'})).toBeVisible();
    expect(await (await page.request.get(firstHref!)).body()).toEqual(await first.body());
    await page.getByRole('button',{name:'基于此需求完善',exact:true}).click();
    await page.getByRole('button',{name:'移除已有需求',exact:true}).click();
    await page.getByLabel('本次需求').fill('独立新任务，仅关注当前文字。');
    await page.getByRole('button',{name:'生成测控需求',exact:true}).click();await completed(page);
    await expect(page.locator('.rq-requirement').first()).not.toContainText('手工修订');
    await expect(page.locator('.rq-requirement').first()).not.toContainText('补充功能');
    await page.locator('.of-sidebar nav').getByRole('button',{name:'我的任务',exact:true}).click();
    await page.locator('.of-resource-card').filter({has:page.getByRole('heading',{name,exact:true})}).first().getByRole('button',{name:'打开测控需求',exact:true}).click();
    await completed(page);
  }finally{rmSync(directory,{recursive:true,force:true})}
});

for(const width of [390,320])test(`测控需求窄屏 ${width}px`,async({page})=>{
  await page.setViewportSize({width,height:844});await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('窄屏给水控制需求 '+width);
  await page.getByLabel('本次需求').fill('整理给水控制需求，未知定值留空。');
  await expect(page.getByRole('button',{name:'生成测控需求',exact:true})).toBeEnabled();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();await completed(page);
  await page.getByRole('tab',{name:/遗留问题 \(/}).click();
  await page.locator('.rq-issue').first().click();await expect(page.getByRole('dialog')).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});


test('测控需求取消后终态持久化且不再显示取消处理中',async({page})=>{
  await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('浏览器取消验证');
  await page.getByLabel('本次需求').fill('整理控制需求，取消测试不发布文件。');
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  await expect(page.getByRole('button',{name:'取消分析',exact:true})).toBeVisible();
  await page.getByRole('button',{name:'取消分析',exact:true}).click();
  await expect(page.getByRole('alertdialog',{name:'取消测控需求分析'})).toBeVisible();
  await page.getByRole('button',{name:'确认取消',exact:true}).click();
  await expect(page.locator('.rq-status')).toContainText('已取消');
  await expect(page.locator('.rq-status')).not.toContainText('取消处理中');
  await expect(page.getByRole('link',{name:'下载测控需求（Word） ↓'})).toHaveCount(0);
  await page.reload();
  await expect(page.locator('.rq-status')).toContainText('已取消');
  await expect(page.locator('.rq-status')).not.toContainText('取消处理中');
});

test('测控需求格式失败后明确显示已停止且刷新保留终态',async({page})=>{
  await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('浏览器格式失败验证');
  await page.getByLabel('本次需求').fill('验证格式失败后的终态提示。');
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  for(const reload of [false,true]){
    if(reload)await page.reload();
    await expect(page.locator('.rq-status')).toContainText('执行失败');
    await expect(page.getByRole('list',{name:'分析计划'})).toBeVisible();
    await expect(page.getByRole('alert')).toContainText('执行已停止，未完成全部分析阶段');
    await expect(page.getByRole('progressbar',{name:'测控需求分析阶段进度'})).toHaveCount(0);
    await expect(page.getByRole('button',{name:'取消分析',exact:true})).toHaveCount(0);
    await expect(page.getByRole('button',{name:'继续原执行',exact:true})).toHaveCount(0);
    await expect(page.getByRole('link',{name:'下载测控需求（Word） ↓'})).toHaveCount(0);
    await expect(page.getByText('AGENT_OUTPUT_INVALID · 模型输出格式校验失败：scenario_exit_conditions: missing',{exact:true})).toBeVisible();
  }
});

test('失败提示中的继续原执行可点击并反馈恢复结果',async({page})=>{
  await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('浏览器恢复验证');
  await page.getByLabel('本次需求').fill('验证从已保存阶段继续原执行。');
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  await expect(page.locator('.rq-status')).toContainText('执行失败');
  const originalUrl=page.url();
  const button=page.getByRole('alert').getByRole('button',{name:'继续原执行',exact:true});
  await expect(button).toBeVisible();
  let recoverRequests=0;
  await page.route('**/api/v1/requirements/runs/*/recover',async route=>{
    recoverRequests++;
    await new Promise(resolve=>setTimeout(resolve,350));
    await route.continue();
  });
  await button.click();
  await expect(page.getByRole('button',{name:'正在恢复…',exact:true})).toBeDisabled();
  await expect(page.locator('.rq-notice').filter({hasText:'恢复请求已提交'})).toBeVisible();
  await completed(page);
  expect(page.url()).toBe(originalUrl);
  expect(recoverRequests).toBe(1);
  await expect(page.getByRole('button',{name:'继续原执行',exact:true})).toHaveCount(0);
  await page.reload();await completed(page);
});

test('测控执行默认展开首个子智能体，实时动态置顶并支持切换',async({page})=>{
  await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('浏览器执行记录验证');
  await page.getByLabel('本次需求').fill('整理给水控制需求，观察过程与保存结果。');
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  await expect(page.getByRole('list',{name:'分析计划'}).locator('li')).toHaveCount(5);
  await expect(page.getByRole('progressbar')).toHaveCount(0);
  await expect(page.getByRole('tablist',{name:'子智能体'}).getByRole('tab')).toHaveCount(5);
  await expect(page.getByRole('tab',{name:/控制功能/})).toHaveAttribute('aria-selected','true');
  await expect(page.locator('.rq-activity-heading h4')).toHaveText('控制功能 · 执行动态');
  await expect(page.getByRole('status',{name:'当前执行状态'})).toContainText('模型正在处理');
  await page.getByRole('tab',{name:/控制模式/}).click();
  await expect(page.locator('.rq-activity-heading h4')).toHaveText('控制模式 · 执行动态');
  await expect(page.getByRole('status',{name:'当前执行状态'})).toContainText('已接收 96 字');
  await expect(page.locator('.rq-timeline li').first()).toContainText('浏览器验证动态');
  await expect(page.getByRole('tab',{name:/控制模式/})).toHaveAttribute('aria-selected','true');
  await expect(page.locator('.rq-timeline')).not.toContainText('控制功能 ·');
  expect(await page.locator('.rq-timeline li').evaluateAll(items=>{
    const times=items.map(item=>Date.parse(item.getAttribute('data-event-time')||''));
    return times.every((value,index)=>index===0||times[index-1]>=value);
  })).toBe(true);
  await expect(page.locator('.rq-timeline li').first()).toHaveClass(/rq-event-latest/);
  await expect(page.locator('.rq-timeline li').nth(1)).toHaveClass(/rq-event-old/);
  await expect(page.locator('.rq-execution')).not.toContainText('五专业并行');
  await expect(page.locator('.rq-execution')).not.toContainText('只审核一轮');
  await page.screenshot({path:'../../var/verification/requirements/harness-ui-running.png',fullPage:true});
  await completed(page);
  await expect(page.getByRole('list',{name:'执行时间线'})).toBeVisible();
  await expect(page.locator('.rq-saved-results')).toContainText('已保存的需求');
  await expect(page.locator('.rq-execution-meta')).toContainText('已用时');
  await page.getByRole('tab',{name:/控制功能/}).click();
  await expect(page.locator('.rq-timeline')).toContainText('测试专业独立分析完成');
  await expect(page.locator('.rq-timeline')).toContainText('控制功能');
  await page.reload();
  await completed(page);
  await expect(page.getByRole('list',{name:'分析计划'}).locator('li.done')).toHaveCount(5);
  await expect(page.locator('.rq-timeline')).toContainText('Word 已生成');
  await page.screenshot({path:'../../var/verification/requirements/harness-ui-completed.png',fullPage:true});
  await page.getByRole('tab',{name:'分析与版本变化'}).click();
  const newRun=page.waitForResponse(response=>response.url().endsWith('/runs')&&response.request().method()==='POST');
  await page.getByRole('button',{name:'重新审核覆盖'}).click();
  const run=await (await newRun).json();
  await expect(page.locator('.rq-notice').filter({hasText:'本次独立审核：'})).toBeVisible();
  const current=await (await page.request.get('/api/v1/requirements/runs/'+run.run_id)).json();
  expect(current.status).toBe('completed');
});

test('局部提取失败保留可下载草稿并明确标出未完成复核',async({page})=>{
  await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('浏览器局部失败验证');
  await page.getByLabel('本次需求').fill('整理给水需求；无法提取的步骤必须明确保留遗留问题。');
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  await completed(page);
  await expect(page.locator('.rq-incomplete')).toContainText('1 个步骤未形成有效增量');
  await expect(page.locator('.rq-incomplete')).toContainText('不能视为已完成全部工程复核');
  await page.getByRole('tab',{name:/控制指标/}).click();
  await expect(page.locator('.rq-timeline')).toContainText('任务仍待复核');
  await page.getByRole('tab',{name:/遗留问题 \(/}).click();
  await page.getByLabel('检索遗留问题').fill('未形成有效结果');
  await expect(page.locator('.rq-issue')).toHaveCount(1);
});


test('审核建议可编辑保存，确认资料后生成审核通过的新版本',async({page})=>{
  test.setTimeout(180000);
  await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('浏览器建议闭环验证');
  await page.getByRole('button',{name:'＋ 添加附件',exact:true}).click();
  await page.getByLabel('上传测控资料',{exact:true}).setInputFiles({name:'AP1000主给水系统测控资料_完整版.md',mimeType:'text/markdown',buffer:reference});
  await expect(page.getByText('已接收 1 个文件。',{exact:false})).toBeVisible();
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  await completed(page);
  const originalHref=await page.getByRole('link',{name:'下载测控需求（Word） ↓'}).getAttribute('href');
  const original=await (await page.request.get(originalHref!)).body();
  await page.getByRole('button',{name:'处理审核问题',exact:true}).click();
  const panel=page.getByRole('region',{name:'审核问题补充'});
  await expect(panel).toBeVisible();
  await panel.getByRole('button',{name:'采纳全部建议',exact:true}).click();
  const editor=panel.locator('.rq-feedback-item').first().getByRole('textbox',{name:/补充内容/});
  await editor.fill('补充运行记录：每次恢复授权均记录操作员、时间戳和恢复原因。');
  await panel.getByRole('button',{name:'保存补充内容',exact:true}).click();
  await expect(panel.getByRole('status')).toContainText('补充内容已保存');
  await page.reload();await completed(page);
  await page.getByRole('button',{name:'处理审核问题',exact:true}).click();
  await expect(panel.locator('.rq-feedback-item').first().getByRole('textbox',{name:/补充内容/})).toHaveValue('补充运行记录：每次恢复授权均记录操作员、时间戳和恢复原因。');
  await panel.getByRole('checkbox',{name:'AP1000主给水系统测控资料_完整版.md',exact:true}).check();
  await expect(panel.getByRole('button',{name:'提交补充并审核',exact:true})).toBeDisabled();
  await panel.getByRole('checkbox',{name:'我确认所选资料和填写内容可作为本项目的设计输入',exact:true}).check();
  await panel.getByRole('heading',{name:'处理审核问题',exact:true}).scrollIntoViewIfNeeded();
  await page.screenshot({path:'../../var/verification/requirements/feedback-choice-desktop.png',fullPage:true});
  await page.setViewportSize({width:390,height:844});
  await panel.getByRole('heading',{name:'处理审核问题',exact:true}).scrollIntoViewIfNeeded();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await page.screenshot({path:'../../var/verification/requirements/feedback-choice-mobile.png',fullPage:true});
  await page.setViewportSize({width:1365,height:1000});
  await panel.getByRole('button',{name:'提交补充并审核',exact:true}).click();
  await expect(page.locator('.rq-result-status strong')).toHaveText('基础审核通过',{timeout:120000});
  const currentHref=await page.getByRole('link',{name:'下载测控需求（Word） ↓'}).getAttribute('href');
  expect(currentHref).not.toBe(originalHref);
  await expect(page.locator('.rq-result-status')).toContainText('建议 0 项');
  expect(await (await page.request.get(originalHref!)).body()).toEqual(original);
  await page.getByRole('tab',{name:'需求内容',exact:true}).click();
  await expect(page.locator('.rq-category').filter({hasText:'恢复授权均记录操作员'})).toHaveCount(1);
  await page.getByRole('tab',{name:/遗留问题 \(/}).click();
  await expect(page.locator('.rq-issues')).toContainText('当前筛选下没有问题');
});
