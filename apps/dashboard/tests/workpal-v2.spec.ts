import {expect,test} from '@playwright/test';
import {loginForBrowser} from './office-helpers';

test('最近会话的本轮 Skill、行间记录和代码块在刷新后仍然对应',async({page,request})=>{
  test.setTimeout(60000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  const input=page.getByRole('textbox',{name:'任务要求'});
  await expect(input).toHaveAttribute('placeholder','询问 WorkPAL');
  await page.getByRole('button',{name:'添加文件或 Skill'}).click();
  await page.getByRole('button',{name:'选择 Skill',exact:true}).click();
  await page.getByRole('searchbox',{name:'搜索 Skill'}).fill('材料完整性');
  await page.getByRole('button',{name:'材料完整性检查',exact:true}).click();
  await input.fill('第一轮\n\n```js\n1 + 2\n```');
  await expect(input).toHaveAttribute('placeholder','');
  await input.press('Control+Enter');
  await expect(page.getByRole('button',{name:'复制代码'})).toBeVisible({timeout:20000});
  await input.fill('第二轮');
  await page.getByRole('button',{name:'发送消息'}).click();
  await expect(page.locator('article.assistant')).toHaveCount(2,{timeout:20000});
  await page.reload();
  await expect(page.locator('article.user + article.assistant + .wp-turn-finished')).toHaveCount(2,{timeout:20000});
  await expect(page.locator('.wp-used-skill')).toHaveCount(1, {timeout: 20000});
  await page.locator('.wp-progress').first().click();
  await expect(page.locator('.wp-steps')).toContainText('材料完整性检查');
  await expect(page.locator('.wp-code header')).toContainText('js');
  const row=page.locator('.wp-recent-row.active');
  await row.hover();
  await row.getByRole('button',{name:/更多操作/}).click();
  await page.getByRole('button',{name:'重命名',exact:true}).click();
  const save=page.getByRole('button',{name:'保存',exact:true});
  await page.getByLabel('对话名称').fill('  ');
  await expect(save).toBeDisabled();
  await page.getByLabel('对话名称').fill('临时验收会话');
  let release!:()=>void;
  const hold=new Promise<void>(resolve=>{release=resolve;});
  await page.route('**/api/v1/conversations/*',async route=>{
    await hold;
    await route.fulfill({status:503,json:{error:{message:'请重试保存'}}});
  },{times:1});
  try {
    await save.click();
    await expect(page.getByRole('button',{name:'正在保存…'})).toBeDisabled();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toBeVisible();
  } finally { release(); }
  await expect(page.getByRole('dialog').getByRole('alert')).toHaveText('请重试保存');
  await expect(page.getByLabel('对话名称')).toHaveValue('临时验收会话');
  await save.click();
  await expect(page.locator('.of-topbar h1')).toHaveText('临时验收会话');
  await row.hover();
  await row.getByRole('button',{name:/更多操作/}).click();
  await page.getByRole('button',{name:'删除对话',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'删除对话',exact:true}).click();
  await expect(page.locator('.wp-home')).toBeVisible();
  await expect(page.locator('.wp-recent-title').filter({hasText:'临时验收会话'})).toHaveCount(0);
});

test('加号支持搜索和多选工具，选择仅对本轮生效', async ({page, request}) => {
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  await page.getByRole('button', {name: /添加文件或 Skill/}).click();
  await page.getByRole('button', {name: '选择工具', exact: true}).click();
  const picker = page.getByRole('dialog', {name: '选择本轮工具'});
  await picker.getByRole('searchbox').fill('计算');
  for (const name of ['数值与统计计算', '日期计算']) {
    const choice = picker.getByRole('button', {name, exact: true});
    await choice.click();
    await expect(choice).toHaveAttribute('aria-pressed', 'true');
  }
  await picker.getByRole('button', {name: '完成选择'}).click();
  await page.getByRole('button', {name: '移除工具 日期计算'}).click();
  await page.getByRole('textbox', {name: '任务要求'}).fill('核算本轮记录');
  const sent = page.waitForRequest(r => r.method() === 'POST' && r.url().endsWith('/messages'));
  await page.getByRole('button', {name: '发送消息'}).click();
  expect((await sent).postDataJSON().tool_ids).toEqual(['calculate']);
  await expect(page.locator('article.assistant')).toHaveCount(1, {timeout: 20000});
  await page.reload();
  await expect(page.locator('article.user')).toContainText('数值与统计计算');
  await expect(page.getByRole('button', {name: '移除工具 数值与统计计算'})).toHaveCount(0);
});

test('窄屏工具选择完整可见，搜索回车不发送，切回桌面保留侧栏偏好',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  const field=page.getByRole('textbox',{name:'任务要求'});
  const sidebar=page.locator('.of-sidebar');
  await expect(sidebar).toBeVisible();
  await page.setViewportSize({width:320,height:568});
  await expect(sidebar).toBeHidden();
  await page.getByRole('button',{name:'润色文字'}).click();
  await expect(field).toBeFocused();
  await expect(field).toHaveValue(/保留原意/);
  await field.fill('保留草稿');
  await page.locator('.wp-add').click();
  await page.getByRole('button',{name:'选择工具',exact:true}).click();
  const picker=page.getByRole('dialog',{name:'选择本轮工具'});
  const finish=picker.getByRole('button',{name:'完成选择'});
  await expect(finish).toBeVisible();
  const rect=await finish.boundingBox();
  expect(rect!.y+rect!.height).toBeLessThanOrEqual(568);
  await picker.getByRole('searchbox').fill('日期');
  await picker.getByRole('searchbox').press('Enter');
  await finish.click();
  await expect(field).toHaveValue('保留草稿');
  await expect(page.locator('.wp-home')).toBeVisible();
  await page.setViewportSize({width:1280,height:800});
  await expect(sidebar).toBeVisible();
});

test('批量上传部分失败后保留成功文件，可粘贴补充附件和仅发送附件',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  let attempt=0;
  await page.route('**/api/v1/files',route=>{
    if(route.request().method()==='POST' && ++attempt===2)
      return route.fulfill({status:422,json:{error:{message:'附件读取失败'}}});
    return route.continue();
  });
  await page.locator('.wp-composer input[type=file]').setInputFiles(['甲.txt','乙.txt'].map(name=>
    ({name,mimeType:'text/plain',buffer:Buffer.from('附件内容')})));
  await expect(page.getByRole('alert')).toContainText('附件读取失败');
  const chips=page.locator('.wp-chips');
  await expect(chips).toContainText('甲.txt');
  await expect(chips).not.toContainText('乙.txt');
  const field=page.getByRole('textbox',{name:'任务要求'});
  await field.focus();
  await field.evaluate(el=>{
    const data=new DataTransfer();
    data.items.add(new File(['补充内容'],'补充.txt',{type:'text/plain'}));
    el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}));
  });
  await expect(chips).toContainText('补充.txt');
  await expect(field).toBeFocused();
  await expect(page.getByRole('alert')).toHaveCount(0);
  const sent=page.waitForRequest(r=>r.method()==='POST'&&r.url().endsWith('/messages'));
  await field.press('Enter');
  expect((await sent).postDataJSON().attachment_ids).toHaveLength(2);
  await expect(page.locator('article.user')).toContainText('补充.txt');
  await expect(page.locator('.wp-turn-finished')).toHaveCount(1,{timeout:20000});
});

test('工具拖入文件时拦截不匹配的格式，正确格式可继续设置',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#tools/clean_table');
  let uploads=0;
  page.on('request',r=>{if(r.method()==='POST'&&r.url().endsWith('/files'))uploads++;});
  const form=page.locator('.of-tool-form');
  const drop=(name:string)=>form.locator('.wp-drop-area').evaluate((el,filename)=>{
    const data=new DataTransfer();
    data.items.add(new File(['名称,数量\n甲,1\n'],filename,{type:'text/csv'}));
    el.dispatchEvent(new DragEvent('drop',{dataTransfer:data,bubbles:true,cancelable:true}));
  },name);
  await drop('记录.txt');
  await expect(page.getByRole('alert')).toContainText('格式不匹配');
  expect(uploads).toBe(0);
  await drop('记录.csv');
  await expect(form.locator('option:checked')).toContainText('记录.csv');
  expect(uploads).toBe(1);
  await form.getByRole('button',{name:'下一步'}).click();
  await expect(form.getByRole('button',{name:'开始处理'})).toBeVisible();
});

test('工具页启停入口和返回同排，恢复工具后保留原有输入',async({page,request})=>{
  await page.setViewportSize({width:320,height:568});
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/#tools/calculate');
  const back=page.getByRole('button',{name:'返回工具中心'});
  const disable=page.getByRole('button',{name:'停用工具'});
  const field=page.getByLabel('计算表达式');
  await field.fill('3+5');
  const [a,b]=await Promise.all([back.boundingBox(),disable.boundingBox()]);
  expect(Math.abs(a!.y-b!.y)).toBeLessThan(6);
  await disable.click();
  await page.getByRole('button',{name:'启用工具'}).click();
  await expect(disable).toBeEnabled();
  await expect(field).toHaveValue('3+5');
});

test('切到新聊天立即解除旧请求的等待状态，迟到的失败不影响新草稿',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  const field=page.getByRole('textbox',{name:'任务要求'});
  await field.fill('切换前的会话');
  await field.press('Enter');
  await expect(page.locator('.wp-turn-finished')).toHaveCount(1,{timeout:20000});
  const chat=page.locator('.wp-recent-row.active .wp-recent-title');
  let release!:()=>void;
  const hold=new Promise<void>(resolve=>{release=resolve;});
  const pattern='**/conversations/*/messages';
  await page.route(pattern,async route=>{
    await hold;
    await route.fulfill({status:410,json:{error:{message:'旧会话不可用'}}});
  });
  const pending=page.waitForRequest(pattern);
  await chat.click();
  await pending;
  try {
    await page.getByRole('button',{name:'新聊天',exact:true}).click();
    await expect(field).toBeEnabled();
    await field.fill('下一轮草稿');
  } finally { release(); }
  await page.unrouteAll({behavior:'wait'});
  await expect(page.locator('.wp-home')).toBeVisible();
  await expect(field).toHaveValue('下一轮草稿');
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('成员搜索、停用、启用、重置及强制修改密码后重新登录',async({page,request,browser})=>{
  const username='qa-'+Date.now();
  const member=await browser.newPage();
  const button=(name:string)=>member.getByRole('button',{name,exact:true});
  try {
    await member.goto('/');
    await button('立即注册').click();
    await member.getByLabel('用户名',{exact:true}).fill(username);
    await member.getByLabel('显示名称').fill('新成员');
    const password=member.getByLabel('密码',{exact:true});
    await password.fill('initial-test-password');
    await button('显示密码').click();
    await expect(password).toHaveAttribute('type','text');
    await button('隐藏密码').click();
    await button('注册并登录').click();
    await expect(member.locator('.wp-home')).toBeVisible();
    await member.locator('.wp-profile').click();
    await button('退出登录').click();
    await expect(button('登录')).toBeVisible();
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.goto('/#admin');
    const search=page.getByRole('searchbox',{name:'搜索成员'});
    await search.fill('browser-admin');
    await expect(page.getByRole('button',{name:'修改密码'})).toBeVisible();
    await search.fill(username);
    const row=page.locator('.wp-members li');
    await expect(row).toHaveCount(1);
    await row.getByRole('button',{name:'停用'}).click();
    await expect(row).toContainText('已停用');
    await row.getByRole('button',{name:'启用'}).click();
    await expect(row).toContainText('正常');
    await row.getByRole('button',{name:'重置密码'}).click();
    await page.getByLabel('临时密码').fill('temporary-test-pw');
    await page.getByRole('button',{name:'确认重置'}).click();
    await expect(row).toContainText('待修改密码');
    const login=async(pw:string)=>{
      await member.getByLabel('用户名',{exact:true}).fill(username);
      await password.fill(pw);
      await button('登录').click();
    };
    await login('temporary-test-pw');
    await member.getByLabel('当前密码').fill('temporary-test-pw');
    await member.getByLabel('新密码',{exact:true}).fill('new-test-password');
    await member.getByLabel('确认新密码').fill('new-test-password');
    await button('修改并重新登录').click();
    await expect(button('登录')).toBeVisible();
    await login('new-test-password');
    await expect(member.locator('.wp-home h1')).toContainText('新成员');
  } finally {await member.close();}
});

for(const [width,height] of [[320,568],[844,390],[1365,768]]){
  test('大量附件默认折叠、独立滚动、移除和刷新后回看 '+width,async({page,request})=>{
    test.setTimeout(90000);
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.setViewportSize({width,height});
    await page.goto('/');
    const field=page.getByRole('textbox',{name:'任务要求'});
    const composer=page.locator('.wp-composer');
    const send=page.getByRole('button',{name:'发送消息'});
    const names=Array.from({length:24},(_,i)=>('附件测试'.repeat(8)+'-'+i+'.txt'));
    const batch=names.map(name=>({name,mimeType:'text/plain',buffer:Buffer.from('示例数据')}));
    for(let turn=1;turn<=2;turn++){
      await field.fill('保留这一轮的草稿 '+turn);
      await composer.locator('input[type=file]').setInputFiles(batch);
      const toggle=composer.locator('.wp-files-toggle');
      await expect(toggle).toContainText('24 个文件',{timeout:30000});
      await expect(toggle).toHaveAttribute('aria-expanded','false');
      await expect(field).toBeInViewport({ratio:1});
      await expect(send).toBeInViewport({ratio:1});
      await toggle.click();
      const list=composer.locator('.wp-attached');
      await expect(list.locator('button')).toHaveCount(24);
      expect(await list.evaluate(el=>el.scrollHeight>el.clientHeight)).toBeTruthy();
      await list.locator('button').last().scrollIntoViewIfNeeded();
      expect(await list.evaluate(el=>el.scrollTop)).toBeGreaterThan(0);
      await expect(field).toBeInViewport({ratio:1});
      await expect(send).toBeInViewport({ratio:1});
      await list.locator('button').last().click();
      await expect(toggle).toContainText('23 个文件');
      await toggle.click();
      await expect(field).toHaveValue('保留这一轮的草稿 '+turn);
      const sent=page.waitForRequest(r=>r.method()==='POST'&&r.url().endsWith('/messages'));
      await send.click();
      expect((await sent).postDataJSON().attachment_ids).toHaveLength(23);
      await expect(page.locator('.wp-turn-finished')).toHaveCount(turn,{timeout:20000});
      await expect(toggle).toHaveCount(0);
    }
    await page.reload();
    const last=page.locator('article.user').last();
    await expect(last.locator('.wp-files-toggle')).toHaveAttribute('aria-expanded','false');
    await last.locator('.wp-files-toggle').click();
    await expect(last.locator('.of-file')).toHaveCount(23);
    await last.locator('.of-file').last().scrollIntoViewIfNeeded();
    await expect(field).toBeInViewport({ratio:1});
    await expect(send).toBeInViewport({ratio:1});
  });
}
