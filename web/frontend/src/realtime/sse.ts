import type { JobStatus } from "../types";
import { state } from "../state";
import { fetchJSON } from "../api/client";
import { loadActivities, loadSummary } from "../activities/index";
import { loadRecentJobs } from "../jobs/history";
import { ensureAutoPolling, renderAutoLogs, renderAutoDock } from "../auto/index";
import { appendJobLogChunk, applyRunningJobView, finishJobOnce, handleJobCompletion, hideQrcodeModal, mergeJobProgress, startPolling, stopJobPolling, updateJobUI } from "../jobs/index";
import { clearActionButtonLoading } from "../utils/motion";
import { showToast } from "../shell/toast";

function connectionStatus(text: string, online = false) {
  const status = document.getElementById("connection-status");
  if (!status) return;
  status.textContent = text;
  status.classList.toggle("is-online", online);
}

export const SSE_WATCHDOG_MS = 45000;

export const SSE_RECONNECT_MS = 3000;

export function markSseActive() {
  state.sseLastActive = Date.now();
}

export function stopSseWatchdog() {
  if (state.sseWatchdog) {
    window.clearInterval(state.sseWatchdog);
    state.sseWatchdog = null;
  }
}

export function startSseWatchdog() {
  stopSseWatchdog();
  state.sseWatchdog = window.setInterval(() => {
    if (Date.now() - state.sseLastActive > SSE_WATCHDOG_MS) {
      console.warn("SSE heartbeat timeout, fallback to polling");
      fallbackToPolling();
    }
  }, 5000);
}

export function closeEventSource() {
  if (state.eventSource) {
    try {
      state.eventSource.close();
    } catch {
      /* ignore */
    }
    state.eventSource = null;
  }
  stopSseWatchdog();
  state.sseHealthy = false;
}

function fallbackToPolling() {
  closeEventSource();
  const unsupported = typeof EventSource === "undefined";
  if (!unsupported) connectionStatus("正在重连");
  if (!state.sseReconnectTimer) {
    state.sseReconnectTimer = window.setTimeout(async () => {
      if (unsupported && state.currentJob?.state !== "running") {
        const previous = state.currentJob;
        try {
          const job = await loadSummary();
          if (job && previous === state.currentJob) handleSseMessage("job.snapshot", job);
          if (job?.id !== previous?.id) void Promise.allSettled([loadActivities(), loadRecentJobs()]);
          connectionStatus("定时刷新");
        } catch {
          connectionStatus("刷新失败");
        }
      }
      state.sseReconnectTimer = null;
      startRealtime(true);
    }, unsupported ? 15000 : SSE_RECONNECT_MS);
  }
  startPolling();
  if (state.autoDockOpen || state.autoScheduler?.state === "running") ensureAutoPolling();
}

export function handleSseMessage(eventName: string, payload: Record<string, any>) {
  markSseActive();
  const current = state.currentJob;
  if (eventName === "job.snapshot" || eventName === "job.created") {
    const job: JobStatus = { ...payload, state: payload.state || "running" };
    const same = !!current?.id && job.id === current.id;
    if (eventName === "job.created" && (same || Number(job.id) < Number(current?.id))) return;
    if (same && current.state !== "running") return;
    if (!same && current?.state === "running") {
      clearActionButtonLoading();
      if (current.action === "login") hideQrcodeModal();
      if (job.state !== "running") void loadRecentJobs();
    }
    if (job.state === "running") {
      applyRunningJobView(job);
    } else if (same) {
      void finishJobOnce(job);
    } else {
      state.currentJob = job;
      updateJobUI(job);
    }
    return;
  }

  if (eventName.startsWith("job.")) {
    if (eventName === "job.terminal" && Number(payload.id) > Number(current?.id || 0)) {
      void finishJobOnce(payload);
      return;
    }
    if (current?.state !== "running" || payload.id !== current.id) return;
    if (eventName === "job.progress") applyRunningJobView(mergeJobProgress(payload));
    if (eventName === "job.log" && payload.chunk) appendJobLogChunk(String(payload.chunk));
    if (eventName === "job.terminal") void finishJobOnce({ ...current, ...payload });
    return;
  }

  if (eventName === "auto.snapshot") {
    renderAutoDock(payload);
    return;
  }

  if (eventName === "auto.log") {
    const row = {
      ts: payload.log_ts || "",
      level: payload.level || "info",
      message: payload.message || "",
    };
    renderAutoLogs([row]);
  }
}

export function startRealtime(reconnect = false) {
  if (state.eventSource || state.sseReconnectTimer) return;
  if (typeof EventSource === "undefined") {
    if (!reconnect) connectionStatus("定时刷新");
    return fallbackToPolling();
  }
  try {
    const es = new EventSource("/api/events");
    state.eventSource = es;
    const bind = (name: string) => {
      es.addEventListener(name, (ev: Event) => {
        if (state.eventSource !== es) return;
        try {
          const payload = JSON.parse((ev as MessageEvent).data || "{}");
          if (name === "job.snapshot") {
            const current = state.currentJob;
            state.sseHealthy = true;
            connectionStatus("实时更新", true);
            stopJobPolling();
            // 重连时当前槽可能已换任务。按原编号读取漏掉的终态，避免把新任务当成旧任务的回执。
            if (current?.state === "running" && current.id && current.id !== payload.id) {
              void fetchJSON<JobStatus>(`/api/jobs/${current.id}`).then(job => {
                if (job.state !== "running") return handleJobCompletion(job);
              }).catch(() => showToast("上一个任务的结果暂时无法确认，请核对最近任务", "warning"));
            } else if (reconnect && current?.state !== "running") {
              void Promise.allSettled([loadSummary(), loadActivities(), loadRecentJobs()]);
            }
          }
          handleSseMessage(name, payload);
        } catch (error) {
          console.error("SSE parse failed", name, error);
          fallbackToPolling();
        }
      });
    };
    ["heartbeat", "job.snapshot", "job.created", "job.progress", "job.log", "job.terminal", "auto.snapshot", "auto.log"].forEach(bind);
    es.onerror = () => {
      if (state.eventSource === es) fallbackToPolling();
    };
    markSseActive();
    startSseWatchdog();
  } catch {
    fallbackToPolling();
  }
}
