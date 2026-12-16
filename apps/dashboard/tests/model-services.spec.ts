import {expect, test} from '@playwright/test';
import {mkdir} from 'node:fs/promises';
import {loginForBrowser} from './office-helpers';

test('模型服务选择保存到账号，刷新和切换页面后保留，手机端可用', async ({page, request}) => {
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  const selector = page.getByRole('combobox', {name: '模型服务', exact: true});
  await expect(selector).toBeVisible();
  await expect(selector.locator('option')).toHaveText(['Qwen3.8-27B', 'Qwen3.8 Flash']);
  await selector.selectOption('api');
  await expect(selector).toBeEnabled();
  await page.reload();
  await expect(selector).toHaveValue('api');
  await page.getByRole('button', {name: 'Skill 中心', exact: true}).click();
  await expect(selector).toHaveValue('api');
  await expect(page.getByRole('status').filter({hasText:'模型可用'})).toHaveText('模型可用');
  await mkdir('../../var/verification/model-services-20261117', {recursive: true});
  await page.screenshot({path: '../../var/verification/model-services-20261117/desktop.png', fullPage: true});
  await page.setViewportSize({width: 390, height: 844});
  await expect(selector).toBeVisible();
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await selector.selectOption('local');
  await expect(selector).toBeEnabled();
  await page.reload();
  await expect(selector).toHaveValue('local');
  await page.screenshot({path: '../../var/verification/model-services-20261117/mobile.png', fullPage: true});
});
