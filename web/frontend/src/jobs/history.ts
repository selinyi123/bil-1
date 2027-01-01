import { fetchJSON } from "../api/client";
import type { JobStatus } from "../types";
import { formatUnixTimestamp, jobStateLabels } from "../utils/format";
import { escapeHtml, sanitizeUserText } from "../utils/text";
import { participationSummary, renderParticipationReceipts } from "./participation";
import { cleanupReceipt, renderCleanupReceipt } from "./cleanup";

type Entry = JobStatus & { id: number; state: string; attention: string };
const filter = document.getElementById("history-attention")!;
const more = document.getElementById("history-more")!;
const list = document.getElementById("history-list")!;
const detail = document.getElementById("history-detail") as HTMLDialogElement;
const refresh = document.getElementById("history-refresh")!;
const error = document.getElementById("history-error")!;
let entries: Entry[] = [];
let request = 0;
let detailGeneration = 0;

function origin(job: Entry) {
  return (job.source === "auto" ? "定时" : "手动") + (job.account_uid ? ` · UID ${job.account_uid}` : "");
}

function render() {
  const attention = entries.filter(job => job.attention);
  filter.textContent = `只看需留意 (${attention.length})`;
  const filtered = filter.getAttribute("aria-pressed") === "true";
  const rows = filtered ? attention : entries;
  const expanded = more.getAttribute("aria-expanded") === "true";
  more.hidden = rows.length <= 4;
  more.textContent = expanded ? "收起" : `查看全部 ${rows.length} 条`;
  const focused = (document.activeElement as HTMLElement)?.dataset.jobId;
  list.innerHTML = rows.slice(0, expanded ? rows.length : 4).map(job => {
    const status = job.attention || job.state;
    const when = job.started_at ? formatUnixTimestamp(job.started_at).slice(5) : "—";
    return `<button class="history-row" data-job-id="${job.id}" type="button">
      <span class="history-time">${when}</span>
      <span class="history-label">${escapeHtml(job.label || job.action)}</span>
      <span class="history-origin">${escapeHtml(origin(job))}</span>
      <span class="history-state" data-state="${escapeHtml(status)}">${jobStateLabels[status] || "未知"}</span>
      <span aria-hidden="true">›</span>
    </button>`;
  }).join("") || `<p class="caption">${filtered ? "当前记录没有需留意的任务。" : "暂无任务。刷新活动、参与或检查中奖后，可在这里查看结果。"}</p>`;
  if (focused) (list.querySelector<HTMLElement>(`[data-job-id="${CSS.escape(focused)}"]`) || filter).focus({ preventScroll: true });
}

export async function loadRecentJobs() {
  const seq = ++request;
  list.setAttribute("aria-busy", "true");
  try {
    const { jobs } = await fetchJSON<{ jobs: Entry[] }>("/api/jobs/recent?limit=30");
    if (seq !== request) return;
    entries = jobs.filter(job => Number.isSafeInteger(job.id) && job.id > 0);
    error.hidden = true;
    if (!detail.open) render();
  } catch {
    if (seq !== request) return;
    error.textContent = entries.length ? "更新失败，仍显示上次读取的记录。" : "读取任务记录失败，请点击刷新。";
    error.hidden = false;
    if (!entries.length) list.textContent = "";
  } finally {
    if (seq === request) list.setAttribute("aria-busy", "false");
  }
}

function advice(attention: string, result: Record<string, unknown>) {
  if (attention === "unknown") return "部分操作没有收到确认。请先到 B 站核实，避免重复参与或清理。";
  if (attention === "incomplete") return "请检查本机磁盘空间和写入权限。已执行的操作仍可能生效，请先核对结果，避免重复提交。";
  if (attention === "interrupted") return "任务中断，已完成的操作可能仍然生效。请先核对记录。";
  const failed = Array.isArray(result.sources)
    ? result.sources.filter(item => item && typeof item === "object" && "error" in item).map(item => item.source_id)
    : result.failed_source_ids;
  if (Array.isArray(failed) && failed.length) return `检查失败的数据源有 ${failed.join("、")}。可到数据源页单独检查。`;
  if (result.delivery_unconfirmed) return "通知未确认送达，请检查通知设置及未读消息。";
  if (result.ack_failed || result.dm_incomplete) return "部分私信尚未核对或标记已读，请到 B 站确认。";
  if (attention === "partial") return "只有部分步骤完成，请先核对日志再操作。";
  return "";
}

async function showDetail(entry: Entry) {
  const message = document.getElementById("history-message")!;
  const note = document.getElementById("history-advice")!;
  const receipts = document.getElementById("history-receipts")!;
  const logPanel = document.getElementById("history-log-panel") as HTMLDetailsElement;
  const log = document.getElementById("history-log")!;
  const meta = document.getElementById("history-meta")!;
  const id = String(entry.id);
  const opened = ++detailGeneration;
  const name = entry.action === "participate" ? "参与活动" : entry.label || entry.action;
  document.getElementById("history-title")!.textContent = `${name} · #${id}`;
  meta.textContent = `${origin(entry)} · ${formatUnixTimestamp(entry.started_at)}`;
  message.textContent = "正在读取任务详情…";
  receipts.replaceChildren();
  note.hidden = logPanel.hidden = receipts.hidden = true;
  detail.showModal();
  detail.querySelector(".confirm-panel")?.scrollTo(0, 0);
  try {
    const job = await fetchJSON<JobStatus>(`/api/jobs/${id}`);
    if (!detail.open || opened !== detailGeneration) return;
    if (job.id !== entry.id) throw new Error();
    const elapsed = Number(job.finished_at) - Number(job.started_at);
    if (job.started_at && job.finished_at && elapsed >= 0) {
      const duration = document.createElement("span");
      duration.textContent = elapsed ? `耗时 ${elapsed} 秒` : "耗时不足 1 秒";
      meta.append(duration);
    }
    const attention = job.attention ?? entry.attention;
    const status = attention && attention !== "incomplete" ? attention : job.state || entry.state;
    message.textContent = participationSummary(job) ||
      [jobStateLabels[status], sanitizeUserText(job.message)].filter(Boolean).join(" · ");
    note.textContent = job.state === "cancelled" && attention === "partial"
      ? "停止前已经完成的操作仍然有效。请核对下方步骤。" : advice(attention, job.result || {});
    note.hidden = !note.textContent;
    const cleanup = cleanupReceipt(job);
    receipts.setAttribute("aria-label", cleanup ? "清理明细" : "参与回执");
    if (cleanup) renderCleanupReceipt(receipts, { ...cleanup, ready: false });
    else receipts.innerHTML = renderParticipationReceipts(job);
    receipts.hidden = !receipts.childElementCount;
    log.textContent = sanitizeUserText(job.log) || "没有可显示的日志。";
    logPanel.open = receipts.hidden;
    logPanel.hidden = false;
    log.scrollTop = 0;
  } catch (err) {
    if (!detail.open || opened !== detailGeneration) return;
    message.textContent = (err as { httpStatus?: number }).httpStatus === 404
      ? "任务记录已清理，请关闭后刷新列表。" : "暂时无法读取这条任务，请稍后再试。";
  }
}

export function bindHistory() {
  filter.addEventListener("click", () => {
    filter.setAttribute("aria-pressed", String(filter.getAttribute("aria-pressed") !== "true"));
    more.setAttribute("aria-expanded", "false");
    render();
  });
  more.addEventListener("click", () => {
    more.setAttribute("aria-expanded", String(more.getAttribute("aria-expanded") !== "true"));
    render();
  });
  refresh.addEventListener("click", loadRecentJobs);
  list.addEventListener("click", event => {
    const id = (event.target as Element).closest<HTMLElement>("[data-job-id]")?.dataset.jobId;
    const entry = entries.find(job => job.id === Number(id));
    if (entry) void showDetail(entry);
  });
  detail.addEventListener("close", render);
  void loadRecentJobs();
}
