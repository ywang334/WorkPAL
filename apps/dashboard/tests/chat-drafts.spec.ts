import {expect, test, type Page} from "@playwright/test";
import {loginForBrowser} from "./office-helpers";

const input = (page: Page) => page.getByRole("textbox", {name:"任务要求"});
const newChat = (page: Page) => page.locator(".wp-nav").getByRole("button",{name:"新聊天",exact:true}).click();
async function openChat(page: Page, name: string) {
  await page.locator(".wp-recent-title").filter({hasText:name}).first().click();
  await expect(page.locator(".of-topbar h1")).toHaveText(name);
  await expect(input(page)).toBeEditable();
}
async function makeChat(page: Page, name: string) {
  await input(page).fill(name);
  await input(page).press("Enter");
  await expect(page.locator(".wp-turn-finished")).toHaveCount(1,{timeout:15000});
  await expect(page.locator(".wp-recent-row.active .wp-recent-title")).toHaveText(name);
}
test.beforeEach(async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
});

test("A、B 和新聊天草稿各自独立，已上传的附件和 Skill 随会话恢复",async({page})=>{
  await page.goto("/");
  const a="甲会话"+Date.now(), b="乙会话"+Date.now(), field=input(page);
  await makeChat(page,a);
  await newChat(page);
  await expect(field).toHaveValue("");
  await makeChat(page,b);
  await openChat(page,a);
  const prompt="  做月报\n\n第二行保留空格  ";
  await field.fill(prompt);
  await page.locator(".wp-composer input[type=file]").setInputFiles({
    name:"报告.txt", mimeType:"text/plain", buffer:Buffer.from("样例"),
  });
  const file=page.locator(".wp-composer .wp-attached");
  await expect(file).toContainText("报告.txt");
  await page.locator(".wp-add").click();
  await page.getByRole("button",{name:"选择 Skill",exact:true}).click();
  await page.getByRole("button",{name:"PDF 文档",exact:true}).click();
  const skill=page.locator(".wp-composer .wp-selected");
  await expect(skill).toContainText("PDF 文档");
  await openChat(page,b);
  await expect(field).toHaveValue("");
  await expect(file).toHaveCount(0);
  await expect(skill).toHaveCount(0);
  await field.fill("乙的草稿");
  await newChat(page);
  await field.fill("新聊天的草稿");
  await openChat(page,a);
  await expect(field).toHaveValue(prompt);
  await expect(file).toContainText("报告.txt");
  await expect(skill).toContainText("PDF 文档");
  await page.reload();
  await expect(field).toHaveValue(prompt);
  await expect(file).toContainText("报告.txt");
  await expect(skill).toContainText("PDF 文档");
  await field.press("Enter");
  await expect(page.locator(".wp-turn-finished")).toHaveCount(2,{timeout:15000});
  await expect(field).toHaveValue("");
  await expect(page.locator(".wp-composer .wp-chips")).toHaveCount(0);
  await openChat(page,b);
  await expect(field).toHaveValue("乙的草稿");
  await openChat(page,a);
  await expect(field).toHaveValue("");
  await newChat(page);
  await expect(field).toHaveValue("新聊天的草稿");
  await page.locator(".wp-profile").click();
  await page.getByRole("button",{name:"退出登录"}).click();
  await expect(page.getByRole("button",{name:"登录",exact:true})).toBeVisible();
  expect(await page.evaluate(()=>sessionStorage.getItem("workpal.chat-drafts"))).toBeNull();
});

test("请求失败保留原输入，延迟确认不会清除新编辑的草稿",async({page})=>{
  await page.goto("/");
  const field=input(page), a="延迟会话"+Date.now();
  const pattern="**/api/v1/conversations/*/messages";
  await page.route(pattern,route=>route.fulfill({status:503,json:{error:{message:"暂时无法发送"}}}),{times:1});
  await field.fill(a);
  await field.press("Enter");
  await expect(page.getByRole("alert")).toContainText("暂时无法发送");
  await expect(field).toHaveValue(a);
  await newChat(page);
  await expect(field).toHaveValue("");
  await page.locator(".wp-recent-title").filter({hasText:"· 草稿"}).first().click();
  await expect(field).toHaveValue(a);
  await makeChat(page,a);
  let release!:()=>void, started!:()=>void;
  const hold=new Promise<void>(r=>{release=r;});
  const sent=new Promise<void>(r=>{started=r;});
  await page.route(pattern,async route=>{
    if(route.request().method()!=="POST")return route.continue();
    const response=await route.fetch();
    started();
    await hold;
    await route.fulfill({response});
  });
  await field.fill("已经发出");
  await field.press("Enter");
  await sent;
  try {
    await newChat(page);
    await field.fill("首页新草稿");
    await openChat(page,a);
    await field.fill("在原会话继续编辑");
  } finally { release(); }
  await page.unrouteAll({behavior:"wait"});
  await newChat(page);
  await expect(field).toHaveValue("首页新草稿");
  await openChat(page,a);
  await expect(field).toHaveValue("在原会话继续编辑");
  await expect(page.locator("article.user")).toHaveCount(2);
});

test("禁用浏览器存储时，切换会话与发送执行中补充仍保持独立",async({page})=>{
  await page.addInitScript(()=>Object.defineProperty(window,"sessionStorage",{
    get(){throw new Error("storage disabled");}
  }));
  await page.goto("/");
  const field=input(page), b="普通会话"+Date.now();
  await makeChat(page,b);
  await field.fill("普通草稿");
  await newChat(page);
  await field.fill("验证执行中补充");
  await field.press("Enter");
  await expect(page.getByRole("button",{name:"发送补充要求"})).toBeVisible();
  await field.fill("改用万元");
  await openChat(page,b);
  await expect(field).toHaveValue("普通草稿");
  await openChat(page,"验证执行中补充");
  await expect(field).toHaveValue("改用万元");
  await field.press("Enter");
  await expect(field).toHaveValue("");
  await openChat(page,b);
  await expect(field).toHaveValue("普通草稿");
  await openChat(page,"验证执行中补充");
  await expect(field).toHaveValue("");
  await page.getByRole("button",{name:"停止生成"}).click();
  await expect(page.locator(".wp-turn-finished")).toContainText("已取消");
});
