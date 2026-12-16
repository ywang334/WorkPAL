import {execFileSync} from 'node:child_process';
import {test, expect} from '@playwright/test';
import {loginForBrowser, downloadArtifact} from './office-helpers';

test('无需选择工具，智能体从对话生成真实工作簿并报告识别缺口', async ({page, request}) => {
  test.setTimeout(120000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  // The page obtains the upload limit from the authenticated API below.
  await page.goto('/');
  const limits = await page.evaluate(async () => (await (await fetch('/api/v1/auth/me')).json()).limits);
  expect(limits.file_bytes).toBeGreaterThanOrEqual(52428800);
  const pdf = execFileSync('./runtime/python/bin/python3',['-c','import sys; from tests.pdf_fixtures import table_pdf; sys.stdout.buffer.write(table_pdf(pages=15))'],{cwd:'../..'});
  await page.locator('.wp-composer input[type=file]').setInputFiles({name:'验收样例.pdf',mimeType:'application/pdf',buffer:pdf});
  await expect(page.locator('.wp-chips')).toContainText('验收样例.pdf');
  await page.getByRole('textbox',{name:'任务要求'}).fill('把验收样例转成Excel');
  const sent = page.waitForRequest(r=>r.method()==='POST'&&r.url().endsWith('/messages'));
  await page.getByRole('button',{name:'发送消息'}).click();
  expect((await sent).postDataJSON().tool_ids ?? []).toEqual([]);
  const reply=page.locator('article.assistant');
  await expect(reply).toContainText('15/15 页', {timeout:60000});
  await expect(reply).toContainText('未做 OCR');
  const workbook=await page.request.get((await reply.locator('a.of-file').getAttribute('href'))!);
  execFileSync('./runtime/python/bin/python3',['-c','import io,sys,openpyxl; book=openpyxl.load_workbook(io.BytesIO(sys.stdin.buffer.read())); assert book["第1页_表1"]["C2"].value=="0012"; assert "第15页_表1" in book.sheetnames'],{cwd:'../..',input:await workbook.body()});
  const download = await downloadArtifact(page, 'article.assistant a.of-file');
  expect(download.suggestedFilename()).toBe('PDF转换结果.xlsx');
  expect(await download.failure()).toBeNull();
});
