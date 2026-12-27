import { expect, test } from '@playwright/test';
import { loginForBrowser } from './office-helpers';

test('侧栏中的 LycheeRAG 同源加载，旧浏览器发送和重开会话都能显示 Markdown', async ({page,request}) => {
  test.setTimeout(60000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const errors: string[] = [];
  page.on('pageerror', err => errors.push(err.message));
  // Reproduce the Chrome 86 iframe even when the test runs on modern Chromium.
  await page.addInitScript(() => {
    if (location.pathname === '/api/v1/lychee/ui') Reflect.deleteProperty(Object, 'hasOwn');
  });
  const base = '/api/v1/lychee';
  const me = await (await request.get('/api/v1/auth/me')).json();
  const projects = await (await request.get(base+'/projects')).json();
  const project = projects.data.projects[0];
  const name = '资料库研究-' + Date.now();
  const creation = await request.post(base+'/projects/'+project.id+'/sessions', {
    headers: { Origin: 'http://127.0.0.1:18001', 'X-CSRF-Token': me.csrf_token, 'Idempotency-Key': crypto.randomUUID() },
    data: { request_id: crypto.randomUUID(), title: name },
  });
  expect(creation.status()).toBe(201);
  const sid = (await creation.json()).data.id;
  await page.route('**/api/v1/lychee/models', route => route.fulfill({json:{
    ok:true,data:{default_model_id:'default',models:[
      {id:'default',name:'glm-5.3-flash',model:'glm-5.3-flash',available:true},
    ]},
  }}));
  await page.goto('/');
  await expect(page.locator('.wp-nav > button').filter({hasText:'LycheeRAG'})).toBeVisible();
  await expect(page.getByRole('button',{name:'更多',exact:true})).toHaveAttribute('aria-expanded','false');
  const stream = page.waitForResponse(r=>r.url().includes('/events/stream?'));
  await page.getByRole('button',{name:'LycheeRAG',exact:true}).click();
  await expect(page).toHaveURL(/#lychee$/);
  await expect(page.getByRole('button',{name:'收起导航'})).toBeVisible();
  await expect(page.getByRole('button',{name:'新聊天',exact:true}).first()).toBeVisible();
  const frame = page.frameLocator('iframe[title=LycheeRAG]');
  await expect(frame.getByLabel('研究问题',{exact:true})).toBeVisible();
  await expect(frame.getByText('glm-5.3-flash · 已连接')).toBeVisible();
  const tree = frame.locator('#files-sessions-panel .file-tree');
  await expect(tree.getByText('lychee-corpus/', {exact:true})).toBeVisible();
  await expect(tree.getByText('hi.md', {exact:true})).toBeVisible();
  await tree.getByText('llm/', {exact:true}).click();
  await expect(tree.getByText('attention.md', {exact:true})).toBeVisible();
  const tab = frame.getByRole('tab',{name:'会话'});
  await expect(tab).toBeInViewport();
  await page.setViewportSize({width:1440,height:900});
  await frame.getByLabel('隐藏智能体活动面板',{exact:true}).click();
  await frame.getByLabel('显示智能体活动面板',{exact:true}).click();
  await page.setViewportSize({width:1280,height:800});
  await expect(tab).toBeInViewport();
  await frame.getByLabel('显示智能体活动面板',{exact:true}).click();
  await frame.getByLabel('关闭智能体活动面板',{exact:true}).click();
  await expect(tab).toBeInViewport();
  await page.setViewportSize({width:1024,height:768});
  await frame.getByLabel('显示文件与会话面板',{exact:true}).click();
  await expect(tab).toBeInViewport();
  await frame.getByLabel('关闭文件与会话面板',{exact:true}).click();
  await page.setViewportSize({width:1365,height:1000});
  await expect(tab).toBeInViewport();
  const response = await stream;
  expect(response.status()).toBe(200);
  expect(new URL(response.url()).origin).toBe(new URL(page.url()).origin);
  await page.reload();
  await expect(frame.getByLabel('研究问题',{exact:true})).toBeVisible();
  const selected = page.waitForResponse(r=>r.url().endsWith(base+'/sessions/'+sid));
  await frame.getByRole('tab',{name:'会话'}).click();
  await frame.getByText(name,{exact:true}).click();
  expect((await selected).status()).toBe(200);
  await expect(frame.locator('.session-title')).toHaveText(name);
  const question = frame.getByLabel('研究问题',{exact:true});
  const message = frame.locator('.persisted-message.user strong').filter({hasText:/^注意力机制$/});
  const sent = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith(base+'/sessions/'+sid+'/messages'));
  await question.fill('请解释 **注意力机制**。');
  await question.press('Enter');
  expect((await sent).status()).toBe(202);
  await expect(message).toBeVisible();
  await expect(question).toBeVisible();
  await page.reload();
  await frame.getByRole('tab',{name:'会话'}).click();
  await frame.getByText(name,{exact:true}).click();
  await expect(message).toBeVisible();
  await expect(question).toBeVisible();
  await expect(page.getByRole('button',{name:'收起导航'})).toBeVisible();
  await page.getByRole('button',{name:'新聊天',exact:true}).first().click();
  await expect(page.locator('iframe[title=LycheeRAG]')).toHaveCount(0);
  await expect(page.getByText(name,{exact:true})).toHaveCount(0);
  expect((await request.get('/api/v1/conversations')).status()).toBe(200);
  expect(errors).toEqual([]);
});

test('已打开的文件树在同一资料源更新后同步根目录名称', async ({page,request}) => {
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  let legacy = true;
  await page.route('**/api/v1/lychee/projects/*/sources', async route => {
    if (!legacy) return route.continue();
    const response = await route.fetch();
    const json = await response.json();
    Object.assign(json.data.sources[0], {display_name:'llm',root_name:'llm',scan_generation:0});
    await route.fulfill({response,json});
  });
  await page.route('**/api/v1/lychee/sources/*/index-status', async route => {
    if (!legacy) return route.continue();
    const response = await route.fetch();
    const json = await response.json();
    json.data.scan.generation = 0;
    await route.fulfill({response,json});
  });
  await page.goto('/#lychee');
  const frame = page.frameLocator('iframe[title=LycheeRAG]');
  const tree = frame.locator('#files-sessions-panel .file-tree');
  const root = tree.locator('.tree-root .tree-name');
  await expect(root).toHaveText('llm/', {timeout:15000});
  const question = frame.getByLabel('研究问题',{exact:true});
  await question.fill('保留未发送的问题');
  legacy = false;
  await expect(root).toHaveText('lychee-corpus/', {timeout:10000});
  await expect(tree.getByText('llm/',{exact:true})).toHaveCount(1);
  await expect(tree.getByText('hi.md',{exact:true})).toBeVisible();
  await expect(question).toHaveValue('保留未发送的问题');
});
