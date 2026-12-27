/* eslint-disable */
/** Migrated from web/static/app.js — logic preserved. */

import { state } from "../state";
import { fetchJSON } from "../api/client";
import { autoDock, autoDockBadge, autoDockCountdown, autoDockFatal, autoDockFatalText, autoDockHint, autoDockJob, autoDockPanel, autoDockPhase, autoDockPipeline, autoDockScheduler, autoDockStartBtn, autoDockStatus, autoDockStopBtn, autoDockToggle, autoDockToggleMeta } from "../dom";
import { openAppConfirm } from "../shell/confirm";
import { showToast } from "../shell/toast";
import { formatAutoCountdown } from "../utils/format";
import { prefersReducedMotion } from "../utils/motion";
import { sanitizeUserText, escapeHtml } from "../utils/text";
import type { AutoStatus } from "../types";

interface AutoNextSlot {
  at_unix?: number;
  hint?: string;
}

interface AutoJobProbe {
  job_state?: string;
  job_label?: string;
  job_action?: string;
}

interface AutoPipelineStep {
  index?: number;
  label?: string;
  action?: string;
  status?: string;
}

interface AutoPipeline {
  active?: boolean;
  steps?: AutoPipelineStep[];
}

interface AutoScheduleSlot {
  at?: string;
  label?: string;
  action_label?: string;
  actions?: Array<{ label?: string; action?: string }>;
}

/** next_slot 在 AutoStatus 中声明为 number|null，实际后端为对象形态，统一取对象形态。 */
function getNextSlot(status: AutoStatus | null | undefined): AutoNextSlot | null {
  const slot = status?.next_slot;
  return slot !== null && typeof slot === "object" ? (slot as AutoNextSlot) : null;
}

function getJobProbe(status: AutoStatus | null | undefined): AutoJobProbe {
  return (status?.job_probe as AutoJobProbe | null | undefined) || {};
}

export function setAutoDockOpen(open: boolean) {
  state.autoDockOpen = open;
  if (!autoDockPanel || !autoDockToggle) return;
  autoDockPanel.classList.toggle("is-open", open);
  autoDockPanel.inert = !open;
  autoDockPanel.setAttribute("aria-hidden", String(!open));
  autoDockToggle.setAttribute("aria-expanded", String(open));
  autoDock?.classList.toggle("open", open);
  if (open) {
    if (!prefersReducedMotion()) {
      autoDockPanel.classList.remove("is-entering");
      void autoDockPanel.offsetWidth;
      autoDockPanel.classList.add("is-entering");
    }
    fetchAutoStatus().catch(() => showToast("读取调度状态失败，请稍后再试", "warning"));
    void fetchAutoSchedule();
    ensureAutoPolling();
    tickAutoCountdown();
  } else {
    autoDockPanel.classList.remove("is-entering");
    if (!(state.autoScheduler && state.autoScheduler.state === "running")) {
      stopAutoPolling();
    }
  }
}

export function getAutoCountdownSeconds(targetUnix: string | number | null | undefined) {
  if (!targetUnix) return null;
  const nowSec = Math.floor((Date.now() + state.autoServerSkewMs) / 1000);
  return Math.max(0, Number(targetUnix) - nowSec);
}

export function resolveAutoSchedulerText(status: AutoStatus | null | undefined) {
  const s: Partial<AutoStatus> = status || {};
  const schedulerState = String(s.state || "idle");
  if (schedulerState === "fatal") {
    return sanitizeUserText(s.fatal_error || s.message || "已停机");
  }
  if (schedulerState !== "running") {
    return sanitizeUserText(s.state_label || s.message || "尚未启动");
  }
  const phase = sanitizeUserText(s.current_phase || "");
  if (phase && phase !== "—") return phase;
  return sanitizeUserText(s.message || "调度运行中");
}

export function resolveAutoJobText(status: AutoStatus | null | undefined) {
  const jobProbe = getJobProbe(status);
  const jobState = String(jobProbe.job_state || "idle");
  const jobLabel = sanitizeUserText(jobProbe.job_label || jobProbe.job_action || "");
  if (jobState === "running") {
    return jobLabel ? `运行中 · ${jobLabel}` : "运行中";
  }
  if (jobState === "idle") return "空闲";
  if (jobState === "success") return jobLabel ? `刚完成 · ${jobLabel}` : "刚完成";
  if (jobState === "error") return jobLabel ? `出错 · ${jobLabel}` : "出错";
  return jobLabel || jobState || "—";
}

export function resolveAutoJobTone(status: AutoStatus | null | undefined) {
  const jobState = String(getJobProbe(status).job_state || "idle");
  if (jobState === "running") return "running";
  if (jobState === "error") return "error";
  if (jobState === "success") return "success";
  return "idle";
}

export function renderAutoPipeline(pipeline: AutoPipeline | null | undefined) {
  if (!autoDockPipeline) return;
  const steps = Array.isArray(pipeline?.steps) ? pipeline.steps : [];
  if (!steps.length) {
    autoDockPipeline.innerHTML = "";
    return;
  }
  autoDockPipeline.innerHTML = steps
    .map((step, index) => {
      const label = escapeHtml(sanitizeUserText(step.label || step.action || "") || "");
      const rawStatus = String(step.status || "pending");
      const status = ["pending", "running", "success", "error", "skipped", "waiting"].includes(rawStatus)
        ? rawStatus
        : "pending";
      const stepIndex = Number.isFinite(step.index ?? NaN) ? Number(step.index) + 1 : index + 1;
      return `<div class="auto-dock-step" data-status="${escapeHtml(status)}" data-index="${stepIndex}"><span class="auto-dock-step-label">${label}</span></div>`;
    })
    .join("");
}

export function updateAutoCollapsedMeta(status: AutoStatus | null | undefined) {
  if (!autoDockToggleMeta) return;
  const schedulerState = String(status?.state || "idle");
  if (schedulerState === "running") {
    const countdown = formatAutoCountdown(getNextSlot(status)?.at_unix);
    autoDockToggleMeta.hidden = false;
    autoDockToggleMeta.textContent = countdown === "—" ? "…" : countdown;
    return;
  }
  // fatal / idle：角标或默认文案已够，折叠态不再重复「已停机」
  autoDockToggleMeta.hidden = true;
  autoDockToggleMeta.textContent = "";
}

export function renderAutoDock(status: AutoStatus) {
  if (!status) return;
  const previous = state.autoScheduler;
  state.autoScheduler = status;
  if (status.logs) renderAutoLogs(status.logs);
  if (state.autoDockOpen && previous && getNextSlot(previous)?.at_unix !== getNextSlot(status)?.at_unix) {
    void fetchAutoSchedule();
  }
  if (status.server_now_unix) {
    state.autoServerSkewMs = Number(status.server_now_unix) * 1000 - Date.now();
  }

  const schedulerState = String(status.state || "idle");
  const stateLabel = sanitizeUserText(status.state_label || status.message || "尚未启动");
  const message = sanitizeUserText(status.message || "");
  const phase = sanitizeUserText(status.current_phase || "—");
  const hint = sanitizeUserText(status.next_hint || getNextSlot(status)?.hint || "—");

  if (autoDockStatus) {
    // 头部只保留短状态，长进度细节交给「调度 / 抽奖任务」行
    autoDockStatus.textContent =
      schedulerState === "running"
        ? sanitizeUserText(status.state_label || "调度器运行中")
        : message || stateLabel;
  }
  if (autoDockPhase) {
    autoDockPhase.textContent = phase;
    autoDockPhase.classList.toggle("is-live", schedulerState === "running");
  }
  if (autoDockHint) {
    autoDockHint.textContent = hint;
  }
  const hero = document.querySelector(".auto-dock-hero");
  const pipeline = status.refresh_pipeline as AutoPipeline | null | undefined;
  const pipelineBlock = document.querySelector(".auto-dock-pipeline-block");
  const countdownSec = getAutoCountdownSeconds(getNextSlot(status)?.at_unix);
  const urgent = schedulerState === "running" && countdownSec !== null && countdownSec > 0 && countdownSec < 60;
  if (hero) {
    hero.toggleAttribute("hidden", schedulerState !== "running");
    hero.classList.toggle("is-live", schedulerState === "running");
    hero.classList.toggle("is-urgent", urgent);
  }
  if (pipelineBlock) {
    pipelineBlock.classList.toggle("is-active", Boolean(pipeline?.active));
  }
  if (autoDockScheduler) {
    autoDockScheduler.textContent = resolveAutoSchedulerText(status);
    autoDockScheduler.dataset.tone = schedulerState === "fatal" ? "error" : schedulerState === "running" ? "running" : "idle";
  }
  if (autoDockJob) {
    autoDockJob.textContent = resolveAutoJobText(status);
    autoDockJob.dataset.tone = resolveAutoJobTone(status);
  }
  tickAutoCountdown();
  renderAutoPipeline(pipeline);
  updateAutoCollapsedMeta(status);

  const running = schedulerState === "running";
  const fatal = schedulerState === "fatal";

  autoDock?.classList.toggle("fatal", fatal);
  autoDock?.classList.toggle("is-running", running);
  if (autoDockBadge) {
    autoDockBadge.hidden = !running && !fatal;
    autoDockBadge.textContent = fatal ? "已停机" : "运行中";
    autoDockBadge.classList.toggle("fatal", fatal);
  }
  if (autoDockFatal) {
    autoDockFatal.hidden = !fatal;
  }
  if (autoDockFatalText) {
    autoDockFatalText.textContent = sanitizeUserText(status.fatal_error || "");
  }
  if (autoDockStartBtn) {
    autoDockStartBtn.hidden = running;
  }
  if (autoDockStopBtn) {
    autoDockStopBtn.hidden = !running;
  }

  const rotate = document.getElementById("auto-dock-rotate") as HTMLInputElement | null;
  if (rotate) {
    if (running || rotate.disabled) rotate.checked = running && Boolean(status.rotate_accounts);
    rotate.disabled = running;
  }
  if (running || state.autoDockOpen) ensureAutoPolling();
  else stopAutoPolling();
}

export function tickAutoCountdown() {
  const status = state.autoScheduler;
  if (!autoDockCountdown) return;
  const targetUnix = getNextSlot(status)?.at_unix;
  autoDockCountdown.textContent = formatAutoCountdown(targetUnix);
  const countdownSec = getAutoCountdownSeconds(targetUnix);
  const running = String(status?.state || "") === "running";
  const urgent = running && countdownSec !== null && countdownSec > 0 && countdownSec < 60;
  autoDockCountdown.classList.toggle("is-urgent", urgent);
  document.querySelector(".auto-dock-hero")?.classList.toggle("is-urgent", urgent);
  updateAutoCollapsedMeta(status);
}

let statusRequest: Promise<void> | null = null;

export function ensureAutoPolling() {
  if (state.sseHealthy && state.autoPollTimer) {
    window.clearInterval(state.autoPollTimer);
    state.autoPollTimer = null;
  }
  if (!state.sseHealthy && !state.autoPollTimer) {
    state.autoPollTimer = window.setInterval(() => fetchAutoStatus().catch(() => {}), 2000);
  }
  if (state.autoScheduler?.state === "running") {
    if (!state.autoCountdownTimer) state.autoCountdownTimer = window.setInterval(tickAutoCountdown, 1000);
  } else if (state.autoCountdownTimer) {
    window.clearInterval(state.autoCountdownTimer);
    state.autoCountdownTimer = null;
  }
}

export function stopAutoPolling() {
  if (state.autoPollTimer) window.clearInterval(state.autoPollTimer);
  if (state.autoCountdownTimer) window.clearInterval(state.autoCountdownTimer);
  state.autoPollTimer = null;
  state.autoCountdownTimer = null;
}

export function fetchAutoStatus() {
  if (statusRequest) return statusRequest;
  const before = state.autoScheduler;
  statusRequest = fetchJSON<AutoStatus>("/api/auto/status").then(status => {
    if (state.autoScheduler === before) renderAutoDock(status);
  }).finally(() => { statusRequest = null; });
  return statusRequest;
}

/** 拉取并渲染接下来最近的定时计划（只读展示）。 */
let scheduleRequest = 0;
async function fetchAutoSchedule() {
  const container = autoDockPanel?.querySelector(".extra-schedule");
  if (!container) return;
  const request = ++scheduleRequest;
  try {
    const { slots = [] } = await fetchJSON<{ slots?: AutoScheduleSlot[] }>("/api/auto/schedule");
    if (request !== scheduleRequest) return;
    container.innerHTML = `<p class="auto-dock-eyebrow">接下来的计划 · 北京时间</p>` + (slots.map(slot => {
      const when = String(slot.at || "").replace(/^\d{4}-(\d\d-\d\d)[ T](\d\d:\d\d):\d\d$/, "$1 $2");
      const label = slot.label || slot.action_label || "";
      const steps = (slot.actions || []).map(a => a?.label || a?.action).filter(Boolean).join(" → ");
      return `<div class="extra-schedule-item">
        <span class="extra-schedule-when">${escapeHtml(when)}</span>
        <span>${escapeHtml(label)}</span>
        ${steps && steps !== label ? `<span class="extra-schedule-actions">${escapeHtml(steps)}</span>` : ""}
      </div>`;
    }).join("") || "暂无定时计划");
  } catch {
    if (request === scheduleRequest) container.textContent = "暂时无法读取计划，请稍后重新打开面板";
  }
}

export async function startAutoScheduler() {
  const rotate = (document.getElementById("auto-dock-rotate") as HTMLInputElement | null)?.checked ?? false;
  const confirmed = await openAppConfirm({
    title: "启动定时调度？",
    desc: "启动后会自动刷新活动、实际参与抽奖、检查中奖，并按通知设置发送消息。",
    bullets: [
      rotate ? "本次请求多账号轮转。多个账号参与同一活动可能违反活动规则。" : "使用执行时生效的账号。切换账号会影响后续任务。",
      "停止调度只阻止后续任务，已经执行的操作不会撤回。",
    ],
    confirmLabel: "启动调度",
  });
  if (!confirmed) return;
  const status = await fetchJSON<AutoStatus>("/api/auto/start", {
    method: "POST",
    body: JSON.stringify({ rotate_accounts: rotate }),
  });
  renderAutoDock(status);
  // 服务端可能拒绝轮转（账号不足 2 个 / BILI_COOKIE 覆盖身份），以它的回执为准
  if (rotate && !status?.rotate_accounts) {
    showToast("定时调度已启动，但未启用多账号轮转", "info", "详见调度日志");
    return;
  }
  showToast(rotate ? "定时调度已启动（多账号轮转）" : "定时调度已启动", "success");
}

export async function stopAutoScheduler() {
  const ok = await openAppConfirm({
    eyebrow: "定时调度",
    title: "确定停止调度？",
    desc: "停止后不再启动新的定时任务，正在执行的任务会继续运行。",
    confirmLabel: "停止调度",
    cancelLabel: "继续运行",
  });
  if (!ok) return;
  renderAutoDock(await fetchJSON<AutoStatus>("/api/auto/stop", { method: "POST" }));
  showToast("定时调度已停止", "info");
}

export function bindAutoDock() {
  autoDockStartBtn?.addEventListener("click", () => {
    const startBtn = autoDockStartBtn as HTMLButtonElement;
    startBtn.disabled = true;
    startAutoScheduler()
      .catch((error) => showToast(sanitizeUserText(error.message || error) || "启动失败", "error"))
      .finally(() => {
        startBtn.disabled = false;
      });
  });
  autoDockStopBtn?.addEventListener("click", () => {
    const stopBtn = autoDockStopBtn as HTMLButtonElement;
    stopBtn.disabled = true;
    stopAutoScheduler()
      .catch((error) => showToast(sanitizeUserText(error.message || error) || "停止失败", "error"))
      .finally(() => {
        stopBtn.disabled = false;
      });
  });
}

export function renderAutoLogs(logs: Array<Record<string, unknown>>) {
  state.autoLogs = mergeAutoLogs(state.autoLogs, logs);
  const list = document.getElementById("auto-log-list");
  if (list) list.textContent = state.autoLogs.slice(-12).reverse().map(row =>
    `${String(row.ts || "").slice(5, 19).replace("T", " ")}  ${sanitizeUserText(row.message)}`
  ).join("\n") || "暂无记录";
}

export function autoLogKey(row: Record<string, unknown> | null | undefined) {
  return `${row?.ts || ""}|${row?.level || ""}|${row?.message || ""}`;
}

export function mergeAutoLogs(existing: Array<Record<string, unknown>> | null | undefined, incoming: Array<Record<string, unknown>> | null | undefined) {
  const map = new Map();
  for (const row of existing || []) {
    if (!row) continue;
    map.set(autoLogKey(row), row);
  }
  for (const row of incoming || []) {
    if (!row) continue;
    map.set(autoLogKey(row), row);
  }
  return Array.from(map.values()).slice(-80);
}
