/* eslint-disable */
/** Migrated from web/static/app.js — logic preserved. */

import { state } from "../state";
import { renderTripleParticipateBar } from "../activities/index";
import { fetchJSON } from "../api/client";
import { LLM_REQUIRED_ACTIONS, LOGIN_REQUIRED_ACTIONS, ONBOARDING_STEPS, ONBOARDING_STORAGE_KEY, accountHero, onboardingFootNote, onboardingPanel, onboardingPrimaryBtn, onboardingProgressFill, onboardingProgressLabel, onboardingSkipBtn, onboardingStepsEl, sidebarAccountCard, sidebarLoginBtn, sidebarLogoutBtn } from "../dom";
import { forgetTextDrafts, loadSettings, renderParticipateSettings } from "../settings/index";
import { resetProxyAccount } from "../settings/page";
import { closeAppConfirm, openAppConfirm } from "../shell/confirm";
import { switchSection } from "../shell/nav";
import { showToast } from "../shell/toast";
import { formatAccountStat } from "../utils/format";
import { prefersReducedMotion } from "../utils/motion";
import { escapeHtml, safeUrl, sanitizeUserText } from "../utils/text";
import { renderWatchUsersPanel, updateWatchUserFormState } from "../watch/index";
import type { WatchData } from "../watch/index";
import type { ApiError } from "../types";

interface AtAlert {
  increased?: boolean;
  delta?: number | string | null;
  current?: number | string | null;
  previous?: number | string | null;
  [key: string]: unknown;
}

interface AccountData {
  logged_in?: boolean;
  expired?: boolean;
  network_error?: boolean;
  cookie_saved?: boolean;
  mid?: number | string | null;
  uname?: string;
  face?: string;
  message?: string;
  at_alert?: AtAlert | null;
  at_notify_url?: string;
  unread_at?: number | string | null;
  unread_messages?: number | string | null;
  following?: number | string | null;
  dynamic_count?: number | string | null;
  extras_loading?: boolean;
  [key: string]: unknown;
}

interface OnboardingCompletion {
  login: boolean;
  llm_save: boolean;
  llm_test: boolean;
  try: boolean;
}

export function isLoggedIn() {
  return Boolean(state.account?.logged_in && !state.account?.expired);
}

export function isLlmConfigured() {
  const llm = (state.settings as { llm?: { configured?: unknown } } | null)?.llm;
  return Boolean(llm?.configured);
}

export function isLlmTested() {
  const llm = (state.settings as { llm?: { test_passed?: unknown } } | null)?.llm;
  return Boolean(llm?.test_passed);
}

export function isSetupComplete() {
  return isLoggedIn() && isLlmConfigured() && isLlmTested();
}

export function requireSetup(action: string) {
  if (action === "login") return true;
  if (!LOGIN_REQUIRED_ACTIONS.has(action)) return true;
  if (!isLoggedIn()) {
    showToast("请先扫码登录", "info", "登录后才能使用此功能");
    return false;
  }
  if (!LLM_REQUIRED_ACTIONS.has(action)) return true;
  if (!isLlmConfigured()) {
    showToast("请先配置 LLM", "info", "在设置页填写 API Key 与模型名称并保存");
    return false;
  }
  if (!isLlmTested()) {
    showToast("请先测试 LLM 连接", "info", "保存配置后点击「测试连接」，通过后才能使用项目功能");
    return false;
  }
  return true;
}

export function renderSetupChecklist() {
  const loggedIn = isLoggedIn();
  const llmOk = isLlmConfigured();
  const llmTested = isLlmTested();
  return `
    <div class="setup-checklist">
      <span class="setup-pill ${loggedIn && !state.account?.network_error ? "ok" : "warn"}"><span class="setup-pill-dot" aria-hidden="true"></span>账号${state.account?.network_error ? "待确认" : loggedIn ? "已登录" : "未登录"}</span>
      <span class="setup-pill ${llmOk ? "ok" : "warn"}"><span class="setup-pill-dot" aria-hidden="true"></span>LLM${llmOk ? "已配置" : "未配置"}</span>
      <span class="setup-pill ${llmTested ? "ok" : "warn"}"><span class="setup-pill-dot" aria-hidden="true"></span>连接${llmTested ? "已通过" : "未测试"}</span>
    </div>`;
}

export function getAccountHeroTone(account: AccountData | null | undefined): "offline" | "warn" | "ready" {
  if (account?.network_error) return "offline";
  if (!account?.logged_in) return "warn";
  if (isSetupComplete()) return "ready";
  return "warn";
}

export function renderAccountAvatar(account: AccountData | null | undefined, { large = false }: { large?: boolean } = {}) {
  const sizeClass = large ? " account-avatar-lg" : "";
  const face = safeUrl(account?.face);
  const initial = Array.from(account?.uname?.trim() || "B")[0];
  return `<div class="account-avatar account-avatar-fallback${sizeClass}" aria-hidden="true">
    ${escapeHtml(initial)}
    ${face ? `<img class="avatar-photo" src="${escapeHtml(face)}" alt="" referrerpolicy="no-referrer" crossorigin="anonymous" />` : ""}
  </div>`;
}

export function renderAccountAvatarWrap(account: AccountData | null | undefined, { large = false }: { large?: boolean } = {}) {
  const tone = getAccountHeroTone(account);
  const sizeClass = large ? " is-lg" : " is-sm";
  return `
    <div class="account-avatar-wrap${sizeClass} is-${tone}" data-tone="${tone}">
      ${renderAccountAvatar(account, { large })}
      <span class="account-status-dot" aria-hidden="true"></span>
    </div>`;
}

export function renderAccountStatusLabel(account: AccountData) {
  if (account.network_error) return "暂时离线，显示上次确认的资料";
  if (isSetupComplete()) return "已就绪";
  if (account.expired) return "需重新扫码登录";
  if (!isLlmConfigured()) return "请完成 LLM 配置";
  if (!isLlmTested()) return "请完成 LLM 连接测试";
  return "请完成登录与配置";
}

export function isOnboardingDismissed() {
  try {
    return localStorage.getItem(ONBOARDING_STORAGE_KEY) === "done";
  } catch {
    return false;
  }
}

export function dismissOnboarding() {
  try {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, "done");
  } catch {
    /* ignore */
  }
  state.onboardingCelebrating = false;
  renderOnboardingPanel();
}

export function getOnboardingCompletion(): OnboardingCompletion {
  return {
    login: isLoggedIn(),
    llm_save: isLlmConfigured(),
    llm_test: isLlmTested(),
    try: false,
  };
}

export function countOnboardingDone(completion: OnboardingCompletion) {
  let done = 0;
  if (completion.login) done += 1;
  if (completion.llm_save) done += 1;
  if (completion.llm_test) done += 1;
  return done;
}

export function getOnboardingCurrentIndex(completion: OnboardingCompletion) {
  if (!completion.login) return 0;
  if (!completion.llm_save) return 1;
  if (!completion.llm_test) return 2;
  return 3;
}

export function scrollToLlmSettings({ focusTest = false }: { focusTest?: boolean } = {}) {
  switchSection("settings");
  const panel = document.getElementById("llm-settings-panel");
  panel?.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "start" });
  window.setTimeout(() => {
    const target = document.getElementById(focusTest ? "test-llm-settings" : "llm-api-key-input");
    target?.focus({ preventScroll: true });
    panel?.classList.add("is-onboarding-focus");
    window.setTimeout(() => panel?.classList.remove("is-onboarding-focus"), 1600);
  }, prefersReducedMotion() ? 0 : 280);
}

export function runOnboardingStepAction(stepId: string) {
  if (stepId === "login") {
    sidebarLoginBtn?.click();
    return;
  }
  if (stepId === "llm_save") {
    scrollToLlmSettings({ focusTest: false });
    return;
  }
  if (stepId === "llm_test") {
    if (!isLlmConfigured()) {
      showToast("请先保存 LLM 配置", "info", "填写 API Key 与模型名称后点击「保存配置」");
      scrollToLlmSettings({ focusTest: false });
      return;
    }
    scrollToLlmSettings({ focusTest: true });
    return;
  }
  if (stepId === "try") {
    dismissOnboarding();
    switchSection("activities");
  }
}

export function renderOnboardingPanel() {
  if (!onboardingPanel) return;
  if (isOnboardingDismissed()) {
    onboardingPanel.hidden = true;
    return;
  }

  const completion = getOnboardingCompletion();
  const currentIndex = getOnboardingCurrentIndex(completion);
  const doneCount = countOnboardingDone(completion);
  const allCoreDone = completion.login && completion.llm_save && completion.llm_test;

  onboardingPanel.hidden = false;
  onboardingPanel.classList.toggle("is-complete", allCoreDone);
  onboardingPanel.querySelector(".section-title")!.textContent = allCoreDone ? "登录和 LLM 设置已完成" : "开始使用 Binggo";
  if (onboardingSkipBtn) onboardingSkipBtn.textContent = allCoreDone ? "关闭引导" : "跳过引导";
  onboardingPanel.classList.toggle("is-celebrating", Boolean(state.onboardingCelebrating));

  if (onboardingProgressFill) {
    onboardingProgressFill.style.width = `${Math.round((doneCount / ONBOARDING_STEPS.length) * 100)}%`;
  }
  if (onboardingProgressLabel) {
    onboardingProgressLabel.textContent = `${doneCount} / ${ONBOARDING_STEPS.length}`;
  }

  if (onboardingStepsEl) {
    onboardingStepsEl.innerHTML = ONBOARDING_STEPS.map((step, index) => {
      const stepDone =
        step.id === "login"
          ? completion.login
          : step.id === "llm_save"
            ? completion.llm_save
            : step.id === "llm_test"
              ? completion.llm_test
              : false;
      const isCurrent = index === currentIndex && !stepDone;
      const stateClass = stepDone ? "is-done" : isCurrent ? "is-current" : "is-pending";
      const marker = stepDone ? "✓" : String(index + 1);
      return `
        <li class="onboarding-step ${stateClass}" data-step-id="${step.id}">
          <div class="onboarding-step-marker" aria-hidden="true">${marker}</div>
          <div class="onboarding-step-copy">
            <p class="onboarding-step-title">${escapeHtml(step.title)}</p>
            <p class="onboarding-step-desc">${escapeHtml(step.desc)}</p>
          </div>
          <button type="button" class="btn btn-secondary btn-compact btn-pill onboarding-step-cta" data-onboarding-action="${step.id}" ${stepDone ? "disabled" : ""}>
            ${stepDone ? "已完成" : escapeHtml(step.cta)}
          </button>
        </li>`;
    }).join("");
  }

  if (onboardingFootNote) {
    if (state.onboardingCelebrating) {
      onboardingFootNote.textContent = "正在打开活动列表…";
    } else if (allCoreDone) {
      onboardingFootNote.textContent = "可以先浏览奖品和开奖时间，浏览不会提交参与。";
    } else {
      onboardingFootNote.textContent = "引导可以关闭，稍后仍可从侧边栏登录或进入设置。";
    }
  }

  if (onboardingPrimaryBtn) {
    const currentStep = ONBOARDING_STEPS[currentIndex];
    onboardingPrimaryBtn.hidden = false;
    if (allCoreDone) {
      onboardingPrimaryBtn.textContent = "浏览活动";
    } else {
      onboardingPrimaryBtn.textContent = currentStep?.cta || "下一步";
    }
  }
}

export function bindOnboardingPanel() {
  onboardingSkipBtn?.addEventListener("click", () => dismissOnboarding());
  onboardingPrimaryBtn?.addEventListener("click", () => {
    const completion = getOnboardingCompletion();
    const currentIndex = getOnboardingCurrentIndex(completion);
    const step = ONBOARDING_STEPS[currentIndex];
    if (!step) return;
    if (step.id === "try" || (completion.login && completion.llm_save && completion.llm_test)) {
      state.onboardingCelebrating = true;
      renderOnboardingPanel();
      window.setTimeout(() => {
        dismissOnboarding();
        switchSection("activities");
      }, prefersReducedMotion() ? 0 : 520);
      return;
    }
    runOnboardingStepAction(step.id);
  });
  onboardingStepsEl?.addEventListener("click", (event) => {
    const button = (event.target as Element).closest<HTMLButtonElement>("[data-onboarding-action]");
    if (!button || button.disabled) return;
    runOnboardingStepAction(button.dataset.onboardingAction ?? "");
  });
}

export function renderAtAlertBanner(account: AccountData) {
  const alert = account.at_alert;
  if (!alert?.increased) return "";
  const delta = Number(alert.delta) || Math.max(Number(alert.current) - Number(alert.previous), 0);
  const notifyUrl = safeUrl(account.at_notify_url) || "https://message.bilibili.com/#/notify/at";
  return `
    <div class="account-at-alert" id="account-at-alert">
      <div class="account-at-alert-copy">
        <p class="account-at-alert-title">有新的 @ 通知</p>
        <p class="account-at-alert-desc">@我的 未读较上次增加了 ${delta} 条，建议登录 B 站消息中心查看是否中奖。</p>
      </div>
      <div class="account-at-alert-actions">
        <a class="btn btn-secondary btn-compact" href="${escapeHtml(notifyUrl)}" target="_blank" rel="noopener noreferrer">去 B 站查看</a>
        <button type="button" class="btn btn-primary btn-compact" id="account-at-ack-btn">知道了</button>
      </div>
    </div>`;
}

export function maybeShowAtUnreadAlert(account: AccountData | null | undefined) {
  const alert = account?.at_alert;
  if (!alert?.increased) return;
  const key = `${alert.previous}->${alert.current}`;
  if (state.atAlertShownKey === key) return;
  state.atAlertShownKey = key;
  const delta = Number(alert.delta) || Math.max(Number(alert.current) - Number(alert.previous), 0);
  showToast(
    `@我的 未读增加了 ${delta} 条`,
    "info",
    "建议打开 B 站消息中心查看，中奖通知可能在此。"
  );
}

export async function acknowledgeAtUnread(current: number | string | null | undefined) {
  await fetchJSON("/api/account/ack-at-unread", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ current: Number(current) || 0 }),
    timeoutMs: 20000,
  });
  state.atAlertShownKey = "";
  return loadAccount();
}

export function bindAtAlertActions(account: AccountData) {
  document.getElementById("account-at-ack-btn")?.addEventListener("click", async () => {
    try {
      await acknowledgeAtUnread(account.unread_at ?? 0);
      showToast("已记录当前 @ 未读数", "success");
    } catch (error) {
      showToast(String((error as { message?: unknown })?.message || error), "error");
    }
  });
}

export function renderAccountViews(account: Record<string, unknown>) {
  const changed = account.mid !== state.account?.mid || account.logged_in !== state.account?.logged_in;
  renderAccountViewsInner(account as AccountData);
  if (changed) {
    renderParticipateSettings(state.settings);
    resetProxyAccount();
    window.dispatchEvent(new Event("binggo:account-changed"));
  }
  if (state.tripleFilterKey) renderTripleParticipateBar();
}

function renderAccountViewsInner(account: AccountData) {
  state.account = account;
  const loggedIn = Boolean(account.logged_in);

  if (sidebarLoginBtn) sidebarLoginBtn.hidden = loggedIn;
  if (sidebarLogoutBtn) sidebarLogoutBtn.hidden = !loggedIn;

  if (!loggedIn) {
    const networkError = Boolean(account.network_error);
    const cookieSaved = Boolean(account.cookie_saved);
    const title = networkError ? "账号状态暂时无法确认" : "未登录";
    const subtitle = networkError && cookieSaved && account.mid
      ? `UID ${escapeHtml(account.mid)} · 本地 Cookie 已保存`
      : "";
    const tone = getAccountHeroTone(account);
    const emptyHtml = `
      <div class="account-empty">
        ${renderAccountAvatarWrap(account, { large: true })}
        <div>
          <h3>${escapeHtml(title)}</h3>
          ${subtitle ? `<p class="caption">${subtitle}</p>` : ""}
          <p>${escapeHtml(account.message || "请使用侧边栏扫码登录")}</p>
          ${renderSetupChecklist()}
          <span class="account-status warn">${networkError ? "网络恢复后点击「刷新账号」" : "需完成登录、LLM 配置与连接测试"}</span>
        </div>
      </div>`;
    if (accountHero) {
      accountHero.classList.remove("is-ready", "is-warn", "is-offline");
      accountHero.classList.add(`is-${tone}`);
      accountHero.innerHTML = emptyHtml;
    }
    if (sidebarAccountCard) {
      const sidebarName = networkError
        ? (account.uname || (account.mid ? `UID ${account.mid}` : "账号待确认"))
        : "未登录";
      const sidebarSub = networkError ? "状态待确认" : "扫码登录后开始";
      sidebarAccountCard.innerHTML = `
        <div class="sidebar-account-mini is-${tone}" title="${escapeHtml(account.message || "请扫码登录")}">
          ${renderAccountAvatarWrap(account)}
          <div class="sidebar-account-text sidebar-fade">
            <p class="sidebar-account-name">${escapeHtml(sidebarName)}</p>
            <p class="sidebar-account-sub">${escapeHtml(sidebarSub)}</p>
          </div>
        </div>`;
    }
    updateWatchUserFormState();
    if (state.watchUsers) renderWatchUsersPanel(state.watchUsers as WatchData | null);
    renderOnboardingPanel();
    return;
  }

  const tone = getAccountHeroTone(account);
  const ready = tone === "ready";
  const atNotifyUrl = safeUrl(account.at_notify_url) || "https://message.bilibili.com/#/notify/at";
  const extrasLoading = Boolean(account.extras_loading);
  const atUnread = Number(formatAccountStat(account.unread_at, loggedIn, extrasLoading)) || 0;
  const heroHtml = `
    ${renderAccountAvatarWrap(account, { large: true })}
    <div class="account-hero-body">
      <div class="account-identity">
        <h2 class="account-hero-name">${escapeHtml(account.uname || "B站用户")}</h2>
        <p class="caption">当前账号${account.mid ? ` · UID ${escapeHtml(account.mid)}` : ""}</p>
      </div>
      ${renderAtAlertBanner(account)}
      <div class="account-hero-stats">
        <div class="account-stat">
          <span class="account-stat-value">${escapeHtml(account.following ?? "—")}</span>
          <span class="account-stat-label">关注</span>
        </div>
        <div class="account-stat">
          <span class="account-stat-value">${escapeHtml(account.dynamic_count ?? "—")}</span>
          <span class="account-stat-label">动态</span>
        </div>
        <div class="account-stat">
          <span class="account-stat-value">${formatAccountStat(account.unread_messages, loggedIn, extrasLoading)}</span>
          <span class="account-stat-label">私信未读</span>
        </div>
        <div class="account-stat account-stat-at${atUnread > 0 ? " has-unread" : ""}">
          <span class="account-stat-value">${formatAccountStat(account.unread_at, loggedIn, extrasLoading)}</span>
          <span class="account-stat-label">
            <span>@我的</span>
            <a class="account-stat-inline-link" href="${escapeHtml(atNotifyUrl)}" target="_blank" rel="noopener noreferrer" title="在 B 站查看 @ 我的通知">查看</a>
          </span>
        </div>
      </div>
      <div class="account-hero-footer">
        ${renderSetupChecklist()}
        <span class="account-status ${ready ? "ok" : "warn"}">${escapeHtml(renderAccountStatusLabel(account))}</span>
      </div>
    </div>`;
  if (accountHero) {
    accountHero.classList.remove("is-ready", "is-warn", "is-offline");
    accountHero.classList.add(`is-${tone}`);
    accountHero.innerHTML = heroHtml;
  }
  bindAtAlertActions(account);

  if (sidebarAccountCard) {
    sidebarAccountCard.innerHTML = `
      <div class="sidebar-account-mini is-${tone}" title="${escapeHtml(account.uname || "B站用户")}">
        ${renderAccountAvatarWrap(account)}
        <div class="sidebar-account-text sidebar-fade">
          <p class="sidebar-account-name">${escapeHtml(account.uname || "B站用户")}</p>
          <p class="sidebar-account-sub">UID ${escapeHtml(account.mid || "—")}${account.network_error ? " · 待确认" : ""}</p>
        </div>
      </div>`;
  }
  updateWatchUserFormState();
  if (state.watchUsers) renderWatchUsersPanel(state.watchUsers as WatchData | null);
  renderOnboardingPanel();
}

let accountGeneration = 0;

export function invalidateAccount() {
  accountGeneration++;
  renderAccountViews({ logged_in: false, expired: false, message: "正在确认账号…" });
}

export async function loadAccount(): Promise<AccountData> {
  const seq = ++accountGeneration;
  const previous = state.account as AccountData | null;
  let account: AccountData;
  try {
    account = await fetchJSON<AccountData>("/api/account", { timeoutMs: 12000 });
    if (typeof account?.logged_in !== "boolean") throw new Error("账号响应无效");
    if (account.network_error && account.mid && String(account.mid) === String(previous?.mid) && previous?.logged_in) {
      account = { ...previous, network_error: true, message: account.message, extras_loading: false };
    }
  } catch (error) {
    const { httpStatus, code, message } = error as ApiError;
    const expired = httpStatus === 401 || code === "AUTH_REQUIRED";
    account = {
      ...(expired ? {} : previous || {}),
      logged_in: !expired && Boolean(previous?.logged_in),
      expired, network_error: !expired, extras_loading: false,
      message: sanitizeUserText(message) || "账号信息加载失败，请稍后重试",
    };
  }
  if (seq !== accountGeneration) return (state.account as AccountData) || {};
  renderAccountViews(account);
  return account;
}

export async function loadAccountExtras(): Promise<AccountData | null> {
  if (!state.account?.logged_in || state.account.network_error) return null;
  const seq = accountGeneration;
  try {
    const extras = await fetchJSON<AccountData>("/api/account/extras", { timeoutMs: 15000 });
    if (seq !== accountGeneration) return null;
    const merged = { ...state.account, ...extras };
    renderAccountViews(merged);
    maybeShowAtUnreadAlert(merged);
    return merged;
  } catch {
    if (seq === accountGeneration && state.account?.logged_in) {
      renderAccountViews({ ...state.account, extras_loading: false });
    }
    return null;
  }
}

export async function logoutAccount() {
  await fetchJSON("/api/logout", { method: "POST" });
  forgetTextDrafts();
  invalidateAccount();
  const account = await loadAccount();
  if (account.logged_in) {
    showToast("仍检测到登录身份", "warning", "请检查环境变量中的账号配置");
  } else {
    showToast("已退出登录", "success", "本地 Cookie 已清除，请重新扫码登录");
  }
}


export function closeLogoutConfirmModal() {
  closeAppConfirm();
}

export function requestLogoutConfirm() {
  return openAppConfirm({
    eyebrow: "账号",
    title: "确认退出登录？",
    desc: "退出后将清除本地登录状态，需要重新扫码登录才能继续使用参与、刷新等功能。",
    confirmLabel: "确认退出",
    cancelLabel: "取消",
  });
}

export async function syncProjectState() {
  const account = await loadAccount();
  loadAccountExtras().catch(() => null);
  try {
    await loadSettings();
  } catch (error) {
    showToast(sanitizeUserText((error as { message?: unknown })?.message || error) || "设置加载失败", "error");
  }
  return account;
}
