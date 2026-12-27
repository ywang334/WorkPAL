import {newRegistrationCode} from './office-helpers';
import {test,expect,type APIRequestContext} from '@playwright/test';
import {randomUUID} from 'node:crypto';
import {loginForBrowser} from './office-helpers';

async function write(request: APIRequestContext, method: string, path: string, data?: unknown) {
  const auth=await (await request.get('/api/v1/auth/me')).json();
  return request.fetch('/api/v1'+path,{method,data,headers:{Origin:'http://127.0.0.1:18001','X-CSRF-Token':auth.csrf_token,'Idempotency-Key':randomUUID()}});
}

for (const width of [1440,390,320]) {
  test(`文档 Skill 只读详情与原文 ${width}`,async({page,request},testInfo)=>{
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.setViewportSize({width,height:width===1440?900:844});
    await page.goto('/#skills');
    const scope=page.getByLabel('资源范围');
    await scope.selectOption('builtin');
    const cards=page.locator('.lib-skill-card');
    await expect(cards).toHaveCount(6);
    await expect(cards.locator('strong')).toHaveText(['多文件批量处理','Skill 创建助手','Word 文档','Excel 表格','PowerPoint 演示文稿','PDF 文档']);
    await expect(page.getByRole('button',{name:/创建智能体/})).toHaveCount(0);
    await scope.selectOption('mine');
    await expect(cards.filter({hasText:'Anthropic'})).toHaveCount(0);
    await scope.selectOption('all');
    const search=page.getByRole('searchbox',{name:'搜索资源'});
    await search.fill('Anthropic');
    await expect(cards).toHaveCount(5);
    await expect(cards.filter({hasText:'多文件批量处理'})).toHaveCount(0);
    await search.fill('Qwen Code');
    await expect(cards).toHaveCount(1);
    await expect(cards).toContainText('多文件批量处理');
    await search.fill('batch-files');
    await expect(cards).toHaveCount(1);
    await expect(cards).toContainText('Qwen Code · WorkPAL 适配 · 只读');
    await cards.first().click();
    const batch=page.getByRole('article',{name:'Skill 详情'});
    await expect(batch).toContainText('多文件批量处理');
    await expect(batch).toContainText('Qwen Code · WorkPAL 适配 · 只读');
    await expect(batch).not.toContainText('Anthropic');
    await expect(batch.getByRole('button')).toHaveCount(1);
    await expect(batch.locator('summary')).toHaveText('查看 SKILL.md 原文');
    await batch.locator('summary').click();
    await expect(batch.locator('pre')).toContainText('name: batch-files');
    expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await batch.getByRole('button',{name:'返回 Skill 中心'}).click();
    await search.fill('pptx');
    await expect(cards).toHaveCount(1);
    await cards.first().click();
    const profile=page.getByRole('article',{name:'Skill 详情'});
    await expect(profile).toContainText('Anthropic · PPTX · 只读');
    await expect(profile.getByRole('button')).toHaveCount(1);
    await expect(profile.getByRole('textbox')).toHaveCount(0);
    await expect(profile.locator('pre')).toBeHidden();
    await page.screenshot({path:testInfo.outputPath('document.png')});
    await profile.locator('summary').click();
    await expect(profile.locator('pre')).toContainText('name: pptx');
    await expect(profile.locator('pre')).toBeVisible();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    expect(await profile.evaluate(e=>e.scrollWidth-e.clientWidth)).toBeLessThanOrEqual(1);
    await page.reload();await expect(profile).toContainText('使用示例');
    await expect(profile.getByRole('button')).toHaveCount(1);
    await profile.getByRole('button',{name:'返回 Skill 中心'}).click();
    await expect(cards.filter({hasText:'只读'})).toHaveCount(6);
  });
}

test('自建 Skill 可编辑，从智能体中心绑定、发布、使用和删除，保留个人会话及下载',async({page,request,browser})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  test.setTimeout(90000);
  const member=await browser.newContext({baseURL:'http://127.0.0.1:18001'});
  const credentials={username:'member-'+Date.now(),password:'resource-member-password'};
  expect((await write(member.request,'POST','/auth/register',{...credentials,registration_code:await newRegistrationCode(),display_name:'验收成员'})).status()).toBe(201);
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
    await next(); await expect(button('选择工具')).toHaveCount(0);
    await page.getByLabel('可见范围').selectOption('public');
    await button('保存并发布').click();
    const profile=page.locator('.lib-profile');
    await expect(profile.getByRole('heading',{name,exact:true})).toBeVisible();
    skillId=page.url().split('/').pop()!;
    expect((await member.request.get('/api/v1/skills/'+skillId)).status()).toBe(200);
    await expect(profile.getByRole('button',{name:/创建智能体/})).toHaveCount(0);
    await button('编辑草稿').click();
    await page.getByLabel('用途',{exact:true}).fill('整理材料并导出');
    await next();await next();await button('保存并发布').click();
    await expect(profile).toContainText('整理材料并导出');
    await page.goto('/#agents');await button('创建智能体').click();
    await page.getByLabel('名称',{exact:true}).fill(name+'助手');
    await page.getByLabel('用途',{exact:true}).fill('导出材料');
    await next(); await next();await button('选择 Skill').click();
    await page.getByLabel('搜索可选 Skill').fill(name);
    await page.getByRole('checkbox',{name:new RegExp(name)}).check();
    await page.getByRole('button',{name:/确认选择/}).click();
    await expect(page.getByLabel('绑定的 Skill')).toContainText(name);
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
    for(const [slug,name] of [['skills','Skill 中心'],['agents','智能体中心']]){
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
    await button('下一步').click();await button('下一步').click();await expect(page.locator('.lib-review-list')).toContainText('无');await button('上一步').click();
    await button('选择 Skill').click();await page.getByLabel('搜索可选 Skill').fill('xlsx');await page.getByRole('checkbox',{name:/Excel 表格/}).check();
    await page.getByRole('button',{name:/确认选择/}).click();await expect(button('选择 Skill')).toBeFocused();
    await button('下一步').click();await expect(page.getByRole('heading',{name:'检查与发布'})).toBeVisible();
    await fits();if(width===1440||width===390)await page.screenshot({path:testInfo.outputPath('review.png')});
  });
}

test('仅填写工作要求也能发布智能体',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const name='简洁回复-'+Date.now();
  const button=(name:string)=>page.getByRole('button',{name,exact:true});
  await page.goto('/#agents');
  await button('创建智能体').click();
  await page.getByLabel('名称',{exact:true}).fill(name);
  await page.getByLabel('用途',{exact:true}).fill('摘要');
  await button('下一步').click();
  await page.getByLabel('工作要求').fill('用一句话概括。');
  await button('下一步').click();
  await button('下一步').click();
  await button('保存并发布').click();
  await expect(page.locator('.lib-profile').getByRole('heading',{name,exact:true})).toBeVisible();
  const path='/agents/'+page.url().split('/').pop();
  try {
    const agent=await (await request.get('/api/v1'+path)).json();
    expect(agent.content.skills).toEqual([]);
    expect(agent.content.instructions).toBe('用一句话概括。');
  } finally {
    await write(request,'DELETE',path);
  }
});

test('聊天框选择多文件批量处理并回看本轮 Skill',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  await page.getByRole('button',{name:'添加文件或 Skill'}).click();
  await page.getByRole('button',{name:'选择 Skill',exact:true}).click();
  await page.getByRole('searchbox',{name:'搜索 Skill'}).fill('批量');
  await page.getByRole('button',{name:'多文件批量处理',exact:true}).click();
  await page.getByRole('textbox',{name:'任务要求'}).fill('逐份核查附件中的关键字段');
  await page.getByRole('button',{name:'发送消息'}).click();
  await expect(page.locator('.wp-turn-finished')).toHaveCount(1);
  await page.reload();
  await page.locator('.wp-progress').first().click();
  await expect(page.locator('.wp-used-skill')).toContainText('多文件批量处理');
  await expect(page.locator('.wp-steps')).toContainText('已加载技能 · 多文件批量处理');
});
