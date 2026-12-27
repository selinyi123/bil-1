import { expect, test } from "@playwright/test";
import { gotoOverview, openActivities, setE2EState } from "./helpers";

test.beforeEach(async ({ request }) => {
  await setE2EState(request, { account: "logged_in", llm: "ready" });
});

test("a temporary outage keeps verified identity but an explicit expiry clears it", async ({ page }) => {
  await gotoOverview(page);
  const profile = page.locator("#sidebar-account-card");
  await expect(profile).toContainText("E2E User");
  await expect(page.locator("#stats-grid > *").first()).toBeAttached();
  let status = 503;
  await page.route("**/api/account", route => route.fulfill({
    status, json: { error: { code: status === 401 ? "AUTH_REQUIRED" : "INTERNAL", message: "暂时不可用" } },
  }));
  await page.locator("#sidebar-refresh-account").click();
  await expect(page.locator("#sidebar-refresh-account")).toBeEnabled();
  await expect(profile).toContainText("E2E User");
  await expect(page.locator("#account-hero")).toContainText("上次");
  await expect(page.locator(".toast-warning .toast-title")).toHaveText("请留意");
  await expect(page.locator("#sidebar-logout")).toBeVisible();
  status = 401;
  await page.locator("#sidebar-refresh-account").click();
  await expect(page.locator("#sidebar-login")).toBeVisible();
  await expect(profile).not.toContainText("E2E User");
});

test("a slow old candidate response cannot replace a newer filtered list", async ({ page }) => {
  let resolve!: () => void;
  const delayed = new Promise<void>(done => { resolve = done; });
  const target = (title: string) => ({
    count: 1, limit: 3, items: [{ dynamic_id: "111", activity_title: title, lottery_type: "互动抽奖" }],
  });
  await page.route("**/api/activities?*", route => {
    const params = new URL(route.request().url()).searchParams;
    const n = Number(params.get("page"));
    const filtered = params.has("type");
    return route.fulfill({ json: {
      page: n, total: 21, pages: 2, items: [{ dynamic_id: "111", activity_title: "列表" }],
      triple_targets: n === 1 ? target(filtered ? "新筛选" : "第一页") : undefined,
    } });
  });
  await page.route("**/api/activities/triple-targets*", async route => {
    await delayed;
    await route.fulfill({ json: target("旧筛选") });
  });
  await gotoOverview(page);
  await openActivities(page);
  const bar = page.locator("#triple-participate-targets");
  const action = page.locator("#triple-participate-btn");
  await expect(bar).toContainText("第一页");
  const pending = page.waitForRequest("**/api/activities/triple-targets*");
  await page.locator("#page-next").click();
  await pending;
  await expect(action).toBeDisabled();
  await page.locator('[data-filter-type="互动抽奖"]').click();
  await expect(bar).toContainText("新筛选");
  const done = page.waitForResponse("**/api/activities/triple-targets*");
  resolve();
  await (await done).finished();
  await page.evaluate(() => new Promise<void>(r => requestAnimationFrame(() => requestAnimationFrame(() => r()))));
  await expect(bar).toContainText("新筛选");
  await page.locator("#filter-q").fill("换个关键词");
  expect(await action.isDisabled()).toBe(true);
});

test("a 16 digit watch ID survives form, refresh, confirmation and DELETE", async ({ page }) => {
  const mid = "9007199254740993";
  const users = [{ mid: "9007199254740992", name: "保留" }];
  await page.route("**/api/watch-users", async route => {
    if (route.request().method() === "POST") {
      expect(route.request().postDataJSON().mid).toBe(mid);
      const user = { mid, name: "新增" };
      users.push(user);
      return route.fulfill({ json: { ok: true, user } });
    }
    return route.fulfill({ json: { users, count: users.length } });
  });
  await page.route("**/api/watch-users/*", route => {
    if (route.request().url().endsWith("/" + mid)) users.pop();
    return route.fulfill({ json: { ok: true } });
  });
  await gotoOverview(page);
  await page.locator("[data-section=sources]").click();
  await page.locator("#watch-add-mid").fill(mid);
  await page.locator("#watch-add-btn").click();
  const added = page.locator('[data-watch-mid="' + mid + '"]');
  await added.locator("[data-watch-remove]").click();
  const deleted = page.waitForRequest(r => r.method() === "DELETE");
  await added.locator("[data-watch-confirm]").click();
  expect((await deleted).url()).toContain("/api/watch-users/" + mid);
  await expect(added).toHaveCount(0);
  await expect(page.locator("#watch-user-grid")).toContainText("保留");
});
