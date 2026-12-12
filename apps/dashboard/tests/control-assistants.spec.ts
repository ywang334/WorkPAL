import { expect, test } from '@playwright/test';
import { loginForBrowser } from './office-helpers';

test('从智能体中心独立使用自动控制智能体', async ({ page, request }) => {
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.route('**/api/v1/pipeline/tasks', (route) => route.fulfill({ status: 503 }));
  await page.goto('/#agents');
  await expect(page.getByRole('heading', { name: '通用助手', exact: true })).toBeVisible();
  const categories = page.getByRole('navigation', { name: '智能体分类' });
  await categories.getByRole('button', { name: '自动控制', exact: true }).click();
  await expect(page).toHaveURL(/#agents\/automatic-control$/);
  await expect(page.locator('.lib-grid [data-resource]')).toHaveCount(7);
  await expect(page.getByRole('heading', { name: '通用助手', exact: true })).toHaveCount(0);
  await page.reload();
  await expect(categories.getByRole('button', { name: '自动控制', exact: true })).toHaveAttribute('aria-current', 'page');
  const search = page.getByRole('searchbox', { name: '搜索资源' });
  await search.fill('工程评审');
  const cards = page.locator('.lib-grid [data-resource]');
  await expect(cards).toHaveCount(1);
  await expect(cards).toContainText('工程评审与需求追溯');
  await cards.getByRole('button', { name: /查看详情/ }).click();
  const detail = page.locator('.lib-profile');
  await expect(detail).toContainText('可上传多份做交叉核对');
  await expect(detail).toContainText('需求与设计追溯表');
  await detail.getByRole('button', { name: '返回智能体中心' }).click();
  await cards.getByRole('button', { name: '开始对话' }).click();
  await expect(page).toHaveURL(/#work\//);
  await page.getByRole('button', { name: /对照所附需求和设计/ }).click();
  const composer = page.getByRole('textbox', { name: '任务要求' });
  await expect(composer).toHaveValue(/对照所附需求和设计/);
  await composer.fill('检查实验台的反馈说明，生成评审记录。');
  await page.locator('.wp-composer input[type=file]').setInputFiles({
    name: '实验台说明.txt', mimeType: 'text/plain', buffer: Buffer.from('试验台启动命令与运行反馈'),
  });
  await expect(page.locator('.wp-chips')).toContainText('实验台说明.txt');
  await page.getByRole('button', { name: '发送消息', exact: true }).click();
  await expect(page.locator('.of-message.assistant .of-file')).toContainText('测试结果.docx', { timeout: 15000 });
  await page.reload();
  await expect(page.locator('.of-message.assistant .of-file')).toContainText('测试结果.docx');
});
