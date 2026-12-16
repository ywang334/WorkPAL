import {expect,test} from '@playwright/test';
import {loginForBrowser} from './office-helpers';

test('对话生成二维码、识别图片和转换数据，手机宽度无横向溢出', async({page,request})=>{
  test.setTimeout(95000);
  const errors: string[] = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.setViewportSize({width:360,height:740});
  await page.goto('/');
  async function ask(prompt:string,ext:string, upload?:{name:string,mimeType:string,buffer:Buffer}){
    if(upload){
      await page.locator('.wp-composer input[type=file]').setInputFiles(upload);
      await expect(page.locator('.wp-chips')).toContainText(upload.name);
    }
    const replies=page.locator('article.assistant');
    const reply=replies.nth(await replies.count());
    await page.getByRole('textbox',{name:'任务要求'}).fill(prompt);
    await page.getByRole('button',{name:'发送消息'}).click();
    const file=reply.locator('a.of-file');
    await expect(file).toContainText(ext,{timeout:30000});
    const data=await page.request.get((await file.getAttribute('href'))!);
    expect(data.ok()).toBeTruthy();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
    return data.body();
  }
  const png=await ask("生成测试码",".png");
  const upload={name:"测试图.png",mimeType:"image/png",buffer:png};
  for(const [prompt,ext] of [["读取图中的二维码",".xlsx"],["转成WebP",".webp"],["图片转PDF",".pdf"]]){
    expect((await ask(prompt,ext,upload)).length).toBeGreaterThan(100);
  }
  expect((await ask("JSONL整理成表格",".xlsx",{name:"样本.jsonl",mimeType:"application/octet-stream",
    buffer:Buffer.from('{"尺寸":12,"标记":"001"}')})).length).toBeGreaterThan(100);
  expect(errors).toEqual([]);
});
