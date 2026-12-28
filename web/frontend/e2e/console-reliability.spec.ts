import { expect, test } from "@playwright/test";
import { gotoOverview, openActivities, setE2EState } from "./helpers";

test.beforeEach(async ({ request }) => {
  await setE2EState(request, { account: "logged_in", llm: "ready" });
});

test("keyboard opens one panel at a time and Escape returns focus", async ({ page }) => {
  await gotoOverview(page);
  for (const name of ["auto-dock", "log-dock"]) {
    const toggle = page.locator(`#${name}-toggle`);
    const panel = page.locator(`#${name}-panel`);
    await toggle.press("Enter");
    await expect(page.locator(`#${name}-collapse`)).toBeFocused();
    await expect(toggle).toHaveAttribute("aria-controls", `${name}-panel`);
    await expect(panel).toHaveAttribute("aria-hidden", "false");
    await page.keyboard.press("Escape");
    await expect(toggle).toBeFocused();
    await expect(panel).toHaveJSProperty("inert", true);
  }
  await page.locator("#auto-dock-toggle").click();
  await page.locator("#log-dock-toggle").click();
  await expect(page.locator("#auto-dock-panel")).toHaveAttribute("aria-hidden", "true");
  await page.locator("#page-title").click();
  await expect(page.locator("#log-dock-panel")).toHaveAttribute("aria-hidden", "true");
  await page.setViewportSize({ width: 390, height: 844 });
  const menu = page.locator("#sidebar-toggle");
  await expect(page.locator("#sidebar")).toHaveJSProperty("inert", true);
  await menu.press("Enter");
  await expect(page.locator("#sidebar .nav-item.active")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(menu).toBeFocused();
  await expect(menu).toHaveAttribute("aria-expanded", "false");
});

test("reconnect finishes the original job once and ignores delayed events", async ({ page }) => {
  await page.addInitScript(() => {
    const streams: EventTarget[] = [];
    Object.assign(window, { streams, EventSource: class extends EventTarget {
      constructor() { super(); streams.push(this); }
      close() {}
    } });
  });
  const emit = (name: string, data: object, index = 0) => page.evaluate(({ name, data, index }) => {
    const stream = (window as any).streams[index];
    if (name === "error") stream.onerror();
    else stream.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
  }, { name, data, index });
  let summaries = 0;
  page.on("request", r => { if (r.url().endsWith("/api/summary")) summaries++; });
  const job = { id: 771, action: "refresh_status", state: "running", message: "正在检查" };
  await page.route("**/api/jobs/771", route => route.fulfill({ json: job }));
  await gotoOverview(page);
  await expect.poll(() => page.evaluate(() => (window as any).streams.length)).toBe(1);
  await emit("job.snapshot", job);
  await expect(page.locator("#job-message")).toHaveText(job.message);
  await expect(page.locator("#log-dock-toggle")).toHaveAttribute("aria-expanded", "false");
  await emit("job.log", { id: 770, chunk: "旧任务" });
  await expect(page.locator("#job-log")).not.toContainText("旧任务");
  await emit("error", {});
  await expect(page.locator("#connection-status")).toContainText("重连");
  await expect.poll(() => page.evaluate(() => (window as any).streams.length), { timeout: 8000 }).toBe(2);
  const done = { ...job, state: "success", message: "完成检查", log: "已结束" };
  await emit("job.snapshot", done, 1);
  await emit("job.terminal", { ...done, finished_at: "2026-12-27T10:00:00Z" }, 1);
  await emit("job.progress", { id: job.id, message: "过期" }, 1);
  await emit("job.created", { ...job, id: 772 });
  await expect(page.locator("#job-message")).toHaveText(done.message);
  await expect(page.locator("#connection-status")).toContainText("实时");
  await expect.poll(() => summaries).toBe(2);
  await emit("job.created", { ...job, id: 772, message: "新任务" }, 1);
  await emit("job.terminal", done, 1);
  await expect(page.locator("#job-message")).toHaveText("新任务");
  await expect(page.locator("#job-log")).toBeEmpty();
});

test("reconnecting to a newer terminal job releases the old button and updates the history", async ({ page }) => {
  await page.addInitScript(() => {
    Object.assign(window, { EventSource: class extends EventTarget {
      constructor() { super(); Object.assign(window, { events: this }); }
      close() {}
    } });
  });
  const job = { id: 785, action: "refresh_status", state: "running", message: "本地检查" };
  const newer = { ...job, id: 786, state: "success", message: "下一次刷新完成" };
  const stopped = { ...job, state: "interrupted", message: "进程退出，任务中断" };
  let recovered = false;
  await page.route("**/api/jobs", route => route.fulfill({ json: { ok: true, job } }));
  await page.route("**/api/jobs/785", route => route.fulfill({ json: recovered ? stopped : job }));
  await page.route("**/api/jobs/recent?*", route => route.fulfill({ json: { jobs: recovered ? [newer, stopped] : [job] } }));
  await gotoOverview(page);
  await expect(page.locator("#account-hero")).toContainText("连接已通过");
  const start = page.locator('#section-overview [data-action="refresh_status"]');
  await start.click();
  await expect(page.locator("#progress-banner")).toBeVisible();
  for (const width of [1366, 390]) {
    await page.setViewportSize({ width, height: 850 });
    await page.evaluate(() => scrollTo(0, 0));
    const gap = await page.evaluate(() => document.querySelector("#account-hero")!.getBoundingClientRect().top -
      document.querySelector("#progress-banner")!.getBoundingClientRect().bottom);
    expect.soft(gap, "progress should not cover the account").toBeGreaterThanOrEqual(0);
  }
  recovered = true;
  await page.evaluate(next => (window as any).events.dispatchEvent(
    new MessageEvent("job.snapshot", { data: JSON.stringify(next) })), newer);
  await expect(page.locator("#job-message")).toContainText(newer.message);
  await expect(start).toBeEnabled();
  await expect(start).not.toHaveAttribute("aria-busy", "true");
  await expect(page.locator("#history-list [data-job-id='785']")).toContainText("已中断");
  await expect(page.locator("#history-list [data-job-id='786']")).toContainText("已完成");
});

test("dismissed QR login only cancels the login displayed in this tab", async ({ page, request }) => {
  await setE2EState(request, { account: "logged_out", llm: "not_ready" });
  await page.addInitScript(() => Object.defineProperty(window, "EventSource", { value: undefined }));
  const job = { id: 804, state: "running", action: "login", result: { qrcode_refreshed_at: 4 } };
  const cancel: string[] = [];
  const images: string[] = [];
  await page.route("**/api/jobs", route => route.fulfill({ json: { ok: true, job } }));
  await page.route("**/api/jobs/804", route => route.fulfill({ json: job }));
  await page.route("**/api/jobs/current", route => route.fulfill({ json: { state: "idle" } }));
  await page.route("**/api/login/qrcode?*", route => {
    images.push(new URL(route.request().url()).searchParams.get("job_id") || "");
    return route.fulfill({ status: 404 });
  });
  await page.route("**/api/jobs/cancel**", route => {
    cancel.push(new URL(route.request().url()).searchParams.get("job_id") || "");
    return route.fulfill({ json: { ok: true, job: { ...job, state: "cancelled" } } });
  });
  await gotoOverview(page);
  await page.locator("#sidebar-login").click();
  await expect.poll(() => images).toEqual(["804", "804"]);
  await page.keyboard.press("Escape");
  await expect.poll(() => cancel).toEqual(["804"]);
  await expect(page.locator("#log-dock-status")).toHaveText("已取消");
  await expect(page.locator("#sidebar-login")).toBeEnabled();
});

test("an immediate login result releases add-account and updates the pool", async ({ page }) => {
  let added = false;
  await page.route("**/api/accounts", r => r.fulfill({ json: {
    accounts: [{ uid: "999001", active: true }, ...(added ? [{ uid: "999002", active: false }] : [])],
  } }));
  await page.route("**/api/jobs", r => {
    added = true;
    return r.fulfill({ json: { ok: true, job: { id: 819, action: "login", state: "success", message: "扫码成功" } } });
  });
  await gotoOverview(page);
  const add = page.locator("#sidebar-add-account");
  await add.click();
  await expect(page.locator("#account-pool-panel")).toContainText("999002");
  await expect(add).toBeEnabled();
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
  await openActivities(page);
  await expect(page.locator("#triple-participate-btn")).toBeDisabled();
  await expect(page.locator("#triple-participate-targets")).not.toContainText("E2E 互动抽奖奖品");
});

test("refreshing settings also refreshes participation availability without reloading the tab", async ({ page }) => {
  let tested = false;
  await page.route(/\/api\/settings(?:\?.*)?$/, async route => {
    const response = await route.fetch();
    const settings = await response.json();
    settings.llm.test_passed = tested;
    await route.fulfill({ response, json: settings });
  });
  await gotoOverview(page);
  await expect(page.locator("#account-hero")).toContainText("LLM已配置");
  await expect(page.locator("#account-hero")).toContainText("连接未测试");
  await openActivities(page);
  const triple = page.locator("#triple-participate-btn");
  await expect(page.locator("#activities-body")).toContainText("E2E 互动抽奖奖品");
  await expect(triple).toBeDisabled();
  for (const ready of [true, false]) {
    tested = ready;
    await page.locator("#sidebar-refresh-account").click();
    await expect(page.locator("#sidebar-refresh-account")).toBeEnabled();
    await expect(triple).toBeEnabled({ enabled: ready });
    await expect(page.locator("#account-hero")).toContainText(ready ? "连接已通过" : "连接未测试");
  }
});

test("refresh steps retain the scheduler's active and completed states", async ({ page }) => {
  let finished = false;
  const steps = ["一键更新活动链接", "更新监控用户动态", "刷新任务状态"]
    .map((label, index) => ({ index, label, status: ["done", "active", "pending"][index] }));
  await page.route("**/api/auto/status", r => r.fulfill({ json: {
    state: "running", refresh_batch_key: finished ? "2026-12-28-00" : null,
    started_at: "2026-12-27 18:29:40", rotate_accounts: true,
    current_phase: finished ? "等待下一刻度" : "等待结束：更新监控用户动态",
    job_probe: finished ? { job_state: "success", job_attention: "partial", job_label: "刷新任务状态" } : {},
    refresh_pipeline: { active: !finished, step_index: finished ? -1 : 1, steps },
  } }));
  await gotoOverview(page);
  await expect(page.locator("#connection-status")).toHaveText("实时更新");
  await page.locator("#auto-dock-toggle").click();
  const rows = page.locator("#auto-dock-pipeline .auto-dock-step");
  await expect(page.locator("#auto-dock-status")).toContainText("12-27 18:29 启动");
  await expect(page.locator("#auto-dock-mode")).toHaveText("多账号轮转");
  await expect(page.locator(".auto-dock-pipeline-block")).toHaveClass(/is-active/);
  await expect(rows.nth(1)).toContainText("更新监控用户动态");
  expect(await rows.evaluateAll(nodes => nodes.map(n => n.getAttribute("data-status"))))
    .toEqual(["done", "active", "pending"]);
  await expect(rows.nth(1)).toHaveAttribute("aria-current", "step");
  await page.keyboard.press("Escape");
  finished = true;
  steps.forEach((step, i) => { step.status = ["done", "skipped", "partial"][i]; });
  await page.locator("#auto-dock-toggle").click();
  await expect(page.locator(".auto-dock-pipeline-note")).toContainText("12-28 00:00");
  await expect(page.locator("#auto-dock-scheduler")).toHaveText("等待下次执行");
  await expect(page.locator(".auto-dock-step-state")).toHaveText(["已完成", "已跳过", "部分完成"]);
  await expect(page.locator("#auto-dock-job")).toHaveText("部分完成 · 刷新任务状态");
  await expect(page.locator("#auto-dock-job")).toHaveAttribute("data-tone", "warning");
});

test("hidden auto countdown pauses and resumes on the next slot without posting", async ({ page }) => {
  let reads = 0;
  let resuming = false;
  const writes: string[] = [];
  await page.clock.install();
  await page.route("**/api/auto/status", r => {
    reads++;
    return r.fulfill({ json: {
      state: "running", server_now_unix: 1800000000,
      next_slot: { at_unix: 1800000000 + (resuming ? 180 : 8), hint: resuming ? "下一刻度" : "当前刻度" },
    } });
  });
  page.on("request", r => { if (r.method() !== "GET") writes.push(new URL(r.url()).pathname); });
  await gotoOverview(page);
  await expect(page.locator("#connection-status")).toHaveText("实时更新");
  await page.locator("#auto-dock-toggle").click();
  await expect(page.locator("#auto-dock-hint")).toHaveText("当前刻度");
  const before = reads;
  await page.evaluate(() => {
    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    document.dispatchEvent(new Event("visibilitychange"));
    const counter = { changes: 0 };
    const watch = new MutationObserver(changes => { counter.changes += changes.length; });
    for (const id of ["auto-dock-countdown", "auto-dock-toggle-meta"]) {
      watch.observe(document.getElementById(id)!, { childList: true, characterData: true, subtree: true });
    }
    Object.assign(window, { counter });
  });
  await page.clock.runFor(12000);
  expect(await page.evaluate(() => (window as any).counter.changes)).toBe(0);
  expect(reads).toBe(before);
  resuming = true;
  await page.evaluate(() => {
    Reflect.deleteProperty(document, "hidden");
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect(page.locator("#auto-dock-hint")).toHaveText("下一刻度");
  await expect(page.locator("#auto-dock-countdown")).not.toHaveText("00:00");
  expect(reads).toBe(before + 1);
  expect(writes).toEqual([]);
});

test("automatic receipts distinguish partial results and quiet skips from real failures", async ({ page }) => {
  await page.addInitScript(() => {
    Object.assign(window, { EventSource: class extends EventTarget {
      constructor() { super(); Object.assign(window, { stream: this }); }
      close() {}
    } });
  });
  await gotoOverview(page);
  await expect.poll(() => page.evaluate(() => Boolean((window as any).stream))).toBe(true);
  await expect(page.locator("#activities-cards > *").first()).toBeAttached();
  const probes: string[] = [];
  page.on("request", r => {
    const path = new URL(r.url()).pathname;
    if (["/api/account", "/api/account/extras", "/api/settings"].includes(path) || r.method() !== "GET") probes.push(path);
  });
  const end = async (id: number, payload: object) => {
    const finished = page.waitForResponse(r => new URL(r.url()).pathname === "/api/activities");
    await page.evaluate(data => {
      (window as any).stream.dispatchEvent(new MessageEvent("job.terminal", { data: JSON.stringify(data) }));
    }, { id, source: "auto", account_uid: "999001", action: "refresh_watch", state: "error", ...payload });
    await finished;
  };
  await end(5710, { action: "participate_triple", state: "success", result: { skipped: true, from_auto: true } });
  expect(probes).toEqual([]);
  await end(5711, { attention: "partial", message: "更新了两条动态", result: { partial_failure: true } });
  const warning = page.locator(".toast-warning");
  await expect(warning).toContainText("部分完成");
  await expect(page.locator("#log-dock-status")).toHaveText("部分完成");
  await expect(page.locator("#log-dock-status")).toHaveClass(/is-warning/);
  await expect(warning.locator(".toast-action-btn")).toHaveCount(0);
  await warning.locator(".toast-close").click();
  await page.locator("#auto-dock-toggle").click();
  await end(5712, { state: "success", attention: "partial", result: { sources_failed: 1 } });
  await end(5713, { state: "success", message: "状态已刷新" });
  await expect(page.locator(".toast")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await end(5714, { message: "本次刷新失败", attention: "error" });
  await expect(page.locator(".toast-error")).toContainText("本次刷新失败");
  await expect(page.locator(".toast-action-btn")).toHaveCount(0);
  await expect(page.locator("#log-dock-status")).toHaveText("失败");
  await page.locator(".toast-error .toast-close").click();
  await end(5715, { state: "success", attention: "unknown", message: "仍有操作需要核对" });
  await expect(page.locator("#log-dock-status")).toHaveText("待核实");
  await expect(page.locator(".toast-warning")).toContainText("请先到 B 站核对");
  await expect(page.locator(".toast-success, .toast-action-btn")).toHaveCount(0);
  await warning.locator(".toast-close").click();
  await end(5716, { state: "success", attention: "incomplete", message: "本机记录不完整，已更新 2 条。",
    result: { receipt_incomplete: true } });
  await expect(page.locator("#log-dock-status")).toHaveText("记录不全");
  await expect(warning).toContainText("磁盘空间");
  await expect(page.locator(".toast-success, .toast-action-btn")).toHaveCount(0);
  expect(probes).toEqual([]);
});

test("scheduled participation is explicit and rotation resets after stopping", async ({ page }) => {
  let running = false;
  const starts: object[] = [];
  const status = () => ({
    state: running ? "running" : "idle", rotate_accounts: running,
    logs: [{ ts: "2026-12-27T12:30:00", message: "已有任务在运行，跳过本次" }],
  });
  await page.route("**/api/auto/status", r => r.fulfill({ json: status() }));
  await page.route("**/api/auto/start", r => {
    starts.push(r.request().postDataJSON());
    running = true;
    return r.fulfill({ json: status() });
  });
  await page.route("**/api/auto/stop", r => {
    running = false;
    return r.fulfill({ json: status() });
  });
  await gotoOverview(page);
  await expect(page.locator("#connection-status")).toHaveText("实时更新");
  await page.locator("#auto-dock-toggle").click();
  await expect(page.locator(".auto-dock-hero")).toBeHidden();
  await expect(page.locator(".extra-schedule-item")).toHaveCount(3);
  await expect(page.locator("#auto-dock-panel")).not.toContainText("撞车即停");
  await page.locator("#auto-dock-rotate").check();
  await page.locator("#auto-dock-start").click();
  const dialog = page.locator("#app-confirm-modal");
  await expect(dialog).toContainText("实际参与");
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(page.locator("#auto-dock-panel")).toBeVisible();
  expect(starts).toEqual([]);
  await page.locator("#auto-dock-start").click();
  await page.locator("#app-confirm-yes").click();
  await expect(page.locator("#auto-dock-rotate")).toBeDisabled();
  expect(starts).toEqual([{ rotate_accounts: true }]);
  await page.locator("#auto-dock-stop").click();
  await page.locator("#app-confirm-yes").click();
  await expect(page.locator("#auto-dock-rotate")).toBeEnabled();
  await expect(page.locator("#auto-dock-rotate")).not.toBeChecked();
  await page.locator("#auto-dock-panel summary").click();
  await expect(page.locator("#auto-log-list")).toContainText("跳过本次");
});

test("a delayed job receipt cannot undo a terminal event or overwrite a settings edit", async ({ page }) => {
  let finishPost!: () => void;
  const hold = new Promise<void>(resolve => { finishPost = resolve; });
  const job = { id: 1091, action: "refresh_status", state: "running" };
  let posted = false;
  await page.route("**/api/jobs", async route => {
    posted = true;
    await hold;
    await route.fulfill({ json: { ok: true, job } });
  });
  await page.addInitScript(() => {
    Object.assign(window, { EventSource: class extends EventTarget {
      constructor() { super(); Object.assign(window, { events: this }); }
      close() {}
    } });
  });
  await gotoOverview(page);
  await expect(page.locator("#stats-grid > *").first()).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean((window as any).events))).toBe(true);
  await page.locator('[data-section="settings"]').click();
  await page.locator("#llm-model-name-input").fill("我的未保存修改");
  await page.locator('[data-section="overview"]').click();
  await page.locator('#section-overview [data-action="refresh_status"]').click();
  await expect.poll(() => posted).toBe(true);
  const probes: string[] = [];
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (["/api/account", "/api/account/extras", "/api/settings"].includes(path)) probes.push(path);
  });
  const reloaded = page.waitForResponse(r => new URL(r.url()).pathname === "/api/activities");
  await page.evaluate(job => {
    for (const [name, value] of Object.entries({
      "job.snapshot": { state: "idle" },
      "job.created": job,
      "job.terminal": { ...job, state: "success", message: "终态已送达" },
    })) (window as any).events.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(value) }));
  }, job);
  const received = page.waitForResponse(r => r.url().endsWith("/api/jobs"));
  finishPost();
  await Promise.all([received, reloaded]);
  await expect(page.locator("#job-message")).toHaveText("终态已送达");
  await expect(page.locator('#section-overview [data-action="refresh_status"]')).toBeEnabled();
  expect(probes).toEqual([]);
  await page.locator("#sidebar-refresh-account").click();
  await expect(page.locator("#sidebar-refresh-account")).toBeEnabled();
  expect(probes).toContain("/api/settings");
  await expect(page.locator("#llm-model-name-input")).toHaveValue("我的未保存修改");
});

test("prize checks and cleanup release their own button after a running receipt", async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(window, "EventSource", { value: undefined }));
  let job = { id: 2950, state: "running", action: "check_prize" };
  await page.route("**/api/jobs", r => {
    job = { ...job, id: job.id + 1, action: r.request().postDataJSON().action };
    return r.fulfill({ json: { ok: true, job } });
  });
  await page.route(/\/api\/jobs\/295\d$/, r => r.fulfill({
    json: { ...job, state: "success", message: "完成 " + job.id },
  }));
  await gotoOverview(page);
  await expect(page.locator("#sidebar-account-card")).toContainText("999001");
  await page.locator("#check-prize-push").uncheck();
  for (const [index, tool] of ["check_prize", "clear_dry", "check_prize"].entries()) {
    const button = page.locator(`[data-extra-tool="${tool}"]`);
    await button.click();
    await expect(page.locator("#job-message")).toContainText("完成 " + (2951 + index));
    await expect(button).toBeEnabled();
    await expect(page.locator('[data-source-setting-action="add-ds10"]')).toBeEnabled();
  }
  await page.route("**/api/jobs", r => r.abort());
  await page.locator('[data-extra-tool="check_prize"]').click();
  await expect(page.locator(".toast").last()).toContainText("请先核实");
});

test("a lost participation start response never offers to replay a write", async ({ page }) => {
  let starts = 0;
  await page.route("**/api/jobs", r => { starts++; return r.abort(); });
  await gotoOverview(page);
  await openActivities(page);
  await page.locator('[data-action="participate"]:visible').first().click();
  await expect(page.locator(".toast").last()).toContainText("请先核实");
  await expect(page.locator(".toast-action-btn").filter({ hasText: "重试" })).toHaveCount(0);
  expect(starts).toBe(1);
});

test("the console stays usable when the first summary fetch fails", async ({ page }) => {
  await page.route("**/api/summary", r => r.fulfill({ status: 503, json: {} }), { times: 1 });
  await gotoOverview(page);
  await expect(page.locator("#connection-status")).toHaveText("实时更新");
  await expect(page.locator("#stats-grid [data-stat-key=total]")).toContainText("3");
  await openActivities(page);
  await expect(page.locator("#activities-body [data-dynamic-id]").first()).toBeVisible();
});

test("log viewer renders structured entries and never broadens an invalid job filter", async ({ page }) => {
  const queries: string[] = [];
  await page.route("**/api/diagnostics/logs**", route => {
    queries.push(new URL(route.request().url()).searchParams.get("job_id") || "all");
    return route.fulfill({ json: { count: 1, lines: [{
      ts: "2026-12-27T02:30:00Z", level: "WARNING", job_id: 943, logger: "binggo.sources",
      msg: "没有找到新链接 <b>原文</b>", extra: { ignored: "internal-only" },
    }] } });
  });
  await gotoOverview(page);
  const filter = page.locator("#extra-log-job");
  const output = page.locator("[data-extra-log-output]");
  const refresh = page.locator('[data-extra-log="refresh"]');
  await filter.fill("#943");
  await refresh.click();
  await expect(output).toContainText("没有找到新链接 <b>原文</b>");
  await expect(output).toContainText("WARNING");
  await expect(output).toContainText("#943");
  await expect(output).not.toContainText("internal-only");
  expect(queries).toEqual(["943"]);
  await filter.fill("94.3");
  await refresh.click();
  await expect(page.locator("[data-extra-log-empty]")).toContainText("正整数");
  await expect(output).toBeHidden();
  expect(queries).toEqual(["943"]);
});

test("local checks show every finding in priority order, recover from bad reads and copy only on request", async ({ page }) => {
  const home = "D:/local/checks";
  const healthy = { ok: true, version: "fixture", runtime: "dev", user_home: home, data_dir: home + "/data", findings: [] };
  let response: any = { ...healthy, findings: [
    { severity: "warning", message: "请检查文件权限", path: "internal-only" },
    { severity: "info", message: "本机提示" },
    { severity: "error", message: "检查 <b>绑定地址</b>" },
  ] };
  await page.addInitScript(() => Object.defineProperty(navigator, "clipboard", {
    value: { writeText: (s: string) => {
      if ((window as any).copied) throw new Error("clipboard unavailable");
      (window as any).copied = s;
    } },
  }));
  await page.route("**/api/runtime", r => response ? r.fulfill({ json: response }) : r.abort());
  await gotoOverview(page);
  const alert = page.locator("#runtime-alert");
  const hint = page.locator("#runtime-health-hint");
  const copy = page.locator("#copy-user-dir");
  const refresh = page.locator("#refresh-runtime");
  await expect(alert).toContainText("2 项");
  await alert.click();
  await expect(page.locator("#runtime-title")).toBeFocused();
  const items = page.locator("#runtime-findings li");
  await expect(items).toHaveCount(3);
  await expect(items.first()).toContainText("检查 <b>绑定地址</b>");
  await expect(items.last()).toContainText("本机提示");
  await expect(page.locator("#runtime-findings")).not.toContainText("internal-only");
  expect(await page.evaluate(() => (window as any).copied)).toBeUndefined();
  await copy.click();
  await expect.poll(() => page.evaluate(() => (window as any).copied)).toBe(home);
  await copy.click();
  await expect(page.locator("#runtime-home")).toBeFocused();
  await expect(page.locator("#runtime-home")).toHaveJSProperty("selectionEnd", home.length);
  for (response of [null, { ...healthy, findings: [null] }]) {
    await refresh.click();
    await expect(hint).toContainText("未完成");
    await expect(copy).toBeDisabled();
    await expect(refresh).toBeEnabled();
  }
  response = healthy;
  await refresh.click();
  await expect(hint).toContainText("未发现异常");
  await expect(items).toHaveCount(0);
  await expect(alert).toBeHidden();
  await expect(copy).toBeEnabled();
});

test("recent jobs reveal only the selected result and explain issues without resubmitting", async ({ page }) => {
  const base = { action: "refresh_status", state: "success", source: "ui", account_uid: "42",
    started_at: 1798000000, finished_at: 1798000030, attention: "", label: "刷新状态" };
  const jobs = [
    { ...base, id: 33, label: "最新任务" },
    { ...base, id: 32, label: "三连参与", state: "error", attention: "unknown", action: "participate_triple" },
    { ...base, id: 31, label: "更新活动", source: "auto", attention: "partial", action: "refresh_all" },
    { ...base, id: 30 }, { ...base, id: 29 },
  ];
  const reads: string[] = [], writes: string[] = [];
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/jobs") && request.method() !== "GET") writes.push(path);
  });
  await page.route("**/api/jobs/recent**", r => r.fulfill({ json: { jobs } }));
  await page.route(/\/api\/jobs\/\d+$/, r => {
    const id = r.request().url().split("/").pop()!;
    reads.push(id);
    if (id === "33") return r.fulfill({ json: { ...jobs[0], attention: "incomplete",
      finished_at: base.started_at, message: "本机记录不完整。已更新 2 条。", result: { receipt_incomplete: true } } });
    const result = id === "31" ? { sources: [{ source_id: "DS-3", error: "检查失败" }] } : { outcome_unknown: true };
    return r.fulfill({ json: { ...jobs.find(j => j.id === Number(id)), message: "记录 " + id,
      log: "<b>按原样显示</b>", result } });
  });
  await gotoOverview(page);
  const panel = page.locator("#recent-jobs");
  await expect(panel).toContainText("最新任务");
  await expect(panel.locator("[data-job-id]")).toHaveCount(4);
  await page.locator("#history-more").click();
  await expect(panel.locator("[data-job-id]")).toHaveCount(5);
  await page.locator("#history-attention").click();
  await expect(panel.locator("[data-job-id]")).toHaveCount(2);
  expect(reads).toEqual([]);
  const unknown = panel.locator('[data-job-id="32"]');
  await unknown.click();
  const detail = page.locator("#history-detail");
  await expect(detail).toContainText("记录 32");
  await expect(detail).toContainText("核实");
  await expect(detail).toContainText("<b>按原样显示</b>");
  await expect(detail.locator("b")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(unknown).toBeFocused();
  await panel.locator('[data-job-id="31"]').click();
  await expect(detail).toContainText("DS-3");
  await expect(detail).toContainText("定时");
  await expect(detail).not.toContainText("记录 32");
  await page.keyboard.press("Escape");
  await page.locator("#history-attention").click();
  await panel.locator('[data-job-id="33"]').click();
  await expect(page.locator("#history-message")).toHaveText("已完成 · 本机记录不完整。已更新 2 条。");
  await expect(page.locator("#history-meta")).toContainText("不足 1 秒");
  await expect(page.locator("#history-advice")).toContainText("避免重复提交");
  expect(reads).toEqual(["32", "31", "33"]);
  expect(writes).toEqual([]);
});

test("participation receipts show exact platform links and separate missing, skipped and uncertain steps", async ({ page }) => {
  const source = "1100000000000000001", copy = "1100000000000000002", other = "1100000000000000003";
  const jobs = [
    { id: 66, action: "participate_triple", label: "三连参与", account_uid: "42", state: "error", attention: "unknown" },
    { id: 65, action: "participate", label: "参与活动 " + other, account_uid: "43", state: "cancelled", attention: "partial" },
    { id: 64, action: "participate", label: "参与活动", account_uid: "43", state: "interrupted", attention: "interrupted" },
    { id: 63, action: "participate", label: "互动抽奖", account_uid: "42", state: "success", attention: "" },
  ];
  const completed = [
    { dynamic_id: source, activity_title: "抽奖 <b>原文</b>", lottery_type: "转发抽奖", status: "failed",
      receipt_incomplete: true, outcome_unknown: true, actions: [
        { action: "like", ok: true, extra: { skipped: true } },
        { action: "follow", ok: false, extra: { state_unknown: true } },
        { action: "repost", ok: true, extra: { created_dynamic_id: copy } },
        { action: "comment", ok: false, extra: { outcome_unknown: true } },
      ] },
    { dynamic_id: other, lottery_type: "预约抽奖", status: "joined",
      actions: [{ action: "follow", ok: true }, { action: "reserve", ok: true }] },
  ];
  const results = [
    { completed, outcome_unknown: true, receipt_incomplete: true },
    { dynamic_id: other, status: "failed", actions: [
      { action: "repost", ok: true, extra: { created_dynamic_id: '123" onclick="alert(1)' } }] },
    { dynamic_id: source },
    { dynamic_id: source, lottery_type: "互动抽奖", status: "joined", _truncated: true, actions: [
      ...["like", "follow", "favorite", "repost"].map(action => ({ action, ok: true })),
      { action: "comment", ok: false, extra: { optional: true } }] },
  ];
  const writes: string[] = [];
  page.on("request", req => {
    if (req.url().includes("/api/jobs") && req.method() !== "GET") writes.push(req.url());
  });
  await page.route("**/api/jobs/recent**", r => r.fulfill({ json: { jobs } }));
  await page.route(/\/api\/jobs\/\d+$/, r => {
    const i = jobs.findIndex(j => r.request().url().endsWith("/" + j.id));
    return r.fulfill({ json: { ...jobs[i], result: results[i], message: i === 1 ? "任务已取消" : "", log: "本机日志" } });
  });
  await page.setViewportSize({ width: 360, height: 740 });
  await gotoOverview(page);
  const detail = page.locator("#history-detail");
  await page.locator('[data-job-id="66"]').click();
  const first = detail.locator(".participation-result-item").first();
  await expect(first).toContainText("抽奖 <b>原文</b>");
  await expect(first.locator("b")).toHaveCount(0);
  for (const label of ["点赞已跳过", "关注未执行", "✓ 转发", "评论待核实", "本机记录不完整"]) {
    await expect(first).toContainText(label);
  }
  for (const id of [source, copy, other]) {
    const link = detail.getByRole("link", { name: new RegExp(id) });
    await expect(link).toHaveAttribute("href", "https://www.bilibili.com/opus/" + id);
    await expect(link).toHaveAttribute("rel", /noreferrer/);
  }
  await expect(detail.locator(".participation-result-item").last()).toContainText("✓ 预约");
  await expect(detail.locator("#history-log")).toBeHidden();
  await detail.locator("summary").press("Enter");
  await expect(detail.locator("#history-log")).toHaveText("本机日志");
  await expect(detail.locator("#history-log")).toBeVisible();
  expect(await detail.locator(".confirm-panel").evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBeTruthy();
  await page.keyboard.press("Escape");
  await page.locator('[data-job-id="65"]').click();
  await expect(detail).toContainText("已取消");
  await expect(detail.locator("#history-message")).not.toHaveText(/已取消.*已取消/);
  await expect(detail.locator("#history-title")).not.toContainText(other);
  await expect(detail.locator("#history-log")).toBeHidden();
  await expect(detail).toContainText("✓ 转发");
  await expect(detail.getByRole("link")).toHaveCount(1);
  await expect(detail).not.toContainText(copy);
  await page.keyboard.press("Escape");
  await page.locator('[data-job-id="64"]').click();
  await expect(detail).toContainText("没有步骤回执");
  await expect(detail).not.toContainText("✓ 转发");
  await page.keyboard.press("Escape");
  await page.locator('[data-job-id="63"]').click();
  await expect(detail.locator(".participation-result-status")).toHaveText("已参与");
  await expect(detail).toContainText("评论受限");
  expect(writes).toEqual([]);
});

test("overview drill-down replaces stale filters and never participates", async ({ page }) => {
  const posts: string[] = [];
  page.on("request", r => { if (r.method() === "POST" && r.url().endsWith("/api/jobs")) posts.push(r.url()); });
  await gotoOverview(page);
  await openActivities(page);
  await page.locator("#filter-q").fill("旧条件");
  await page.locator('[data-filter-type="互动抽奖"]').click();
  await page.locator('[data-section="overview"]').click();
  await page.locator('button[data-stat-key="pending"]').click();
  await expect(page.locator("#section-activities")).toBeVisible();
  await expect(page.locator("#filter-q")).toHaveValue("");
  await expect(page.locator('[data-filter-status="未参加"]')).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator("#activities-body tr")).toHaveCount(2);
  await expect(page.locator("#activities-body")).toContainText("E2E 互动抽奖奖品");
  await page.locator("#reset-filters").click();
  await expect(page.locator("#activities-body tr")).toHaveCount(3);
  await page.locator('[data-section="overview"]').click();
  await page.locator('button[data-stat-key="active"]').click();
  await expect(page.locator("#filter-result-summary")).toContainText("进行中");
  await expect(page.locator("#activities-body tr")).toHaveCount(2);
  await page.locator('[data-filter-status="已结束"]').click();
  await expect(page.locator("#filter-result-summary")).not.toContainText("进行中");
  await expect(page.locator("#activities-body tr")).toHaveCount(1);
  expect(posts).toEqual([]);
});

test("mobile first screen has a usable activity and a failed search can recover in place", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await gotoOverview(page);
  const total = page.locator('[data-stat-key="total"]');
  await expect(total).toBeInViewport({ ratio: 1 });
  await total.click();
  const card = page.locator(".activity-card").first();
  await expect(card).toBeInViewport({ ratio: 1 });
  await page.route("**/api/activities?**", r => r.fulfill({ status: 503, json: {} }), { times: 1 });
  await page.locator("#filter-q").fill("转发");
  const retry = page.locator("#activities-cards").getByRole("button", { name: "重试" });
  await expect(retry).toBeVisible();
  await expect(page.locator("#triple-participate-btn")).toBeDisabled();
  await retry.click();
  await expect(card).toContainText("转发抽奖");
  await expect(page.locator("#filter-q")).toHaveValue("转发");
  await page.setViewportSize({ width: 320, height: 667 });
  await expect(page.locator("#reset-filters")).toBeInViewport();
  for (const selector of [".activities-panel", ".topbar", ".activity-card", ".filters"]) {
    expect(await page.locator(selector).first().evaluate(el => el.scrollWidth - el.clientWidth), selector).toBeLessThanOrEqual(1);
  }
});

test("tablet activities and narrow source controls stay within their cards", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 });
  await gotoOverview(page);
  await expect(page.locator("#recent-jobs .history-head")).toBeVisible();
  const overflow = () => page.evaluate(() =>
    Array.from(document.querySelectorAll(".view-section.active :is(.panel,.source-row,.table-wrap,.managed-source-card,.watch-layout)"))
      .filter(n => n.clientWidth && n.scrollWidth > n.clientWidth + 1)
      .map(n => n.className + " +" + (n.scrollWidth - n.clientWidth)));
  for (const width of [1191, 1190, 1024]) {
    await page.setViewportSize({ width, height: 768 });
    expect.soft(await overflow(), `overview at ${width}px`).toEqual([]);
  }
  await openActivities(page);
  await expect(page.locator('[data-action="participate"]:visible').first()).toBeVisible();
  expect.soft(await overflow()).toEqual([]);
  await page.locator('[data-section="sources"]').click();
  await expect(page.locator(".source-refresh-btn").first()).toBeVisible();
  await page.setViewportSize({ width: 320, height: 667 });
  await expect.poll(overflow).toEqual([]);
  const update = page.locator(".source-refresh-btn").first();
  expect(await update.evaluate(el => el.getBoundingClientRect().right)).toBeLessThan(320);
});

test("source drafts survive a different save, typing during save and navigating back", async ({ page }) => {
  let tags = ["福利"];
  let fail = false;
  await page.route("**/api/source-settings", r => r.fulfill({ json: fail ? {} : {
    ok: true, ds8: { dynamic_ids: [] }, ds9: { tags }, ds10: { entries: [] },
  } }));
  let release!: () => void;
  const saved = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/source-settings/ds9", async r => {
    tags = r.request().postDataJSON().tags;
    if (tags[0] === "话题一") await saved;
    await r.fulfill({ json: { ok: true, ds9: { tags } } });
  });
  await gotoOverview(page);
  const sources = page.locator('[data-section="sources"]');
  const ids = page.locator("[data-ds8-input]");
  const topics = page.locator("[data-ds9-input]");
  const save = page.locator('[data-source-setting-action="save-ds9"]');
  const refresh = page.locator('[data-managed-source="DS-9"] [data-action]');
  await sources.click();
  await expect(refresh).toBeVisible();
  await expect(topics).toHaveValue("福利");
  await ids.fill("123456789012345678");
  await topics.fill("话题一");
  await save.click();
  await expect.poll(() => tags).toEqual(["话题一"]);
  await topics.fill("话题二");
  release();
  await expect(save).toBeEnabled();
  await expect(ids).toHaveValue("123456789012345678");
  await expect(topics).toHaveValue("话题二");
  await expect(refresh).toBeDisabled();
  await expect(page.locator("[data-ds9-count]")).toContainText("未保存");
  await save.click();
  await expect(refresh).toBeEnabled();
  await expect(save).toBeDisabled();
  await openActivities(page);
  await sources.click();
  await expect(refresh).toBeVisible();
  await expect(refresh).toBeEnabled();
  await expect(ids).toHaveValue("123456789012345678");
  fail = true;
  await openActivities(page);
  await sources.click();
  await expect(page.locator("[data-source-settings-feedback]")).toBeVisible();
  await expect(page.locator("[data-source-settings-feedback]")).toContainText("加载失败");
  await expect(ids).toHaveValue("123456789012345678");
  await expect(page.locator('[data-source-setting-action="save-ds8"]')).toBeDisabled();
  await expect(refresh).toBeDisabled();
  fail = false;
  await page.locator("[data-reload-sources]").click();
  await expect(page.locator('[data-source-setting-action="save-ds8"]')).toBeEnabled();
  await expect(ids).toHaveValue("123456789012345678");
});

test("local source edits normalize on save and a masked external source is removed only on confirmation", async ({ page }) => {
  await gotoOverview(page);
  await page.locator('[data-section="sources"]').click();
  const ids = page.locator("[data-ds8-input]");
  const save = page.locator('[data-source-setting-action="save-ds8"]');
  await expect(page.locator("[data-ds8-count]")).toContainText("条");
  const original = await ids.inputValue();
  const id = "123456789012345678";
  await ids.fill(`https://www.bilibili.com/opus/${id}\n${id}`);
  await save.click();
  await expect(ids).toHaveValue(id);
  await ids.fill(original);
  const url = page.locator("[data-ds10-input]");
  const list = page.locator("[data-ds10-list]");
  await url.fill("https://local-source-check.invalid/example.json");
  await page.locator('[data-source-setting-action="add-ds10"]').click();
  await expect(url).toHaveValue("");
  await expect(list).toContainText("local-source-check.invalid");
  await expect(list).not.toContainText("example.json");
  const remove = list.locator(".managed-source-entry").filter({ hasText: "local-source-check.invalid" }).getByRole("button");
  await remove.click();
  await page.keyboard.press("Escape");
  await expect(remove).toBeVisible();
  await remove.click();
  await page.locator("#app-confirm-yes").click();
  await expect(remove).toHaveCount(0);
  await expect(ids).toHaveValue(original);
  await save.click();
  await expect(page.locator("[data-ds8-count]")).toContainText("条");
});

test("local activities do not wait for a slow account check", async ({ page }) => {
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/account", async route => { await hold; await route.continue(); });
  try {
    await gotoOverview(page);
    await openActivities(page);
    await expect(page.locator("#activities-body")).toContainText("E2E 互动抽奖奖品");
    await expect(page.locator("#triple-participate-btn")).toBeDisabled();
  } finally {
    release();
  }
  await expect(page.locator("#triple-participate-btn")).toBeEnabled();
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

test("a stale tab submits only the account and candidates it saw and never replays after a conflict", async ({ page }) => {
  const seen: unknown[] = [];
  const uid = "9007199254740993";
  await page.route("**/api/account", route => route.fulfill({ json: { logged_in: true, mid: uid, uname: "当前显示" } }));
  await page.route("**/api/jobs", route => {
    seen.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: { error: { code: "ACCOUNT_CHANGED", message: "当前账号已切换，任务未启动" } } });
  });
  await gotoOverview(page);
  await openActivities(page);
  const triple = page.locator("#triple-participate-btn");
  await expect(triple).toBeEnabled();
  const ids = await page.locator("#activities-body [data-action=participate]").evaluateAll(
    els => els.map(el => el.getAttribute("data-dynamic-id")));
  expect(ids).toHaveLength(2);
  await triple.click();
  await expect(page.locator(".toast")).toContainText("当前账号已切换");
  await expect(triple).toBeEnabled();
  expect(seen).toEqual([{ action: "participate_triple", expected_uid: uid, params: { expected_dynamic_ids: ids } }]);
  await expect(page.locator(".toast-action-btn").filter({ hasText: "重试" })).toHaveCount(0);
});

test("a confirmation for one account cannot clear follows for a different account", async ({ page }) => {
  let submissions = 0;
  await page.route("**/api/jobs", route => { submissions++; return route.abort(); });
  await gotoOverview(page);
  await expect(page.locator("#sidebar-account-card")).toContainText("999001");
  await page.locator('[data-extra-tool="clear_run"]').click();
  await expect(page.locator("#app-confirm-modal")).toContainText("UID 999001");
  await page.route("**/api/account", route => route.fulfill({ json: { logged_in: true, mid: 999002 } }));
  await page.evaluate(() => window.dispatchEvent(new Event("binggo:auth-expired")));
  await expect(page.locator("#sidebar-account-card")).toContainText("999002");
  await page.locator("#app-confirm-yes").click();
  await expect(page.locator(".toast-warning")).toContainText("未执行清理");
  expect(submissions).toBe(0);
});

test("account overrides use independent forms and cleanup follows the saved partition", async ({ page, request }) => {
  const url = "/api/settings/notify";
  const shared = (await (await request.get(url)).json()).config;
  await gotoOverview(page);
  await page.locator('[data-section="settings"]').click();
  const panel = page.locator("#extra-panel-notify");
  const rules = panel.locator("#notify-keywords");
  const local = panel.locator('[data-scope="account"]');
  const restore = panel.locator("[data-reset-override]");
  await expect(local).toContainText("999001");
  await page.setViewportSize({ width: 320, height: 640 });
  const endpoints = panel.locator('[data-channel-field="url"], [data-channel-field="webhook"]');
  await expect(endpoints).toHaveCount(3);
  expect(await endpoints.evaluateAll(fields => fields.every(el => el.getAttribute("type") === "password"))).toBe(true);
  expect(await endpoints.first().evaluate(el => el.clientWidth)).toBeLessThanOrEqual(await rules.evaluate(el => el.clientWidth));
  await local.click();
  await rules.fill("本账号测试");
  await panel.locator('[data-extra-save="notify"]').click();
  await expect(restore).toBeVisible();
  expect((await (await request.get(url)).json()).config).toEqual(shared);
  await panel.locator('[data-scope="shared"]').click();
  await expect(rules).toHaveValue(shared.keywords.join("\n"));
  const enhance = page.locator("#extra-panel-enhance");
  await enhance.locator('[data-scope="account"]').click();
  await enhance.locator("#enh-at-users").fill("9007199254740993:甲");
  await enhance.locator("#enh-partition").check();
  await enhance.locator("#enh-partition-name").fill("账号专属分区");
  await enhance.locator('[data-extra-save="enhance"]').click();
  await expect(page.locator("#cleanup-partition-name")).toHaveValue("账号专属分区");
  await expect(page.locator(".toast-success")).toHaveCount(1);
  await page.reload();
  await page.locator("#sidebar-toggle").click();
  await page.locator('[data-section="settings"]').click();
  await expect(local).toHaveAttribute("aria-pressed", "true");
  await expect(rules).toHaveValue("本账号测试");
  await expect(enhance.locator("#enh-at-users")).toHaveValue("9007199254740993:甲");
  await restore.click();
  await page.keyboard.press("Escape");
  await expect(restore).toBeVisible();
  await restore.click();
  await page.locator("#app-confirm-yes").click();
  await expect(rules).toHaveValue(shared.keywords.join("\n"));
  await expect(restore).toBeHidden();
  await enhance.locator("[data-reset-override]").click();
  await page.locator("#app-confirm-yes").click();
  await expect(page.locator("#cleanup-partition-name")).toHaveValue("抽奖临时关注");
  expect((await (await request.get(url)).json()).has_override).toBe(false);
});

test("unreadable account settings stay protected until the user confirms restoring shared settings", async ({ page, request }) => {
  const path = "/api/settings/enhance";
  const local = path + "?account_uid=999001";
  const shared = (await (await request.get(path)).json()).config;
  expect((await request.put(local, { data: { topic: "独立范围" } })).ok()).toBe(true);
  try {
    await page.route("**/api/settings/enhance?account_uid=999001", route =>
      route.request().method() === "GET"
        ? route.fulfill({ status: 500, json: { message: "独立配置无法读取" } }) : route.continue());
    await gotoOverview(page);
    await page.locator('[data-section="settings"]').click();
    const panel = page.locator("#extra-panel-enhance");
    const reset = panel.locator("[data-reset-override]");
    await expect(panel.locator("[data-extra-load-error]")).toContainText("保存已禁用");
    await expect(panel.locator("[data-extra-save]")).toBeDisabled();
    await reset.click();
    await page.keyboard.press("Escape");
    expect((await (await request.get(local)).json()).config.topic).toBe("独立范围");
    await reset.click();
    await page.locator("#app-confirm-yes").click();
    await expect(reset).toBeHidden();
    await expect(panel.locator("[data-extra-save]")).toBeEnabled();
    await expect(panel.locator("[data-extra-load-error]")).toBeHidden();
    expect(await (await request.get(path)).json()).toMatchObject({ has_override: false, config: shared });
  } finally {
    await request.delete(local);
  }
});

test("invalid delays and rounded mention IDs cannot overwrite saved settings", async ({ page }) => {
  let saves = 0;
  page.on("request", r => {
    if (r.method() === "PUT" && r.url().includes("/api/settings/enhance")) saves++;
  });
  await gotoOverview(page);
  await page.locator('[data-section="settings"]').click();
  const panel = page.locator("#extra-panel-enhance");
  const save = panel.locator("[data-extra-save]");
  const delay = panel.locator("#enh-interval-min");
  await delay.fill("0");
  await save.click();
  await expect(page.locator(".toast-error").last()).toContainText("延迟须大于");
  await expect(delay).toHaveValue("0");
  await delay.fill("1");
  await panel.locator('[data-enhance-mode="json"]').click();
  const json = panel.getByLabel("参与增强配置 JSON");
  await json.fill('{"at_users":[{"uid":9007199254740993,"name":"甲"}]}');
  await save.click();
  await expect(page.locator(".toast-error").last()).toContainText("双引号");
  await expect(json).toHaveValue(/9007199254740993/);
  expect(saves).toBe(0);
});

test("a delayed independent notify read cannot populate the next account", async ({ page }) => {
  let uid = "101";
  let release!: () => void;
  const hold = new Promise<void>(done => { release = done; });
  const started: string[] = [];
  await page.route("**/api/account", r => r.fulfill({ json: { logged_in: true, mid: uid } }));
  await page.route("**/api/settings/notify**", async route => {
    const id = new URL(route.request().url()).searchParams.get("account_uid");
    if (id) started.push(id);
    if (id === "101") await hold;
    return route.fulfill({ json: {
      ok: true, account_uid: id || uid, has_override: true, config: { keywords: [id || "共享"] },
    } });
  });
  await gotoOverview(page);
  await expect.poll(() => started).toEqual(["101"]);
  uid = "9007199254740993";
  await page.locator("#sidebar-refresh-account").click();
  await page.locator('[data-section="settings"]').click();
  const panel = page.locator("#extra-panel-notify");
  const keywords = panel.locator("#notify-keywords");
  await expect(keywords).toHaveValue(uid);
  const first = page.waitForResponse(r => r.url().endsWith("account_uid=101"));
  release();
  await first;
  await page.evaluate(() => new Promise<void>(r => requestAnimationFrame(() => requestAnimationFrame(() => r()))));
  await expect(keywords).toHaveValue(uid);
  await expect(panel.locator('[data-scope="account"]')).toContainText(uid);
  await keywords.fill("草稿");
  await panel.locator('[data-scope="shared"]').click();
  await page.keyboard.press("Escape");
  await expect(keywords).toHaveValue("草稿");
});

test("participation text drafts stay in their account and mode until saved", async ({ page }) => {
  let uid = "101";
  const writes: any[] = [];
  await page.route("**/api/account", r => r.fulfill({ json: { logged_in: true, mid: uid } }));
  await page.route("**/api/accounts", r => r.fulfill({ json: {
    accounts: ["101", "202"].map(id => ({ uid: id, active: id === uid })),
  } }));
  await page.route("**/api/accounts/switch", r => {
    uid = r.request().postDataJSON().uid;
    return r.fulfill({ json: { ok: true } });
  });
  await page.route(/\/api\/settings(?:\?.*)?$/, r => r.fulfill({ json: {
    account_uid: uid, participate_text_mode: "custom", participate_text: "已存 " + uid,
    participate_fallback_text: "兜底 " + uid, llm: { configured: true, test_passed: true },
  } }));
  await page.route("**/api/settings/participate-text", r => {
    const data = r.request().postDataJSON();
    writes.push(data);
    return r.fulfill({ json: data });
  });
  await gotoOverview(page);
  const input = page.locator("#participate-text-input");
  const save = page.locator("#save-participate-text");
  await page.locator('[data-section="settings"]').click();
  await expect(input).toHaveValue("已存 101");
  await input.fill("仅给甲的草稿");
  for (const id of ["202", "101"]) {
    await page.locator('[data-section="overview"]').click();
    await page.locator(`[data-pool-switch="${id}"]`).click();
    await expect(page.locator(".account-pool-item.is-active")).toContainText(id);
    await page.locator('[data-section="settings"]').click();
    await expect(input).toHaveValue(id === "202" ? "已存 202" : "仅给甲的草稿");
  }
  expect(writes).toEqual([]);
  await page.locator('[data-participate-mode="random_comment"]').click();
  await expect(input).toHaveValue("兜底 101");
  await page.locator('[data-participate-mode="custom"]').click();
  await expect(input).toHaveValue("仅给甲的草稿");
  await save.click();
  await expect(save).not.toHaveClass(/is-dirty/);
  expect(writes).toEqual([
    { expected_uid: "101", participate_text_mode: "random_comment" },
    { expected_uid: "101", participate_text_mode: "custom" },
    { expected_uid: "101", participate_text: "仅给甲的草稿" },
  ]);
  await input.fill("临时草稿");
  await page.locator("#reset-participate-text").click();
  await expect(input).toHaveValue("好运连连！");
  await expect(save).not.toHaveClass(/is-dirty/);
  expect(writes.at(-1)).toEqual({ expected_uid: "101", participate_text: "好运连连！" });

  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/settings/participate-text", async route => {
    await hold;
    await route.fulfill({ json: route.request().postDataJSON() });
  });
  await input.fill("已经发出");
  await save.click();
  try {
    await input.fill("保存期间补充的草稿");
  } finally {
    release();
  }
  await expect(save).toBeEnabled();
  await expect(input).toHaveValue("保存期间补充的草稿");
  await expect(save).toHaveClass(/is-dirty/);
});

test("proxy input and the clear action cannot follow a switch to a different account", async ({ page }) => {
  let uid = "999001";
  const changes: unknown[] = [];
  await page.route("**/api/account", r => r.fulfill({ json: { logged_in: true, mid: uid } }));
  await page.route("**/api/settings/proxy", route => {
    if (route.request().method() === "PUT") changes.push(route.request().postDataJSON());
    return route.fulfill({ json: {
      ok: true, uid, editable: true, account_configured: !changes.length, effective_source: "account",
    } });
  });
  await gotoOverview(page);
  await expect(page.locator("#sidebar-account-card")).toContainText(uid);
  await page.locator('[data-section="settings"]').click();
  const input = page.locator("[data-proxy-input]");
  const clear = page.locator('[data-settings-action="clear-proxy"]');
  await expect(page.locator("[data-proxy-uid]")).toContainText(uid);
  await input.fill("http://example.invalid:8080");
  uid = "9007199254740993";
  await page.locator("#sidebar-refresh-account").click();
  await expect(page.locator("#sidebar-refresh-account")).toBeEnabled();
  await expect(input).toHaveValue("");
  await expect(page.locator("[data-proxy-uid]")).toContainText(uid);
  await clear.click();
  await expect(clear).toBeDisabled();
  await expect.poll(() => changes).toEqual([{ clear: true, expected_uid: uid }]);
  await expect(page.locator("[data-proxy-feedback]")).toContainText("已清除");
  await expect(clear).toBeDisabled();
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
