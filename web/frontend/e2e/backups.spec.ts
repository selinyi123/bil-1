import { expect, test } from "@playwright/test";
import { gotoOverview, setE2EState } from "./helpers";

test.beforeEach(async ({ request }) => {
  await setE2EState(request, { account: "logged_out", llm: "not_ready" });
});

test("create and rehearse the selected local snapshot without logging in", async ({ page, request }) => {
  const previous = await request.post("/api/backups");
  expect(previous.ok()).toBeTruthy();
  const previousId = (await previous.json()).id;
  await gotoOverview(page);
  const select = page.getByLabel("选择演练快照");
  await expect(select).toHaveValue(previousId);
  const create = page.getByRole("button", { name: "创建快照" });
  await create.focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("#backup-status")).toContainText("快照已保存");
  const saved = await select.inputValue();
  expect(saved).not.toEqual(previousId);
  const sent = page.waitForRequest("**/api/backups/rehearse");
  await page.locator("#backup-rehearse").click();
  expect((await sent).postDataJSON()).toEqual({ backup_id: saved });
  await expect(page.locator("#backup-status")).toContainText("演练通过");
  await expect(page.locator("#backup-totals")).toContainText("条活动");
  await select.selectOption(previousId);
  await expect(page.locator("#backup-report")).toBeHidden();
  await expect(page.locator("#backup-status")).not.toContainText("通过");
  await page.locator("#backup-refresh").click();
  await expect(select).toHaveValue(previousId);
  await page.reload();
  await expect(select).toHaveValue(saved);
});

test("a missing creation response cannot cause a second write on retry", async ({ page }) => {
  let writes = 0;
  await page.route("**/api/backups", async route => {
    if (route.request().method() !== "POST") return route.fulfill({ json: [] });
    writes++;
    await route.abort();
  });
  await gotoOverview(page);
  const button = page.locator("#backup-create");
  await expect(button).toBeEnabled();
  await expect(page.locator("#backup-rehearse")).toBeDisabled();
  await button.evaluate(element => {
    (element as HTMLButtonElement).click();
    (element as HTMLButtonElement).click();
  });
  await expect(page.locator("#backup-status")).toContainText("结果未确认");
  await expect(button).toBeDisabled();
  await page.locator("#backup-refresh").click();
  await expect(button).toBeEnabled();
  expect(writes).toBe(1);
});

test("a different receipt or a failed drill never leaves a success report", async ({ page, request }) => {
  const created = await request.post("/api/backups");
  const backup = await created.json();
  await gotoOverview(page);
  const drill = page.locator("#backup-rehearse");
  await drill.click();
  await expect(page.locator("#backup-report")).toBeVisible();
  await page.route("**/api/backups/rehearse", route => route.fulfill({ json: {
    backup: { ...backup, id: "other" }, activities: 0, jobs: 0, last_job_id: 0, accounts: [],
    schema_version: backup.schema_version,
  } }));
  await drill.click();
  await expect(page.locator("#backup-status")).toContainText("与所选快照不符");
  await expect(page.locator("#backup-report")).toBeHidden();
  await page.route("**/api/backups/rehearse", route => route.fulfill({ status: 400, json: {
    error: { code: "VALIDATION_ERROR", message: "快照校验值不符，请选择其他快照。" },
  } }));
  await drill.click();
  await expect(page.locator("#backup-status")).toContainText("校验值不符");
  await expect(drill).toBeEnabled();
});

test("running jobs allow list refresh but block both backup actions", async ({ page, request }) => {
  expect((await request.post("/api/backups")).ok()).toBeTruthy();
  await page.addInitScript(() => { Object.defineProperty(window, "EventSource", { value: undefined }); });
  const job = { id: 91, action: "refresh_status", state: "running", message: "运行中" };
  await page.route("**/api/jobs/91", route => route.fulfill({ json: job }));
  await page.route("**/api/summary", async route => {
    const response = await route.fetch();
    const json = await response.json();
    json.job = job;
    await route.fulfill({ json });
  });
  await gotoOverview(page);
  await expect(page.locator(".backup-busy")).toBeVisible();
  await page.locator("#backup-refresh").click();
  await expect(page.locator("#backup-select")).toBeEnabled();
  await expect(page.locator("#backup-create")).toBeDisabled();
  await expect(page.locator("#backup-rehearse")).toBeDisabled();
  job.state = "success";
  await expect(page.locator(".backup-busy")).toBeHidden();
  await expect(page.locator("#backup-create")).toBeEnabled();
  await expect(page.locator("#backup-rehearse")).toBeEnabled();
});

test("small screens keep the snapshot type, account breakdown and controls legible", async ({ page }) => {
  const backup = {
    id: "1798642504000000000-upgrade-4-" + "8".repeat(64),
    kind: "upgrade", schema_version: 4, size_bytes: 1_073_000_000,
    created_at: new Date(2026, 11, 30, 22, 55, 4).getTime() / 1000,
  };
  await page.route("**/api/backups", route => route.fulfill({ json: [backup] }));
  await page.route("**/api/backups/rehearse", route => route.fulfill({ json: {
    backup, schema_version: 6, activities: 128, jobs: 0, last_job_id: 93,
    accounts: [
      { uid: "1234567890123456789", participations: 12000, receipts: 500, reposts: 65, legacy_reposts: 1, follows: 1 },
      { uid: "__legacy__", participations: 1, receipts: 0, reposts: 0, legacy_reposts: 0, follows: 0 },
    ],
  } }));
  await page.setViewportSize({ width: 320, height: 780 });
  await page.emulateMedia({ colorScheme: "dark" });
  await gotoOverview(page);
  await page.locator("#backup-rehearse").click();
  await expect(page.locator("#backup-totals")).toContainText("任务 #93");
  await expect(page.locator("#backup-details")).toContainText(backup.id.slice(-6));
  await expect(page.locator("#backup-report tbody tr")).toHaveCount(2);
  await expect(page.getByText("旧版未归属", { exact: true })).toBeVisible();
  for (const width of [320, 390, 768, 990, 991, 1024, 1190, 1191]) {
    await page.setViewportSize({ width, height: 800 });
    const layout = await page.locator(".db-backups").evaluate(panel => {
      const select = panel.querySelector("select")!;
      const full = select.cloneNode(true) as HTMLSelectElement;
      full.removeAttribute("id");
      full.style.cssText = "position:absolute;visibility:hidden;width:max-content;max-width:none;flex:none";
      select.after(full);
      const requiredWidth = full.clientWidth;
      full.remove();
      return {
        panel: panel.scrollWidth <= panel.clientWidth,
        labels: [...panel.querySelectorAll("button")].every(btn => btn.scrollWidth <= btn.clientWidth),
        available: select.clientWidth,
        requiredWidth,
      };
    });
    expect(layout, `width=${width}`).toMatchObject({ panel: true, labels: true });
    expect(layout.requiredWidth).toBeGreaterThan(0);
    expect(layout.available, `width=${width}`).toBeGreaterThanOrEqual(layout.requiredWidth);
  }
});
