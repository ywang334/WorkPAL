import {newRegistrationCode} from './office-helpers';
import {expect,test} from '@playwright/test';
import {spawnSync} from 'node:child_process';

test.beforeEach(async({page,request})=>{
  test.setTimeout(120000);
  const auth=await (await request.get('/api/v1/auth/me')).json();
  const headers={Origin:'http://127.0.0.1:18001','X-CSRF-Token':auth.csrf_token};
  const credentials={username:'doc-'+Date.now()+'-'+Math.random().toString(16).slice(2,7),password:'document-browser-password'};
  expect((await request.post('/api/v1/auth/register',{data:{...credentials,registration_code:await newRegistrationCode(),display_name:'文档验收成员'},headers})).status()).toBe(201);
  expect((await request.post('/api/v1/auth/login',{data:credentials,headers})).status()).toBe(200);
  await page.context().addCookies((await request.storageState()).cookies);
});

function inputDocument(){
  const result=spawnSync('../../.venv/bin/python',['-c',`from docx import Document
import io,sys
d=Document();d.add_heading('应急柴油发电机控制需求',1)
d.add_paragraph('DG-A收到有效失压请求后启动，源断路器未确认断开时禁止合闸；通信恢复不得自动重复执行旧命令。')
t=d.add_table(rows=1,cols=3)
for c,s in zip(t.rows[0].cells,['编号','对象','要求']): c.text=s
for values in [('MS-01','母线电压','三通道质量有效后按2取3判断失压'),('AC-01','GCB-A','合闸前确认源断路器双开位反馈')]:
 for c,s in zip(t.add_row().cells,values): c.text=s
d.add_paragraph('独立超速保护定值尚未提供；动态验证尚未执行。')
b=io.BytesIO();d.save(b);sys.stdout.buffer.write(b.getvalue())`]);
  expect(result.status).toBe(0);
  return result.stdout;
}

for(const width of [1365,320])test(`完整文档流程、表格和依据 ${width}px`,async({page})=>{
  await page.setViewportSize({width,height:1000});
  await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('应急柴油发电机文档验收 '+width);
  await page.getByRole('button',{name:'＋ 添加附件',exact:true}).click();
  await page.getByLabel('上传测控资料',{exact:true}).setInputFiles({name:'柴油发电机输入.docx',mimeType:'application/vnd.openxmlformats-officedocument.wordprocessingml.document',buffer:inputDocument()});
  await expect(page.locator('.rq-attachments')).toContainText('柴油发电机输入.docx',{timeout:15000});
  const submission=page.waitForRequest(request=>request.url().endsWith('/runs')&&request.method()==='POST');
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  expect((await submission).postDataJSON().workflow_version).toBe('document-v3');
  await expect(page.locator('.rq-status')).toContainText('执行完成',{timeout:30000});
  const document=page.getByRole('article',{name:'测控需求说明书'});
  await expect(document).toBeVisible();
  await expect(document.getByRole('navigation',{name:'需求章节目录'})).toBeVisible();
  await expect(document.getByRole('cell',{name:'GCB-A',exact:true})).toBeVisible();
  await expect(document).toContainText('通信恢复不得自动重复执行旧命令');
  await expect(document).toContainText('动态验证尚未执行');
  await document.locator('.rq-document-sources summary').first().click();
  await expect(document.locator('blockquote').first()).toContainText('柴油发电机输入.docx');
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
  const download=await page.getByRole('link',{name:'下载测控需求（Word） ↓'}).getAttribute('href');
  expect((await page.request.get(download!)).status()).toBe(200);
  await page.screenshot({path:`../../var/verification/requirements/exemplar-20261112/document-${width}.png`,fullPage:true});
  await page.reload();
  await expect(page.getByRole('article',{name:'测控需求说明书'})).toContainText('GCB-A');
});

test('文档流程继续原执行可恢复检查点',async({page})=>{
  await page.goto('/#requirements');
  await page.getByLabel('项目名称',{exact:true}).fill('浏览器文档恢复验证');
  await page.getByLabel('本次需求').fill('DG-A独立控制本列母线。禁止未确认断开正常电源时合闸。');
  await page.getByRole('button',{name:'生成测控需求',exact:true}).click();
  await expect(page.locator('.rq-status')).toContainText('执行失败',{timeout:15000});
  await page.getByRole('button',{name:'继续原执行',exact:true}).click();
  await expect(page.locator('.rq-status')).toContainText('执行完成',{timeout:30000});
  await expect(page.getByRole('article',{name:'测控需求说明书'})).toContainText('禁止未确认断开正常电源时合闸');
});
