import {expect,test} from '@playwright/test';
import {mkdir} from 'node:fs/promises';
import {downloadArtifact,loginForBrowser} from './office-helpers';

test('示例详细设计按项目生成并下载交付资料',async({page,request})=>{
  test.setTimeout(120000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#software');
  await page.getByRole('textbox',{name:'项目名称',exact:true}).fill('详细设计项目交付');
  await expect(page.getByLabel('生成范围',{exact:true})).toHaveValue('project');
  await page.getByLabel('上传测控系统详细设计方案',{exact:true}).setInputFiles('../../stages/stages-5/input.docx');
  await expect(page.locator('.sw-source')).toContainText('97 个工作项');
  await page.getByRole('button',{name:'开始控制软件编码 →'}).click();
  await expect(page.getByRole('link',{name:'下载接口与闭环状态（Excel） ↓'})).toBeVisible({timeout:90000});
  await expect(page.getByRole('link',{name:'下载交付说明（Word） ↓'})).toBeVisible();
  await page.getByRole('button',{name:'设计追溯',exact:true}).click();
  await expect(page.locator('.cs-result tbody tr')).toHaveCount(193);
  await expect(page.locator('.cs-result tbody tr').filter({hasText:'仅有索引'})).toHaveCount(96);
});

test('完整生成范围独立于核心草稿，源码与追溯可查看',async({page,request})=>{
  test.setTimeout(90000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#software');
  await page.getByRole('textbox',{name:'项目名称',exact:true}).fill('浏览器完整编码流程');
  await expect(page.getByLabel('生成范围',{exact:true})).toHaveValue('project');
  await page.getByLabel('生成范围',{exact:true}).selectOption('full');
  await page.getByLabel('上传测控系统详细设计方案',{exact:true}).setInputFiles('../../测控系统详细设计方案_完整版.docx');
  await expect(page.locator('.sw-source')).toContainText('50 个控制用例');
  await page.getByRole('button',{name:'开始控制软件编码 →'}).click();
  await expect(page.getByRole('link',{name:'下载控制软件源代码（ZIP） ↓'})).toBeVisible({timeout:60000});
  await expect(page.locator('.cs-result').getByText('当前交付核心模块；完整顺序控制、独立保护矩阵及平台适配尚未完成。',{exact:true})).toHaveCount(0);
  await page.getByLabel('源代码文件').selectOption('src/FB_Control.st');
  await expect(page.locator('.sw-code pre')).toContainText('Workflow fixture');
});

test('完整版Word：并发编码、刷新恢复、源码与审查、真实ZIP下载',async({page,request})=>{
  test.setTimeout(120000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#software');
  await expect(page.getByRole('heading',{name:'控制软件编码',exact:true,level:2})).toBeVisible();
  await page.getByRole('textbox',{name:'项目名称',exact:true}).fill('浏览器软件并行验证');
  await page.getByLabel('生成范围',{exact:true}).selectOption('core');
  await page.getByLabel('上传测控系统详细设计方案',{exact:true}).setInputFiles('../../测控系统详细设计方案_完整版.docx');
  await expect(page.locator('.sw-source')).toContainText('已读取 50 个控制用例');
  await page.getByRole('button',{name:'开始控制软件编码 →'}).click();
  await expect(page.locator('.cs-agents article').nth(0)).toContainText('正在执行',{timeout:20000});
  await expect(page.locator('.cs-agents article').nth(1)).toContainText('正在执行');
  await page.reload();
  await expect(page.locator('.sw-execution')).toBeVisible();
  const zip=page.getByRole('link',{name:'下载控制软件源代码（ZIP） ↓'});
  await expect(zip).toBeVisible({timeout:60000});
  await expect(page.getByText('源码草稿 · 存在待处理事项')).toBeVisible();
  await page.getByLabel('源代码文件').selectOption('src/FB_Control.st');
  await expect(page.locator('.sw-code pre')).toContainText('FUNCTION_BLOCK FB_Control');
  await page.getByRole('button',{name:'审查与问题',exact:true}).click();
  await expect(page.locator('.cs-result')).toContainText('PLATFORM-BINDING');
  await page.getByRole('button',{name:'设计追溯',exact:true}).click();
  await expect(page.locator('.cs-result tbody tr')).toHaveCount(50);
  const download=await downloadArtifact(page,'.hw-downloads a:first-child');
  expect(download.suggestedFilename()).toBe('控制软件源代码_初版.zip');
  await mkdir('../../var/verification/software/ui',{recursive:true});
  await page.screenshot({path:'../../var/verification/software/ui/desktop.png',fullPage:true});
  await page.setViewportSize({width:390,height:844});
  await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await page.screenshot({path:'../../var/verification/software/ui/mobile.png',fullPage:true});
});
