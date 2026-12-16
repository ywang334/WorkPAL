import {test,expect} from '@playwright/test';
import {loginForBrowser} from './office-helpers';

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
