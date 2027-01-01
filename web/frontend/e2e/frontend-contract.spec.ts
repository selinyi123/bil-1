import { expect, test } from "@playwright/test";
import { gotoOverview, setE2EState } from "./helpers";

async function openSettings(page: import("@playwright/test").Page) {
  await page.locator("[data-section='settings']").click();
  await expect(page.locator("#section-settings")).toHaveClass(/active/);
}

async function openSources(page: import("@playwright/test").Page) {
  await page.locator("[data-section='sources']").click();
  await expect(page.locator("#section-sources")).toHaveClass(/active/);
}

test.describe("Frontend contract safety", () => {
  test("a missing write receipt shows confirmed steps without a retry button", async ({ page, request }) => {
    await page.clock.install();
    await setE2EState(request, { account: "logged_in", llm: "ready" });
    await page.addInitScript(() => {
      Object.defineProperty(window, "EventSource", { value: undefined, configurable: true });
    });
    await gotoOverview(page);
    await page.locator("[data-section='activities']").click();
    const participate = page.locator("[data-action='participate'][data-dynamic-id]:visible").first();
    await expect(participate).toBeVisible();
    const id = await participate.getAttribute("data-dynamic-id");
    let submitted = false;
    await page.route("**/api/jobs", async (route) => {
      submitted = true;
      await route.fulfill({ json: { ok: true, job: { id: 9902, state: "running", action: "participate" } } });
    });
    await page.route("**/api/jobs/9902", async (route) => {
      if (!submitted) return route.continue();
      await route.fulfill({ json: {
        id: 9902, state: "error", action: "participate", message: "写入结果未知，未自动重发",
        finished_at: "2026-12-26T09:00:00Z",
        result: { dynamic_id: id, status: "failed", outcome_unknown: true, actions: [
          { action: "follow", ok: false, extra: { state_unknown: true } },
          { action: "repost", ok: true },
          { action: "comment", ok: false, extra: { outcome_unknown: true } },
        ] },
      } });
    });
    await participate.click();
    await expect(page.locator("#job-result-title")).toContainText("待核实");
    await expect(page.locator("#job-result-body")).toContainText("关注未执行");
    await expect(page.locator("#job-result-body")).toContainText("✓ 转发");
    await expect(page.locator("#job-result-body")).toContainText("评论待核实");
    await expect(page.locator("#job-result-hint")).toContainText("B 站");
    await expect(page.locator("#job-result-actions [data-failure-action='retry']")).toHaveCount(0);
    const source = page.locator("#job-result-body").getByRole("link", { name: /原动态/ });
    await page.mouse.move(0, 0);
    await source.focus();
    await page.clock.runFor(4000);
    await expect(source).toBeFocused();
    await page.keyboard.press("Tab");
    await page.clock.runFor(4000);
    await expect(page.locator("#job-result-banner")).toBeHidden();
  });

  test("cleanup preview keeps manual follows and sends an explicit dry run", async ({ page, request }) => {
    await setE2EState(request, { account: "logged_in", llm: "ready" });
    await gotoOverview(page);
    const panel = page.locator(".extra-tools-panel");
    await expect(panel).toContainText("手动关注");
    await panel.locator("#cleanup-whitelist").fill("123，456");
    let requestBody: unknown;
    await page.route("**/api/jobs", async (route) => {
      requestBody = route.request().postDataJSON();
      await route.fulfill({ json: { ok: true, job: {
        id: 9903, state: "success", action: "clear_follows", message: "预演完成", result: { dry_run: true },
      } } });
    });
    await panel.locator("[data-extra-tool='clear_dry']").click();
    await expect.poll(() => requestBody).toMatchObject({
      action: "clear_follows", params: { white_list: "123,456", dry_run: true },
    });
    await panel.locator("#cleanup-delete-dynamic").uncheck();
    await expect(panel.locator("#cleanup-max-days")).toBeDisabled();
    await expect(panel.locator("#cleanup-partition-name")).toBeVisible();
    await expect(panel.locator("[data-cleanup-scope]")).toContainText("只清理临时关注");
    await panel.locator("#cleanup-delete-dynamic").check();
    await expect(panel.locator("#cleanup-max-days")).toBeEnabled();
  });

  test("notify config GET failure disables save instead of treating it as empty config", async ({ page, request }) => {
    await setE2EState(request, { account: "logged_in", llm: "ready" });
    await page.route("**/api/settings/notify", async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({
            error: { code: "INTERNAL", message: "temporary config read failure", detail: null },
          }),
        });
        return;
      }
      await route.continue();
    });

    await gotoOverview(page);
    await openSettings(page);

    const save = page.locator("[data-extra-save='notify']");
    await expect(save).toBeVisible({ timeout: 10_000 });
    await expect(save).toBeDisabled();
    await expect(page.locator("#extra-panel-notify [data-extra-load-error]")).toContainText(
      "保存已禁用",
    );
    await expect(page.locator("[data-extra-reload='notify']")).toBeVisible();
  });

  test("notification credentials use password inputs", async ({ page, request }) => {
    await setE2EState(request, { account: "logged_in", llm: "ready" });
    await gotoOverview(page);
    await openSettings(page);

    const token = page.locator(
      "[data-notify-channel='telegram'] [data-channel-field='bot_token']",
    );
    await expect(token).toBeVisible({ timeout: 10_000 });
    await expect(token).toHaveAttribute("type", "password");
    await expect(token).toHaveAttribute("autocomplete", "new-password");
  });

  test("logged-in users get an explicit add-account action", async ({ page, request }) => {
    await setE2EState(request, { account: "logged_in", llm: "ready" });
    await gotoOverview(page);

    await expect(page.locator("#sidebar-login")).toBeHidden();
    await expect(page.locator("#sidebar-add-account")).toBeVisible({ timeout: 10_000 });
    await expect(page.locator("#sidebar-add-account")).toHaveText("添加账号");
  });

  test("formal Settings and Data Sources sections own their configuration surfaces", async ({ page, request }) => {
    await setE2EState(request, { account: "logged_in", llm: "ready" });
    await page.route("**/api/settings/proxy", async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ok: true,
          uid: 999001,
          editable: true,
          effective_source: "account",
          effective_proxy: "http://proxy.example.com:8080",
          env_override: false,
          account_configured: true,
          account_proxy: "http://proxy.example.com:8080",
          global_configured: false,
          global_proxy: null,
        }),
      });
    });
    await page.route("**/api/source-settings", async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ok: true,
          ds8: { dynamic_ids: ["123456789012345678"], count: 1 },
          ds9: { tags: ["抽奖"], count: 1 },
          ds10: {
            entries: [
              {
                id: "a".repeat(64),
                kind: "https",
                display: "https://api.example.com/…?…",
              },
            ],
            count: 1,
            file_scope: "BINGGO_HOME",
          },
        }),
      });
    });

    await gotoOverview(page);

    // 操作工具不应被误归类为设置。
    await expect(page.locator("#section-overview .extra-tools-panel")).toBeVisible({ timeout: 10_000 });
    await expect(page.locator("#section-overview #extra-panel-logs")).toBeVisible();

    await openSettings(page);
    await expect(page.locator("#section-settings .participate-settings")).toBeVisible();
    await expect(page.locator("#section-settings #llm-settings-panel")).toBeVisible();
    await expect(page.locator("#section-settings #extra-panel-enhance")).toBeVisible();
    await expect(page.locator("#section-settings #extra-panel-notify")).toBeVisible();
    await expect(page.locator("#section-settings #settings-proxy-panel")).toBeVisible();
    await expect(page.locator("[data-proxy-effective]")).toHaveText("http://proxy.example.com:8080");
    await expect(page.locator("[data-proxy-input]")).toHaveAttribute("type", "password");

    await openSources(page);
    await expect(page.locator("#managed-source-settings")).toBeVisible();
    await expect(page.locator("[data-ds8-input]")).toHaveValue("123456789012345678");
    await expect(page.locator("[data-ds9-input]")).toHaveValue("抽奖");
    await expect(page.locator("[data-ds10-list]")).toContainText("https://api.example.com/…?…");
    await expect(page.locator("[data-ds10-list]")).toContainText("a".repeat(12));
    await expect(page.locator("[data-ds10-list]")).not.toContainText("a".repeat(13));
    await expect(page.locator("[data-ds10-input]")).toHaveAttribute("type", "password");
  });

  test("single activity participate renders success semantics over polling fallback", async ({ page, request }) => {
    await setE2EState(request, { account: "logged_in", llm: "ready" });
    // 本用例只 mock REST Job 契约，因此显式关闭 EventSource，验证产品真实支持的 polling fallback。
    await page.addInitScript(() => {
      Object.defineProperty(window, "EventSource", { value: undefined, configurable: true });
    });
    let posted: Record<string, any> | null = null;
    const joinedMessage = "五项操作均已完成";

    await page.route("**/api/jobs", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      posted = route.request().postDataJSON() as Record<string, any>;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ok: true, job: { id: 9901, state: "running", action: "participate" } }),
      });
    });
    await page.route("**/api/jobs/9901", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          id: 9901,
          state: "success",
          action: "participate",
          message: joinedMessage,
          progress_step: 5,
          progress_total: 5,
          finished_at: "2026-08-11T09:00:00Z",
          result: {
            dynamic_id: "123456789012345678",
            lottery_type: "转发抽奖",
            status: "joined",
            message: joinedMessage,
            action_text: "好运连连！",
            actions: [
              { action: "like", ok: true, detail: "已点赞" },
              { action: "follow", ok: true, detail: "已关注 uid=123" },
              { action: "favorite", ok: true, detail: "已收藏" },
              { action: "repost", ok: true, detail: "已转发 好运连连！" },
              { action: "comment", ok: true, detail: "已评论 type=17" },
            ],
          },
        }),
      });
    });

    await gotoOverview(page);
    await page.locator("[data-section='activities']").click();
    await expect(page.locator("#section-activities")).toHaveClass(/active/);

    // 桌面表格与移动卡片都会渲染同一个动作，测试只操作当前布局真正可见的副本。
    const participate = page.locator("[data-action='participate'][data-dynamic-id]:visible").first();
    await expect(participate).toBeVisible({ timeout: 10_000 });
    // 不写死 ID：断言发出去的就是这个按钮自己的活动，随种子数据变化仍成立。
    const expectedDynamicId = await participate.getAttribute("data-dynamic-id");
    await participate.click();

    await expect.poll(() => posted).not.toBeNull();
    const captured = posted as unknown as Record<string, any>;
    expect(captured.action).toBe("participate");
    expect(captured.params?.dynamic_id).toBe(expectedDynamicId);
    // 参与预演已移除：前端不得再发送 dry_run 参数
    expect(captured.params?.dry_run).toBeUndefined();

    await expect(page.locator("#job-result-banner")).toBeVisible({ timeout: 10_000 });
    await expect(page.locator("#job-result-eyebrow")).toHaveText("参与结果");
    await expect(page.locator("#job-result-title")).toHaveText("参与成功");
    await expect(page.locator("#job-result-summary")).toContainText("五项操作均已完成");
    await expect(page.locator("#job-result-body")).toContainText("点赞");
  });

});
