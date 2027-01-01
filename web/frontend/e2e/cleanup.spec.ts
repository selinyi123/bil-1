import { randomUUID } from "node:crypto";
import { expect, test, type Page } from "@playwright/test";
import { gotoOverview, setE2EState } from "./helpers";

const dry = "[data-extra-tool='clear_dry']";
const run = "[data-extra-tool='clear_run']";
const report = ".cleanup-report";
const did = "2190000000000000001";
const uid = "9007199254740993";
const copy = { action: "delete", status: "planned", reason: "exact_repost", dynamic_id: did, uid };
const member = { action: "unfollow", status: "planned", reason: "owned_follow", uid };
const held = { ...member, uid: "753", status: "protected", reason: "whitelist" };

test.beforeEach(async ({ request }) => {
  await setE2EState(request, { account: "logged_in", llm: "ready" });
});

async function setup(page: Page, override: Record<string, unknown> = {}, waitFor?: Promise<void>) {
  const ref = randomUUID().replace(/-/g, "");
  const bodies: { expected_uid: string; params: Record<string, unknown> }[] = [];
  await page.route("**/api/jobs", async route => {
    const body = route.request().postDataJSON();
    bodies.push(body);
    if (waitFor) await waitFor;
    const preview = body.params.dry_run;
    const job = {
      id: 7210 + bodies.length, action: "clear_follows", account_uid: "999001",
      state: preview ? "success" : "error",
      message: preview ? "预演完成，尚未执行" : "未执行清理。清单有变化，请核对差异后重新预演",
      result: {
        account_uid: "999001", partition_name: body.params.expected_partition, partition_tagid: "9",
        max_days: 30, delete_dynamic: body.params.delete_dynamic, unfollow: body.params.unfollow, dry_run: preview,
        ...(preview ? {
          deleted: 1, unfollowed: 1, expires_at: Math.floor(Date.now() / 1000) + 300,
          items: [copy, member, held], ...override,
        } : {
          added: [{ ...member, uid: "794" }], removed: [member], items: [held],
          preview_job_id: 7211, deleted: 0, unfollowed: 0, blocked_reason: "targets_changed",
        }),
      },
    };
    return route.fulfill({ json: { ok: true, job, preview_id: preview ? ref : undefined } });
  });
  await gotoOverview(page);
  await expect(page.locator("#sidebar-account-card")).toContainText("999001");
  await expect(page.locator(run)).toBeDisabled();
  await expect(page.locator(dry)).toBeEnabled();
  return { ref, bodies };
}

test("preview links identify both targets and approval stays with that exact receipt", async ({ page }) => {
  const { ref, bodies } = await setup(page);
  await page.locator("#cleanup-whitelist").fill("753");
  await page.locator(dry).click();
  await expect(page.locator(report)).toContainText("尚未执行");
  await expect(page.locator(".cleanup-post a")).toHaveAttribute("href", `https://www.bilibili.com/opus/${did}`);
  await expect(page.locator(".cleanup-follow a")).toHaveAttribute("href", `https://space.bilibili.com/${uid}`);
  await page.locator(".cleanup-keep summary").click();
  await expect(page.locator(".cleanup-keep")).toContainText("白名单");
  await page.locator(run).press("Enter");
  await expect(page.locator("#app-confirm-cancel")).toBeFocused();
  await expect(page.locator("#app-confirm-modal")).toContainText("删除 1 条转发，取关 1 人");
  await page.keyboard.press("Escape");
  await expect(page.locator(run)).toBeFocused();
  expect(bodies).toHaveLength(1);
  await page.locator(run).click();
  await page.locator("#app-confirm-yes").dblclick();
  await expect(page.locator(report)).toContainText("清单有变化");
  await expect(page.locator(".cleanup-change").first()).toContainText("794");
  await expect(page.locator(".cleanup-change").last()).toContainText(uid);
  await expect(page.locator(run)).toBeDisabled();
  expect(bodies).toHaveLength(2);
  expect(bodies[1]).toEqual({
    action: "clear_follows", expected_uid: "999001", params: { ...bodies[0].params, dry_run: false, preview_id: ref },
  });
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain(ref);
  await expect(page.locator("body")).not.toContainText(ref);
});

test("changing or reverting a filter always requires a new preview", async ({ page }) => {
  const { bodies } = await setup(page);
  for (const change of [
    () => page.locator("#cleanup-whitelist").fill("88"),
    () => page.locator("#cleanup-whitelist").fill(""),
    () => page.locator("#cleanup-max-days").fill("45"),
    () => page.locator("#cleanup-delete-dynamic").uncheck(),
  ]) {
    await page.locator("#cleanup-max-days").fill("30");
    await page.locator(dry).click();
    await expect(page.locator(run)).toBeEnabled();
    await change();
    await expect(page.locator(run)).toBeDisabled();
    await expect(page.locator(report)).toBeHidden();
    await expect(page.locator("[data-cleanup-hint]")).toContainText("重新预演");
  }
  expect(bodies.every(body => body.params.dry_run)).toBeTruthy();
});

test("deleting reposts alone cannot unfollow or submit an empty scope", async ({ page }) => {
  const { bodies } = await setup(page, { items: [copy], unfollowed: 0, partition_tagid: "" });
  const posts = page.locator("#cleanup-delete-dynamic");
  const follows = page.locator("#cleanup-unfollow");
  await follows.uncheck();
  await posts.uncheck();
  await expect(page.locator(dry)).toBeDisabled();
  await expect(page.locator("[data-cleanup-scope]")).toContainText("至少选择一项");
  await posts.check();
  await page.locator(dry).click();
  await expect(page.locator(report)).toContainText("仅删除转发");
  await expect(page.locator(".cleanup-meta")).not.toContainText("抽奖临时关注");
  await page.locator(run).click();
  await expect(page.locator("#app-confirm-modal")).toContainText("不取关任何人");
  await page.locator("#app-confirm-yes").click();
  await expect.poll(() => bodies.length).toBe(2);
  expect(bodies.map(body => body.params.unfollow)).toEqual([false, false]);
});

test("changing a posts-only preview to include follows withdraws approval", async ({ page }) => {
  const { bodies } = await setup(page, { items: [copy], unfollowed: 0 });
  const follows = page.locator("#cleanup-unfollow");
  await follows.uncheck();
  await page.locator(dry).click();
  await expect(page.locator(run)).toBeEnabled();
  await follows.check();
  await expect(page.locator(run)).toBeHidden();
  expect(bodies).toHaveLength(1);
});

test("a confirmation for one account cannot clear follows for a different account", async ({ page }) => {
  const { bodies } = await setup(page);
  await page.locator("#cleanup-whitelist").fill("753");
  await page.locator(dry).click();
  await page.locator(run).click();
  await expect(page.locator("#app-confirm-modal")).toContainText("UID 999001");
  await page.route("**/api/account", route => route.fulfill({ json: { logged_in: true, mid: 999002 } }));
  await page.evaluate(() => window.dispatchEvent(new Event("binggo:auth-expired")));
  await expect(page.locator("#sidebar-account-card")).toContainText("999002");
  await expect(page.locator("#cleanup-whitelist")).toHaveValue("");
  await expect(page.locator("#app-confirm-modal")).toBeHidden();
  await page.locator("#app-confirm-yes").dispatchEvent("click");
  await expect(page.locator(".toast-warning")).toContainText("未执行清理");
  await expect(page.locator(report)).toBeHidden();
  expect(bodies).toHaveLength(1);
});

test("expiring with a confirmation open cannot submit a destructive job", async ({ page }) => {
  await page.clock.install();
  const { bodies } = await setup(page);
  await page.locator(dry).click();
  await page.locator(run).click();
  await page.clock.fastForward("05:01");
  await expect(page.locator("#app-confirm-modal")).toBeHidden();
  await page.locator("#app-confirm-yes").dispatchEvent("click");
  await expect(page.locator("[data-cleanup-hint]")).toContainText("重新预演");
  expect(bodies).toHaveLength(1);
});

test("a newer cleanup invalidates another page's open confirmation", async ({ page }) => {
  await page.addInitScript(() => {
    Object.assign(window, { EventSource: class extends EventTarget {
      constructor() { super(); Object.assign(window, { cleanupStream: this }); }
      close() {}
    } });
  });
  const { bodies } = await setup(page);
  await page.locator(dry).click();
  await page.locator(run).click();
  await expect(page.locator("#app-confirm-modal")).toBeVisible();
  await page.evaluate(() => {
    const stream = (window as Window & { cleanupStream?: EventTarget }).cleanupStream!;
    stream.dispatchEvent(new MessageEvent("job.created", {
      data: JSON.stringify({ id: 7212, action: "clear_follows", state: "running" }),
    }));
  });
  await expect(page.locator("#app-confirm-modal")).toBeHidden();
  await expect(page.locator(run)).toBeHidden();
  await expect(page.locator("[data-cleanup-hint]")).toContainText("其他页面");
  await page.locator("#app-confirm-yes").dispatchEvent("click");
  expect(bodies).toHaveLength(1);
});

test("narrow screens can find an ID beyond the first page without changing the scope", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 780 });
  const items = Array.from({ length: 135 }, (_, i) => ({
    ...member, uid: String(70000 + i), name: i === 134 ? "绿林 <img src=x>" : "同名",
  }));
  const { bodies } = await setup(page, { items, deleted: 0, unfollowed: 135 });
  await page.locator(dry).click();
  await expect(page.locator(".cleanup-follow li")).toHaveCount(40);
  await page.locator(".cleanup-follow").getByRole("button", { name: /继续查看/ }).click();
  await expect(page.locator(".cleanup-follow li")).toHaveCount(80);
  await page.locator(".cleanup-search input").fill("绿林");
  await expect(page.locator(".cleanup-follow li")).toHaveCount(1);
  await expect(page.locator(".cleanup-follow a")).toContainText("绿林 <img src=x> · UID 70134");
  await expect(page.locator(".cleanup-follow img")).toHaveCount(0);
  await page.locator(".cleanup-search input").fill("70134");
  await expect(page.locator(".cleanup-follow li")).toHaveCount(1);
  await expect(page.locator(".cleanup-follow li")).toContainText("70134");
  expect(await page.locator(report).evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBeTruthy();
  await page.locator(run).click();
  await expect(page.locator("#app-confirm-yes")).toHaveText("确认清理 135 项");
  await page.keyboard.press("Escape");
  expect(bodies).toHaveLength(1);
});

test("a late preview never re-enables execution after the scope changed", async ({ page }) => {
  let release!: () => void;
  const wait = new Promise<void>(resolve => { release = resolve; });
  const { bodies } = await setup(page, {}, wait);
  await page.locator(dry).click();
  await expect.poll(() => bodies.length).toBe(1);
  await page.locator("#cleanup-whitelist").fill("123");
  release();
  await expect(page.locator(dry)).toBeEnabled();
  await expect(page.locator(report)).toBeHidden();
  await expect(page.locator(run)).toBeDisabled();
  await expect(page.locator("[data-cleanup-hint]")).toContainText("条件已修改");
});

test("expired reports stay read-only when searching and loading more rows", async ({ page }) => {
  await page.clock.install();
  const items = Array.from({ length: 72 }, (_, i) => ({ ...member, uid: String(40000 + i) }));
  await setup(page, { items, deleted: 0, unfollowed: 72 });
  await page.locator(dry).click();
  await expect(page.locator(run)).toBeEnabled();
  await page.clock.fastForward("05:01");
  await expect(page.locator(run)).toBeHidden();
  await page.locator(".cleanup-follow").getByRole("button", { name: /继续查看/ }).click();
  await expect(page.locator("[data-protect-uid]")).toHaveCount(0);
  await page.locator(".cleanup-search input").fill("40071");
  await expect(page.locator(".cleanup-follow li")).toHaveCount(1);
  await expect(page.locator("[data-protect-uid]")).toHaveCount(0);
});

for (const [name, invalid] of Object.entries({
  incomplete: { partial: true }, truncated: { _truncated: true }, empty: { items: [], deleted: 0, unfollowed: 0 },
  mismatch: { unfollowed: 2 }, missing: { receipt_incomplete: true }, foreign: { account_uid: "101" },
  noTag: { partition_tagid: "" }, duplicate: { items: [copy, member, { ...member, status: "protected" }] },
  changed: { added: [copy] }, unsafe: { items: [{ ...copy, reason: "unowned" }, member] },
  malformed: { items: [copy, { ...member, uid: '<img src=x onerror="alert(0)">' }] },
})) {
  test(`${name} receipt cannot enable cleanup`, async ({ page }) => {
    await setup(page, invalid);
    await page.locator(dry).click();
    if (name === "foreign") {
      await expect(page.locator("[data-cleanup-hint]")).toContainText("账号已切换");
      await expect(page.locator(report)).toBeHidden();
    } else {
      await expect(page.locator(report)).toBeVisible();
    }
    await expect(page.locator(run)).toBeDisabled();
    await expect(page.locator(report + " img")).toHaveCount(0);
  });
}

test("protect a source author without retyping the UID or sending another request", async ({ page }) => {
  const { bodies } = await setup(page);
  const input = page.locator("#cleanup-whitelist");
  await input.fill("753");
  await page.locator(dry).click();
  await page.locator(".cleanup-post [data-protect-uid]").press("Enter");
  await expect(input).toHaveValue("753," + uid);
  await expect(page.locator(dry)).toBeFocused();
  await expect(page.locator(run)).toBeDisabled();
  await expect(page.locator(report)).toBeHidden();
  expect(bodies).toHaveLength(1);
  await page.locator(dry).click();
  await expect.poll(() => bodies.length).toBe(2);
  expect(bodies[1].params).toMatchObject({ dry_run: true, white_list: "753," + uid });
  await expect(page.locator(report)).toBeVisible();
  await expect(page.locator(run)).toBeDisabled();
  await expect(page.locator("[data-cleanup-hint]")).toContainText("无法核实");
});
