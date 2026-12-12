import {test,expect,type Page} from '@playwright/test';
import {loginForBrowser,downloadArtifact} from './office-helpers';

async function openTool(page: Page, title: string) {
  await page.getByRole('button',{name:'打开'+title,exact:true}).click();
  await expect(page.getByRole('button',{name:'返回工具中心',exact:true})).toBeInViewport();
}

for (const [file, count, name] of [['readable.zip', 2, '说明.txt'], ['test_read_format_rar_noeof.rar', 1, 'test.txt']] as const) {
  test(`解压 ${file} 并下载真实文件`, async ({page, request}) => {
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.goto('/#tools');
    await page.getByLabel('搜索办公工具').fill('解压');
    await openTool(page, '解压文件');
    await expect(page.locator('input[type=file]')).toHaveAttribute('accept', '.zip,.rar');
    await page.locator('input[type=file]').setInputFiles('../../tests/fixtures/archives/' + file);
    await expect(page.locator('.of-tool-form select')).not.toHaveValue('');
    await page.getByRole('button',{name:'下一步'}).click();
    await page.getByRole('button', {name:'开始处理', exact:true}).click();
    await expect(page.locator('.of-text-preview')).toContainText(`已解压 ${count} 个文件`, {timeout:15000});
    await expect(page.locator('.of-execution .of-file')).toHaveCount(count);
    const download = await downloadArtifact(page, '.of-execution .of-file:first-child');
    expect(download.suggestedFilename()).toBe(name);
    expect(await download.failure()).toBeNull();
  });
}


test('自行注册、进入聊天首页和退出',async({page})=>{
  await page.goto('/');
  await expect(page.getByRole('heading',{name:'欢迎回来'})).toBeVisible();
  await page.getByRole('button',{name:'立即注册'}).click();
  await page.getByLabel('用户名',{exact:true}).fill('member-'+Date.now());
  await page.getByLabel('显示名称').fill('测试成员');
  await page.getByLabel('密码',{exact:true}).fill('member-test-password');
  await page.getByRole('button',{name:'注册并登录'}).click();
  await expect(page.locator('.wp-home h1')).toContainText('测试成员',{timeout:20000});
  await page.locator('.wp-profile').click();
  await expect(page.getByRole('button',{name:'账号管理',exact:true})).toHaveCount(0);
  await page.getByRole('button',{name:'退出登录'}).click();
  await expect(page.getByRole('heading',{name:'欢迎回来'})).toBeVisible();
});

test('工具中心直接计算并生成真实文档',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  await page.locator('.of-sidebar nav').getByRole('button',{name:'工具中心',exact:true}).click();
  await openTool(page,'数值与统计计算');
  await page.getByLabel('计算表达式').fill('mean([2,4,6]) + 1');
  await page.getByRole('button',{name:'开始处理',exact:true}).click();
  await expect(page.locator('.of-number')).toHaveText('5',{timeout:20000});
  await page.getByRole('button',{name:'返回工具中心',exact:true}).click();
  await openTool(page,'生成 Word');
  await page.getByLabel('文档标题').fill('办公工具验收文档');
  await page.getByLabel('正文').fill('这是由实际文档生成工具创建的文件。');
  await page.getByRole('button',{name:'开始处理',exact:true}).click();
  await expect(page.locator('.of-file')).toBeVisible({timeout:20000});
  const download=await downloadArtifact(page,'.of-file');
  expect(download.suggestedFilename()).toBe('生成文档.docx');
  expect(await download.failure()).toBeNull();
});

test('新增工具搜索、文本去重、脱敏与工作日计算',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#tools');
  await expect(page.locator('[data-tool-id]')).toHaveCount(24);
  await page.getByRole('button',{name:'文本与隐私',exact:true}).click();
  await expect(page.locator('[data-tool-id]')).toHaveCount(4);
  await page.getByLabel('搜索办公工具').fill('没有这个工具');
  await expect(page.locator('[data-tool-id]')).toHaveCount(0);
  await expect(page.getByRole('heading',{name:'没有匹配的工具'})).toBeVisible();
  await page.getByLabel('搜索办公工具').fill('去重');
  await openTool(page,'文本整理与统计');
  await page.getByLabel('文本内容',{exact:true}).fill('甲\n乙\n甲');
  await page.getByLabel('整理方式').selectOption('deduplicate');
  await page.getByRole('button',{name:'开始处理',exact:true}).click();
  await expect(page.locator('.of-execution')).toContainText('甲\n乙',{timeout:20000});
  await expect(page.locator('.of-file')).toBeVisible({timeout:20000});
  await page.getByRole('button',{name:'返回工具中心',exact:true}).click();
  await expect(page.getByLabel('搜索办公工具')).toHaveValue('去重');
  await expect(page.getByRole('button',{name:'文本与隐私',exact:true})).toHaveAttribute('aria-pressed','true');
  await page.getByLabel('搜索办公工具').fill('脱敏');
  await openTool(page,'常见信息脱敏');
  await page.getByLabel('文本内容',{exact:true}).fill('联系人张三 13812345678 a@test.cn');
  await page.getByLabel('指定词语（可选）').fill('张三');
  await page.getByRole('button',{name:'开始处理',exact:true}).click();
  await expect(page.locator('.of-text-preview')).toContainText('[手机号已遮盖]',{timeout:20000});
  await expect(page.locator('.of-text-preview')).not.toContainText('13812345678');
  await page.getByRole('button',{name:'返回工具中心',exact:true}).click();
  await page.getByRole('button',{name:'全部',exact:true}).click();
  await page.getByLabel('搜索办公工具').fill('工作日');
  await openTool(page,'工作日计算');
  await page.getByLabel('起始日期').fill('2026-10-19');
  await page.getByLabel('结束日期').fill('2026-10-25');
  await page.getByLabel('补班日期（可选）').fill('2026-10-24');
  await page.getByRole('button',{name:'开始处理',exact:true}).click();
  await expect(page.locator('.of-text-preview')).toContainText('5 个工作日',{timeout:20000});
});

test('批量工具上传、调整顺序和下载 ZIP，窄屏不溢出',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.setViewportSize({width:390,height:844});
  await page.goto('/#tools');
  await page.getByLabel('搜索办公工具').fill('打包');
  await openTool(page,'文件打包');
  await page.locator('input[type=file][multiple]').setInputFiles([
    {name:'甲.txt',mimeType:'text/plain',buffer:Buffer.from('甲内容')},
    {name:'乙.txt',mimeType:'text/plain',buffer:Buffer.from('乙内容')},
  ]);
  await expect(page.locator('.of-batch-files li')).toHaveCount(2);
  await expect(page.locator('.of-batch-files li').first()).toContainText('甲.txt');
  await page.getByRole('button',{name:'上移第 2 份文件'}).click();
  await expect(page.locator('.of-batch-files li').first()).toContainText('乙.txt');
  await page.getByRole('button',{name:'下一步'}).click();
  await page.getByRole('button',{name:'开始处理',exact:true}).click();
  await expect(page.locator('.of-text-preview')).toContainText('已打包 2 份文件',{timeout:20000});
  const download=await downloadArtifact(page,'.of-file');
  expect(download.suggestedFilename()).toBe('办公材料.zip');
  expect(await download.failure()).toBeNull();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});


for(const width of [320,390,1024]){
  test(`工具目录、表单及导航适配宽度 ${width}`,async({page,request})=>{
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.setViewportSize({width,height:844});
    await page.goto('/#tools');
    await expect(page.locator('[data-tool-id]')).toHaveCount(24);
    await openTool(page,'PDF 合并与页面整理');
    await expect(page.getByRole('heading',{name:'选择输入文件'})).toBeVisible();
    await expect(page.locator('main')).toBeInViewport();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await page.getByRole('button',{name:'返回工具中心'}).click();
    await expect(page.locator('[data-tool-id]')).toHaveCount(24);
    expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}

test('工具可直接打开、刷新、通过侧栏和浏览器后退回到目录',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#tools');
  await openTool(page,'数值与统计计算');
  await page.reload();
  await expect(page.getByLabel('计算表达式')).toBeVisible();
  await page.goBack();
  await expect(page.locator('[data-tool-id]')).toHaveCount(24);
  await openTool(page,'数值与统计计算');
  await page.getByRole('navigation',{name:'工作区'}).getByRole('button',{name:'工具中心'}).click();
  await expect(page.getByRole('searchbox')).toBeVisible();
});

test('目录内每一种工具都可打开且能返回原分类，文件输入分步校验',async({page,request})=>{
  test.setTimeout(60000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#tools');
  const rows=page.locator('[data-tool-id]');
  await expect(rows).toHaveCount(24);
  const ids=await rows.evaluateAll(items=>items.map(el=>el.getAttribute('data-tool-id')!));
  for(const id of ids){
    await page.locator('[data-tool-id="'+id+'"] button').click();
    await expect(page.locator('.of-tool-body h2')).toBeVisible();
    await expect(page).toHaveURL(new RegExp('#tools/'+id+'$'));
    const form=page.locator('form.of-tool-form');await expect(form).toBeVisible();
    if(await form.getByRole('heading',{name:'选择输入文件'}).count()){
      await expect(form.getByRole('button',{name:'开始处理'})).toHaveCount(0);
      await form.getByRole('button',{name:'下一步'}).click();
      await expect(form.getByRole('heading',{name:'选择输入文件'})).toBeVisible();
    }
    await page.getByRole('button',{name:'返回工具中心'}).click();
  }
});

test('旧收藏入口回到聊天首页，侧栏只保留最近会话与工作区入口',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  for(const hash of ['work','legacy','chat']){
    await page.goto('/#'+hash);
    await expect(page.locator('.wp-home')).toBeVisible();await expect(page).toHaveURL(/#home$/);
    await expect(page.getByRole('button',{name:/我的任务|查看全部|旧版接待记录/})).toHaveCount(0);
  }
  const more=page.getByRole('button',{name:'更多',exact:true});
  for(const title of ['Monitor 诊断','B 回路仿真调优','ST 代码优化']){
    if(await more.getAttribute('aria-expanded')==='false')await more.click();
    await page.locator('.wp-nav').getByRole('button',{name:title,exact:true}).click();
    await expect(page.locator('.of-topbar h1')).toHaveText(title);
    await expect(page.getByRole('navigation',{name:'工作区'})).toHaveCount(1);
  }
});
