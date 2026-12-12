import {expect, test} from '@playwright/test';
import {randomUUID} from 'node:crypto';
import {loginForBrowser} from './office-helpers';

test('重命名保留当前阶段，删除需明确确认', async ({page, request}) => {
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const auth = await (await request.get('/api/v1/auth/me')).json();
  const original = '浏览器项目 ' + randomUUID();
  const renamed = '重命名 / 浏览器项目';
  const response = await request.post('/api/v1/requirements/tasks', {
    data: {schema_version: '1.0', module_name: original, project: original},
    headers: {
      Origin: 'http://127.0.0.1:18001',
      'X-CSRF-Token': auth.csrf_token,
      'Idempotency-Key': randomUUID(),
    },
  });
  expect(response.status()).toBe(201);
  await page.goto('/#pipeline/' + encodeURIComponent(original) + '/strategy');

  const originalActions = page.getByRole('button', {name: '更多操作：' + original});
  const originalMenu = page.getByRole('menu', {name: original});
  await originalActions.press('ArrowDown');
  await expect(originalActions).toHaveAttribute('aria-expanded', 'true');
  await expect(originalMenu.getByRole('menuitem', {name: '重命名'})).toBeFocused();
  await page.keyboard.press('ArrowDown');
  await expect(originalMenu.getByRole('menuitem', {name: '删除'})).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(originalMenu).toBeHidden();
  await expect(originalActions).toBeFocused();

  await originalActions.click();
  await page.getByRole('heading', {name: original, exact: true}).click();
  await expect(originalMenu).toBeHidden();
  await originalActions.click();
  await originalMenu.getByRole('menuitem', {name: '重命名'}).click();
  const renameDialog = page.getByRole('dialog', {name: '重命名项目'});
  const name = renameDialog.getByRole('textbox', {name: '项目名称'});
  await expect(name).toHaveValue(original);
  await expect(renameDialog.getByRole('button', {name: '保存'})).toBeDisabled();
  await name.fill('  ' + renamed + '  ');
  await renameDialog.getByRole('button', {name: '保存'}).click();
  const projectHeading = page.getByRole('heading', {name: renamed, exact: true});
  await expect(projectHeading).toBeVisible();
  await expect(page).toHaveURL('#pipeline/' + encodeURIComponent(renamed) + '/strategy');
  await page.reload();
  await expect(projectHeading).toBeVisible();

  let deleteRequests = 0;
  page.on('request', req => {
    if (req.method() === 'DELETE' && req.url().includes('/api/v1/pipeline/projects/')) {
      deleteRequests++;
    }
  });
  await page.setViewportSize({width: 640, height: 740});
  const actions = page.getByRole('button', {name: '更多操作：' + renamed});
  const menu = page.getByRole('menu', {name: renamed});
  await actions.click();
  await expect(menu).toBeInViewport({ratio: 1});
  const remove = menu.getByRole('menuitem', {name: '删除'});
  await remove.click();
  const deleteDialog = page.getByRole('alertdialog', {name: '删除项目'});
  await expect(deleteDialog).toContainText(renamed);
  const cancel = deleteDialog.getByRole('button', {name: '取消'});
  await expect(cancel).toBeFocused();
  await cancel.press('Enter');
  await expect(deleteDialog).toBeHidden();
  await expect(projectHeading).toBeVisible();
  await expect(actions).toBeFocused();
  expect(deleteRequests).toBe(0);

  await actions.click();
  await remove.click();
  await deleteDialog.getByRole('button', {name: '确认删除'}).click();
  await expect(actions).toHaveCount(0);
  expect(deleteRequests).toBe(1);
  await page.reload();
  await expect(page.getByText('还没有项目')).toBeVisible();
});

test('结果待确认的策略执行可以确认终止，未确认停止时可重试', async ({page, request}) => {
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const now = new Date().toISOString();
  const task = {name: '终止待确认执行', stage: 'strategy', task_id: 'blocked-task', current_run_id: 'blocked-run', updated_at: now};
  const run = {
    run_id: task.current_run_id, stage: 'design', status: 'interrupted', created_at: now, updated_at: now,
    recoverable: true, cancel_requested: false, error_code: 'RESULT_UNKNOWN', steps: [], events: [],
  };
  let requests = 0;
  await page.route('**/api/v1/pipeline/tasks', route => route.fulfill({json: {items: [{...task, current_run_status: run.status}]}}));
  await page.route('**/api/v1/strategy/runs/blocked-run', route => route.fulfill({json: run}));
  await page.route('**/api/v1/strategy/runs/blocked-run/cancel', route => {
    expect(route.request().method()).toBe('POST');
    requests++;
    run.cancel_requested = true;
    run.error_code = requests === 1 ? 'CANCEL_UNCONFIRMED' : '';
    run.status = requests === 1 ? 'interrupted' : 'cancelled';
    return route.fulfill({json: run});
  });
  await page.goto('/#pipeline/' + encodeURIComponent(task.name) + '/strategy');

  const feed = page.getByRole('region', {name: '智能体执行过程'});
  await expect(feed.locator('[aria-current="step"]')).toContainText('待确认');
  await expect(feed.locator('.ap-progress-running .ap-milestone-marker')).toHaveCount(0);
  await feed.getByRole('button', {name: '终止', exact: true}).click();
  expect(requests).toBe(0);
  await feed.getByRole('button', {name: '确认终止'}).click();
  await expect(feed.getByRole('button', {name: /继续/})).toHaveCount(0);
  await feed.getByRole('button', {name: '重试终止'}).click();
  expect(requests).toBe(1);
  await feed.getByRole('button', {name: '确认终止'}).click();
  await expect(feed.getByText('已取消', {exact: true})).toBeVisible();
  await expect(feed.getByRole('button', {name: /终止/})).toHaveCount(0);
  expect(requests).toBe(2);
});

test('策略执行从暂停时的累计用时继续计时', async ({page, request}) => {
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const pausedAt = Date.now();
  const task = {name: '策略续跑计时', stage: 'strategy', task_id: 'timed-task', current_run_id: 'timed-run',
    updated_at: new Date(pausedAt).toISOString()};
  const run = {
    run_id: task.current_run_id, stage: 'design', status: 'interrupted', error_code: 'PAUSED',
    created_at: new Date(pausedAt - 88 * 60_000).toISOString(), updated_at: task.updated_at,
    elapsed_seconds: 1270, recoverable: true, cancel_requested: false, steps: [], events: [],
  };
  await page.route('**/api/v1/pipeline/tasks', route => route.fulfill({json: {items: [{...task, current_run_status: run.status}]}}));
  await page.route('**/api/v1/strategy/runs/timed-run', route => route.fulfill({json: run}));
  await page.route('**/api/v1/strategy/runs/timed-run/recover', route => {
    run.status = 'running';
    run.error_code = '';
    run.updated_at = new Date().toISOString();
    return route.fulfill({json: run});
  });
  await page.goto('/#pipeline/' + encodeURIComponent(task.name) + '/strategy');
  const feed = page.getByRole('region', {name: '智能体执行过程'});
  const elapsed = feed.locator('.ap-feed-meta');
  await expect(elapsed).toHaveText('用时 21 分 10 秒');
  await page.reload();
  await expect(elapsed).toHaveText('用时 21 分 10 秒');
  await feed.getByRole('button', {name: /继续/}).click();
  await expect(elapsed).toHaveText(/^用时 21 分 1[1-9] 秒$/);
});

const phaseChanges = [
  {stage: 'requirements', prepare: 'plan', review: 'audit', repair: 'revision', count: 4, reviewLabel: '审核与按需修订'},
  {stage: 'strategy', prepare: 'prepare', review: 'validate', repair: 'design', count: 4, reviewLabel: '归并、核对与修订'},
  {stage: 'hardware', prepare: 'prepare', review: 'audit', repair: 'design', count: 4, reviewLabel: '选型、分配与审查'},
  {stage: 'detail', prepare: 'prepare', review: 'validate', repair: 'audit', count: 5, reviewLabel: '集成审查与校验'},
  {stage: 'software', prepare: 'prepare', review: 'integration', repair: 'audit', count: 4, reviewLabel: '源码审查与按需修订'},
];

for (const {stage, prepare, review, repair, count, reviewLabel} of phaseChanges) {
  test(`${stage} 从排队开始展示完整流程，追加修订时进度节点保持稳定`, async ({page, request}) => {
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.emulateMedia({reducedMotion: 'no-preference'});
    const now = new Date().toISOString();
    const task = {name: '固定进度验证', stage, task_id: 'progress-task', current_run_id: 'progress-run', updated_at: now};
    const run = {
      run_id: task.current_run_id, stage: prepare, status: 'queued', created_at: now, updated_at: now,
      recoverable: false, cancel_requested: false, error_code: null as string | null,
      steps: [] as {key: string; title: string; role: string; status: string; started_at: string; activity: string; summary: string}[],
      events: [], active_stages: [] as {stage: string; role: string; title: string; activity: string; started_at: string}[],
      request: {operation: 'generate', workflow_version: 'document-v3', generation_mode: 'project'},
    };
    await page.route('**/api/v1/pipeline/tasks', route => route.fulfill({json: {items: [{...task, current_run_status: run.status}]}}));
    await page.route(`**/api/v1/${stage}/tasks/${task.task_id}`, route => route.fulfill({json: task}));
    await page.route(`**/api/v1/${stage}/runs/${run.run_id}`, route => route.fulfill({json: run}));
    await page.route(`**/api/v1/${stage}/runs/${run.run_id}/pause`, route => {
      run.status = 'interrupted';
      run.error_code = 'PAUSED';
      return route.fulfill({json: run});
    });
    await page.route(`**/api/v1/pipeline/${stage}/runs/${run.run_id}/output`, route => route.fulfill({status: 204}));
    await page.goto('/#pipeline/' + encodeURIComponent(task.name) + '/' + stage);

    const progress = page.getByRole('list', {name: '流程进度'});
    const bar = page.getByRole('progressbar', {name: '流程进度'});
    const playing = progress.locator('.ap-progress-running .ap-milestone-marker');
    const milestones = progress.getByRole('listitem');
    const markers = milestones.locator('.ap-milestone-marker');
    const current = progress.locator('[aria-current="step"]');
    const panel = page.locator('.ap-run-progress');
    await expect(milestones).toHaveCount(count);
    await expect(panel.getByText('流程进度', {exact: true})).toHaveCount(0);
    await expect(markers).toHaveCount(count);
    await expect(bar).toHaveCount(1);
    const desktop = (await panel.boundingBox())!;
    const horizontal = (await bar.boundingBox())!;
    const firstMarker = (await markers.first().boundingBox())!;
    const lastMarker = (await markers.last().boundingBox())!;
    expect(desktop.height).toBeLessThan(65);
    expect(horizontal.width).toBeGreaterThan(desktop.width * .9);
    expect(horizontal.x).toBeCloseTo(firstMarker.x + firstMarker.width / 2, 0);
    expect(horizontal.x + horizontal.width).toBeCloseTo(lastMarker.x + lastMarker.width / 2, 0);
    await expect(bar).toHaveAttribute('aria-valuemax', String(count));
    await expect(bar).toHaveAttribute('aria-valuenow', '0');
    await expect(playing).toHaveCount(0);
    await expect(progress.getByText('待开始', {exact: true})).toHaveCount(count);
    const labels = await milestones.locator('span').allTextContents();

    run.status = 'running';
    await expect(current).toContainText(labels[0]);
    await expect(current).toContainText('进行中');
    await expect(playing).toHaveCount(1);
    expect(await playing.evaluate(el => getComputedStyle(el, '::after').animationName)).toBe('ap-current-step');
    await page.emulateMedia({reducedMotion: 'reduce'});
    expect(await playing.evaluate(el => getComputedStyle(el, '::after').animationName)).toBe('none');

    run.stage = review;
    await expect(current).toContainText(reviewLabel);
    const completed = progress.getByText('已完成', {exact: true});
    await expect(completed).toHaveCount(count - 2);
    const revision = {role: `${stage}-audit`, title: '按审查意见定向修订', activity: '正在修订', started_at: now};
    run.stage = repair;
    if (stage === 'requirements') run.active_stages.push({...revision, stage: repair + '/1'});
    else run.steps.push({...revision, key: repair + '/1', status: 'running', summary: ''});
    await expect(page.getByRole('button', {name: /按审查意见定向修订/})).toBeVisible();
    await expect(milestones.locator('span')).toHaveText(labels);
    await expect(current).toContainText(reviewLabel);
    await expect(completed).toHaveCount(count - 2);
    await expect(bar).toHaveAttribute('aria-valuemax', String(count));
    await expect(bar).toHaveAttribute('aria-valuenow', String(count - 2));

    await page.setViewportSize({width: 500, height: 740});
    await expect(progress).toBeVisible();
    expect(await progress.evaluate(el => el.scrollWidth)).toBeLessThanOrEqual(
      await progress.evaluate(el => el.clientWidth),
    );
    const points = await markers.evaluateAll(elements => elements.map(el => {
      const rect = el.getBoundingClientRect();
      return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2};
    }));
    const track = (await bar.boundingBox())!;
    expect(track.width).toBe(2);
    expect(points.every(point => Math.abs(point.x - track.x - 1) < 1)).toBe(true);
    expect(track.y).toBeCloseTo(points[0].y, 0);
    expect(track.y + track.height).toBeCloseTo(points[points.length - 1].y, 0);
    await page.getByRole('button', {name: /暂停/}).click();
    await expect(current).toContainText('已暂停');
    await expect(completed).toHaveCount(count - 2);
    await expect(playing).toHaveCount(0);

    run.status = 'completed';
    run.stage = 'export';
    run.error_code = null;
    await page.reload();
    await expect(completed).toHaveCount(count);
    await expect(milestones.locator('span')).toHaveText(labels);
    await expect(bar).toHaveAttribute('aria-valuenow', String(count));
  });
}
