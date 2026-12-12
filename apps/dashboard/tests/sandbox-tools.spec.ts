import {expect,test} from '@playwright/test';
import {loginForBrowser} from './office-helpers';

test('工具中心逐步转换数据，生成二维码并回读图片，手机宽度无横向溢出', async({page,request})=>{
  test.setTimeout(95000);
  const errors: string[] = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.setViewportSize({width:360,height:740});
  await page.goto('/#tools');
  const click=async (name:string)=>page.getByRole("button",{name,exact:true}).click();
  const form=page.locator(".of-tool-form");
  const result=page.locator(".lib-result a.of-file").first();
  async function output(ext:string){
    await expect(result).toBeVisible({timeout:23000});
    await expect(result).toContainText(ext);
    const out=await page.request.get((await result.getAttribute("href"))!);
    expect(out.ok()).toBeTruthy();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
    await click("返回工具中心");
    return out.body();
  }
  await click("打开生成二维码");
  await form.locator("textarea").fill("WorkPAL-测试-1024");
  await click("开始处理");
  const png=await output(".png");
  for(const [name,ext] of [["识别二维码与条码",".xlsx"],["图片格式转换",".webp"],["图片转 PDF",".pdf"],["数据文件转 Excel",".xlsx"]]){
    await click("打开"+name);
    const upload=name==="数据文件转 Excel"?
      {name:"样本.jsonl",mimeType:"application/octet-stream",buffer:Buffer.from('{"尺寸":12,"标记":"001"}\n')}:
      {name:"测试图.png", mimeType:"image/png",buffer:png};
    await form.locator("input[type=file]").setInputFiles(upload);
    await expect(form.getByText(upload.name,{exact:true}).first()).toBeAttached({timeout:15000});
    await click("下一步");
    if(name==="识别二维码与条码")await form.getByRole("checkbox").check();
    if(name==="图片格式转换")await form.locator("select").selectOption("webp");
    await click("开始处理");
    if(name==="识别二维码与条码")await expect(page.locator('.of-text-preview')).toContainText("WorkPAL-测试-1024",{timeout:20000});
    expect((await output(ext)).length).toBeGreaterThan(100);
  }
  expect(errors).toEqual([]);
});
