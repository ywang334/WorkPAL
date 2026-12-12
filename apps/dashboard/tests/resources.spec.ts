import {test,expect,type APIRequestContext} from '@playwright/test';
import {randomUUID} from 'node:crypto';
import {loginForBrowser} from './office-helpers';

async function write(request: APIRequestContext, method: string, path: string, data?: unknown) {
  const auth=await (await request.get('/api/v1/auth/me')).json();
  return request.fetch('/api/v1'+path,{method,data,headers:{Origin:'http://127.0.0.1:18001','X-CSRF-Token':auth.csrf_token,'Idempotency-Key':randomUUID()}});
}

test('用公开 Skill 创建智能体、发布、使用、归档和删除，保留个人会话及下载',async({page,request,browser})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  test.setTimeout(90000);
  const member=await browser.newContext({baseURL:'http://127.0.0.1:18001'});
  const credentials={username:'member-'+Date.now(),password:'resource-member-password'};
  expect((await write(member.request,'POST','/auth/register',{...credentials,display_name:'验收成员'})).status()).toBe(201);
  expect((await write(member.request,'POST','/auth/login',credentials)).status()).toBe(200);
  const name='材料整理-'+Date.now(), button=(name:string)=>page.getByRole('button',{name,exact:true});
  const next=()=>button('下一步').click();
  let skillId='',agentId='';
  try{
    await page.goto('/#skills'); await button('创建 Skill').click();
    await next();
    await expect(page.getByLabel('名称',{exact:true})).toBeFocused();
    await page.getByLabel('名称',{exact:true}).fill(name);
    await page.getByLabel('用途',{exact:true}).fill('导出材料');
    await next(); await page.getByLabel('执行步骤',{exact:true}).fill('整理用户提交的材料并导出文本。');
    await next(); await button('选择工具').click();
    await page.getByLabel('搜索搭配工具').fill('导出文本');
    await page.getByRole('checkbox',{name:/导出文本/}).check();
    await page.getByRole('button',{name:/确认选择/}).click(); await next();
    await page.getByLabel('可见范围').selectOption('public');
    await button('保存并发布').click();
    const profile=page.locator('.lib-profile');
    await expect(profile.getByRole('heading',{name,exact:true})).toBeVisible();
    skillId=page.url().split('/').pop()!;
    expect((await member.request.get('/api/v1/skills/'+skillId)).status()).toBe(200);
    await button('用此 Skill 创建智能体').click();
    await expect(page.getByLabel('名称',{exact:true})).toHaveValue(name+'助手');
    await next(); await next(); await expect(page.getByLabel('绑定的 Skill')).toContainText(name);
    await next(); await page.getByLabel('可见范围').selectOption('public'); await button('保存并发布').click();
    await expect(profile.getByRole('heading',{name:name+'助手',exact:true})).toBeVisible();
    const agentUrl=page.url();agentId=agentUrl.split('/').pop()!;
    expect((await member.request.get('/api/v1/agents/'+agentId)).status()).toBe(200);
    await button('编辑草稿').click(); await next(); await next(); await next();
    await page.getByLabel('可见范围').selectOption('private'); await button('保存草稿').click();
    await expect(profile).toContainText('仅自己可见',{timeout:20000});expect((await member.request.get('/api/v1/agents/'+agentId)).status()).toBe(404);
    await button('设为公共').click();await expect(profile).toContainText('公共');
    await button('开始对话').click();
    const prompt='生成文字结果 '+Date.now();
    await page.getByRole('textbox',{name:'任务要求'}).fill(prompt);await button('发送消息').click();
    await expect(page.locator('article.assistant .of-file')).toBeVisible({timeout:20000});
    const chatUrl=page.url();
    await page.goto(agentUrl); await button('归档资源').click();await expect(profile).toContainText('已归档');
    expect((await member.request.get('/api/v1/agents/'+agentId)).status()).toBe(404);
    await button('恢复资源').click();await expect(button('归档资源')).toBeVisible();
    await button('删除资源').click();await button('确认删除').click();await expect(profile).toHaveCount(0,{timeout:20000});
    await page.locator('.wp-recent-title').filter({hasText:prompt}).click();await expect(page).toHaveURL(chatUrl);await page.reload();
    await expect(page.locator('article.assistant .of-file')).toBeVisible();await expect(page.getByRole('textbox',{name:'任务要求'})).toBeDisabled();
    await page.goto('/#skills/'+skillId);await button('删除资源').click();await button('确认删除').click();
    await expect(profile).toHaveCount(0,{timeout:20000});expect((await member.request.get('/api/v1/skills/'+skillId)).status()).toBe(404);
  }finally{
    if(agentId)await write(request,'DELETE','/agents/'+agentId);
    if(skillId)await write(request,'DELETE','/skills/'+skillId);
    await member.close();
  }
});

for(const [width,height] of [[1440,900],[1024,600],[390,844],[320,568],[844,390]]){
  test(`中心、详情、分步编辑和能力选择 ${width}×${height}`,async({page,request},testInfo)=>{
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.setViewportSize({width,height});
    const button=(name:string)=>page.getByRole('button',{name,exact:true});
    const fits=async()=>expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    for(const [slug,name] of [['tools','工具中心'],['skills','Skill 中心'],['agents','智能体中心']]){
      await page.goto('/#'+slug);await expect(page.locator('.lib-title h2')).toHaveText(name);
      await expect(page.locator('.lib-grid')).not.toHaveCount(0);await fits();
      const search=page.getByRole('searchbox'),searchIcon=page.locator('.lib-search svg');
      const field=(await search.boundingBox())!,icon=(await searchIcon.boundingBox())!;
      expect(field.width).toBeGreaterThan(width<400?85:200);
      expect(Math.abs((field.y+field.height/2)-(icon.y+icon.height/2))).toBeLessThan(4);
      if(width===1440||width===390)await page.screenshot({path:testInfo.outputPath(slug+'.png')});
      await expect(page.locator('body')).not.toContainText(/我的任务|旧版接待|版本变更|更新说明/);
    }
    await button('查看详情').click();const profile=page.locator('.lib-profile');
    await expect(profile.getByRole('heading',{name:'通用助手'})).toBeVisible();
    await expect(page.locator('aside .lib-profile')).toHaveCount(0);
    await page.reload();await expect(profile).toBeVisible();await fits();
    if(width===1440||width===390)await page.screenshot({path:testInfo.outputPath('profile.png')});
    await button('返回智能体中心').click();await button('创建智能体').click();
    await page.getByLabel('名称',{exact:true}).fill('整理助手');await page.getByLabel('用途',{exact:true}).fill('整理办公材料');
    await button('下一步').click();await expect(page.getByLabel('名称',{exact:true})).toHaveCount(0);
    await page.getByLabel('工作要求').fill('核对输入');await button('上一步').click();
    await expect(page.getByLabel('名称',{exact:true})).toHaveValue('整理助手');
    await button('下一步').click();await expect(page.getByLabel('工作要求')).toHaveValue('核对输入');
    await button('下一步').click();await button('下一步').click();await expect(page.getByRole('alert')).toContainText('请至少选择一个');
    await button('选择 Skill').click();await page.getByLabel('搜索可选 Skill').fill('材料完整性');await page.getByRole('checkbox',{name:/材料完整性检查/}).check();
    await page.getByRole('button',{name:/确认选择/}).click();await expect(button('选择 Skill')).toBeFocused();
    await button('选择工具').click();await expect(page.getByRole('heading',{name:'选择工具'})).toBeFocused();
    const first=await page.locator('.of-picker-card strong').first().textContent();
    await button('下一页').click();await expect(page.locator('.of-picker-card strong').first()).not.toHaveText(first!);
    await fits();await button('取消选择').click();
    await button('下一步').click();await expect(page.getByRole('heading',{name:'检查与发布'})).toBeVisible();
    await fits();if(width===1440||width===390)await page.screenshot({path:testInfo.outputPath('review.png')});
  });
}
