import { expect, test } from "@playwright/test";
import { loginForBrowser } from "./office-helpers";

test("管理员分组、发码、分配个人额度及停用账号", async ({ page, request, browser }, info) => {
  test.setTimeout(75000);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto("/");
  const btn = (name: string) => page.getByRole("button", { name, exact: true });
  const dialog = page.getByRole("dialog");
  const group = "研究组" + Date.now().toString().slice(-5);
  const username = "member-" + Date.now();
  await page.locator(".wp-profile").click();
  await btn("管理中心").click();
  await btn("分组").click();
  await btn("新建分组").click();
  await dialog.getByLabel("组名").fill(group);
  await dialog.getByLabel("每人并发数").fill("3");
  await dialog.getByLabel("个人空间").fill("25");
  await btn("保存").click();
  await expect(page.getByText(group, { exact: true })).toBeVisible();
  await btn("生成注册码").click();
  await dialog.getByLabel("所属分组").selectOption({ label: group });
  await dialog.getByLabel("生成数量").fill("2");
  await btn("生成").click();
  const codes = (await dialog.getByLabel("新注册码").inputValue()).split("\n");
  expect(codes.length).toBe(2);
  await btn("完成").click();
  await btn("撤销").first().click();
  await btn("确认操作").click();
  await expect(page.getByText("已撤销", { exact: true })).toBeVisible();
  const suffix = await page
    .locator(".adm-row")
    .filter({ hasText: "可使用" })
    .first()
    .locator("strong")
    .innerText();
  const user = await browser.newPage({ viewport: { width: 390, height: 700 } });
  await user.goto("http://127.0.0.1:18001/");
  await user.getByRole("button", { name: "立即注册" }).click();
  await user.getByLabel("用户名", { exact: true }).fill(username);
  await user.getByLabel("显示名称").fill("测试成员");
  await user.getByLabel("密码", { exact: true }).fill("member-test-password");
  await user.getByLabel("注册码", { exact: true }).fill(codes.find((v) => v.endsWith(suffix.slice(-4)))!);
  await user.getByRole("button", { name: "注册并登录" }).click();
  await expect(user.locator(".wp-home h1")).toContainText("测试成员", { timeout: 15000 });
  await btn("成员").click();
  await btn("刷新数据").click();
  const row = page.locator(".adm-member").filter({ hasText: username });
  await expect(row).toContainText(group);
  await expect(row).toContainText("0 / 3");
  await row.getByText("管理", { exact: true }).click();
  await dialog.getByLabel("每人并发数").fill("1");
  await btn("保存").click();
  await expect(row).toContainText("0 / 1");
  await page.screenshot({ path: info.outputPath("admin.png") });
  await btn("查看 " + username + " 的用量").click();
  await expect(dialog.getByText("暂无用量记录")).toBeVisible();
  await btn("完成").click();
  await page.setViewportSize({ width: 390, height: 800 });
  await expect(row).toBeVisible();
  await page.screenshot({ path: info.outputPath("mobile.png") });
  expect(await page.locator(".adm").evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(
    1,
  );
  await row.getByText("管理", { exact: true }).click();
  await btn("停用账号").click();
  await btn("确认操作").click();
  await expect(row).toContainText("已停用");
  expect((await user.request.get("http://127.0.0.1:18001/api/v1/conversations")).status()).toBe(401);
  await user.close();
  await btn("任务").click();
  await expect(page.getByText("当前没有进行中的聊天或研究任务")).toBeVisible();
  expect(errors).toEqual([]);
});

test("在管理中心暂停、恢复和终止任务，聊天页实时同步", async ({ page, request, context }) => {
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const chat = await context.newPage();
  await chat.goto("/");
  const adminButton = (name: string) => page.getByRole("button", { name, exact: true });
  await page.goto("/#admin");
  await adminButton("任务").click();
  await chat.getByLabel("任务要求").fill("验证流式状态");
  await chat.getByLabel("任务要求").press("Enter");
  await expect(chat.getByRole("button", { name: "停止生成" })).toBeVisible();
  await adminButton("刷新数据").click();
  await adminButton("暂停").first().click();
  await expect(chat.getByText("管理员已暂停任务", { exact: true })).toBeVisible();
  await expect(chat.getByLabel("任务要求")).toBeDisabled();
  await adminButton("恢复").first().click();
  await expect(chat.getByLabel("任务要求")).toBeEnabled();
  await adminButton("终止").first().click();
  await adminButton("确认操作").click();
  await expect(chat.getByText("管理员已终止本次任务。")).toBeVisible();
  await expect(page.getByText("当前没有进行中的聊天或研究任务")).toBeVisible();
  await chat.close();
});
