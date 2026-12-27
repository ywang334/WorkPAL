import {newRegistrationCode} from './office-helpers';
import {test,expect} from '@playwright/test';
import {loginForBrowser} from './office-helpers';

test('自行注册、进入聊天首页和退出',async({page})=>{
  await page.goto('/');
  await expect(page.getByRole('heading',{name:'欢迎回来'})).toBeVisible();
  await page.getByRole('button',{name:'立即注册'}).click();
  await page.getByLabel('用户名',{exact:true}).fill('member-'+Date.now());
  await page.getByLabel('显示名称').fill('测试成员');
  await page.getByLabel('注册码',{exact:true}).fill(await newRegistrationCode());
  await page.getByLabel('密码',{exact:true}).fill('member-test-password');
  await page.getByRole('button',{name:'注册并登录'}).click();
  await expect(page.locator('.wp-home h1')).toContainText('测试成员',{timeout:20000});
  await page.locator('.wp-profile').click();
  await expect(page.getByRole('button',{name:'管理中心',exact:true})).toHaveCount(0);
  await page.getByRole('button',{name:'退出登录'}).click();
  await expect(page.getByRole('heading',{name:'欢迎回来'})).toBeVisible();
});

test('旧收藏入口回到聊天首页，侧栏只保留最近会话与工作区入口',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  for(const hash of ['work','legacy','chat','tools','tools/calculate']){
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

test('更多菜单和对话框只展示当前可用的入口',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const catalog:string[]=[];
  page.on('request',r=>{ if(r.url().includes('/api/v1/tools')) catalog.push(r.url()); });
  await page.goto('/');
  await page.getByRole('button',{name:'更多',exact:true}).click();
  await expect(page.getByRole('button',{name:'工具中心'})).toHaveCount(0);
  await page.getByRole('button',{name:'添加文件或 Skill',exact:true}).click();
  await expect(page.locator('.wp-add-menu button')).toHaveText(['上传文件','选择 Skill']);
  expect(catalog).toEqual([]);
});

for (const width of [1365,390]) {
  test('侧栏直达 LycheeRAG，更多中进入智能体中心 '+width,async({page,request},info)=>{
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.setViewportSize({width,height:844});
    await page.goto('/');
    const nav=page.getByRole('navigation',{name:'工作区'});
    const open=async()=>{
      if(width<760)await page.getByRole('button',{name:'展开主侧栏'}).click();
      await expect(nav).toBeInViewport();
    };
    await open();
    await expect(nav.locator(':scope > button')).toHaveText(['新聊天','个人空间','Skill 中心','LycheeRAG','更多']);
    await expect(nav.getByText('智能体中心',{exact:true})).toHaveCount(0);
    const rag=nav.getByRole('button',{name:'LycheeRAG',exact:true});
    await expect(rag.locator('svg path')).toHaveAttribute('d',/.+/);
    await rag.click();
    await expect(page).toHaveURL(/#lychee$/);
    await expect(page.locator('iframe[title=LycheeRAG]')).toBeVisible();
    await open();
    await expect(rag).toHaveAttribute('aria-current','page');
    await nav.getByRole('button',{name:'更多'}).click();
    await expect(rag).toHaveCount(1);
    const agents=nav.locator('.wp-more').getByRole('button',{name:'智能体中心',exact:true});
    await agents.click();
    await expect(page.locator('.lib-title h2')).toHaveText('智能体中心');
    await page.reload();
    await open();
    await expect(agents).toHaveAttribute('aria-current','page');
    await expect(nav.locator('button[aria-current=page]')).toHaveCount(1);
    await nav.screenshot({path:info.outputPath('nav.png')});
  });
}

test('禁用资料库时隐藏入口，智能体中心仍然可用',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.route('**/api/v1/auth/me',async route=>{
    const response=await route.fetch();
    const json=await response.json();
    json.modules={lychee:false,monitor:false,tuning:false,st_code:false,engineering:false};
    await route.fulfill({response,json});
  });
  await page.goto('/#lychee');
  await expect(page).toHaveURL(/#home$/);
  await expect(page.getByRole('button',{name:'LycheeRAG'})).toHaveCount(0);
  await page.getByRole('button',{name:'更多',exact:true}).click();
  await expect(page.locator('.wp-more button')).toHaveText(['智能体中心']);
});
