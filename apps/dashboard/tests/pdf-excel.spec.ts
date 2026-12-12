import {execFileSync} from 'node:child_process';
import {test, expect} from '@playwright/test';
import {loginForBrowser, downloadArtifact} from './office-helpers';

test('PDF 转 Excel 工具生成可下载工作簿并展示识别缺口', async ({page, request}) => {
  test.setTimeout(120000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  // The page obtains the upload limit from the authenticated API below.
  await page.goto('/#tools');
  const limits = await page.evaluate(async () => (await (await fetch('/api/v1/auth/me')).json()).limits);
  expect(limits.file_bytes).toBeGreaterThanOrEqual(52428800);
  await page.getByLabel('搜索办公工具').fill('PDF 转 Excel');
  const card = page.locator('[data-tool-id="pdf_to_excel"]');
  await card.getByRole('button').click();
  await expect(page.locator('input[type=file]')).toHaveAttribute('accept', '.pdf');
  const pdf = execFileSync('./runtime/python/bin/python3',['-c','import sys; from tests.pdf_fixtures import table_pdf; sys.stdout.buffer.write(table_pdf(pages=15))'],{cwd:'../..'});
  await page.locator('input[type=file]').setInputFiles({name:'验收样例.pdf',mimeType:'application/pdf',buffer:pdf});
  await expect(page.locator('.of-tool-form select').first()).not.toHaveValue('');
  await page.getByRole('button',{name:'下一步'}).click();
  await page.getByRole('button', {name:'开始处理', exact:true}).click();
  await expect(page.locator('.of-text-preview')).toContainText('15/15 页', {timeout: 60000});
  await expect(page.locator('.of-text-preview')).toContainText('未做 OCR');
  const download = await downloadArtifact(page, '.of-execution .of-file:first-child');
  expect(download.suggestedFilename()).toBe('PDF转换结果.xlsx');
  expect(await download.failure()).toBeNull();
});
