import type { JobStatus } from "../types";
import { ACTION_LABELS, COMMENT_OPTIONAL_PATTERNS, FORWARD_REQUIRED_ACTIONS, INTERACT_REQUIRED_ACTIONS, RESERVE_REQUIRED_ACTIONS } from "../dom";
import { escapeHtml, sanitizeUserText, truncateText } from "../utils/text";

interface ActionResult {
  action?: string;
  ok?: boolean | null;
  detail?: string;
  extra?: {
    outcome_unknown?: boolean;
    state_unknown?: boolean;
    ownership_unknown?: boolean;
    skipped?: boolean;
    optional?: boolean;
    created_dynamic_id?: string;
  };
  [key: string]: unknown;
}

function commentFailureOptional(action: ActionResult) {
  if (!action || action.action !== "comment" || action.ok) return false;
  if (action.extra?.outcome_unknown || action.extra?.state_unknown || action.partial) return false;
  if (action.extra?.optional) return true;
  const detail = String(action.detail || "");
  return COMMENT_OPTIONAL_PATTERNS.some((pattern) => pattern.test(detail));
}

function participationSucceeded(actions: ActionResult[], lotteryType: string) {
  const actionMap = new Map((actions || []).map((item) => [item?.action, item]));
  if (lotteryType === "预约抽奖") {
    return RESERVE_REQUIRED_ACTIONS.every((name) => actionMap.get(name)?.ok === true);
  }
  if (lotteryType === "互动抽奖") {
    if (!INTERACT_REQUIRED_ACTIONS.every((name) => actionMap.get(name)?.ok === true)) return false;
    const comment = actionMap.get("comment");
    if (comment && comment.ok !== true && !commentFailureOptional(comment)) return false;
    return true;
  }
  if (lotteryType === "转发抽奖") {
    return FORWARD_REQUIRED_ACTIONS.every((name) => actionMap.get(name)?.ok === true);
  }
  return actions.every((item) => item?.ok === true);
}

export function payloadJoinedSuccess(payload: Record<string, any> | null | undefined) {
  if (payload?.status !== "joined" || payload.outcome_unknown) return false;
  const actions = payload?.actions || [];
  if (!Array.isArray(actions) || !actions.length) return false;
  return participationSucceeded(actions, payload?.lottery_type || "");
}

export function summarizeTripleResult(result: Record<string, any>) {
  const items = activities(result);
  const joined = items.filter(payloadJoinedSuccess).length;
  const unknown = items.filter(item => item?.outcome_unknown).length;
  const total = Array.isArray(result.targets) ? Math.max(result.targets.length, items.length) : items.length;
  return { joined, unknown, total, failed: total - joined, missing: total - items.length };
}

function renderActionChips(actions: ActionResult[]) {
  if (!actions?.length) return "";
  return `
    <div class="participation-result-steps">
      ${actions
        .map((item) => {
          let label = (ACTION_LABELS as Record<string, string>)[item?.action || ""] || item?.action || "步骤";
          let stepState = "skipped";
          let icon = "○";
          if (item?.extra?.outcome_unknown || item?.partial || item?.ok == null) {
            stepState = "uncertain";
            icon = "?";
            label += "待核实";
          } else if (item?.extra?.state_unknown) {
            label += "未执行";
          } else if (item?.extra?.skipped) {
            label += "已跳过";
          } else if (commentFailureOptional(item)) {
            label += "受限";
          } else if (item?.ok === true) {
            stepState = "done";
            icon = "✓";
            if (item?.extra?.ownership_unknown) label += "（未取得 ID）";
          } else if (item?.ok === false) {
            stepState = "failed";
            icon = "×";
          }
          return `<span class="participation-result-step ${stepState}">${icon} ${escapeHtml(label)}</span>`;
        })
        .join("")}
    </div>`;
}

function activities(result: Record<string, any>) {
  const items = Array.isArray(result.items) ? result.items : result.completed;
  return Array.isArray(items) ? items : [];
}

export function participationSummary(job: JobStatus) {
  if (job.action !== "participate" && job.action !== "participate_triple") return "";
  const result = job.result || {};
  if (job.state === "cancelled") return "任务已取消";
  if (job.state === "interrupted") return "进程退出，参与已中断";
  if (job.action === "participate" && job.attention === "incomplete" && payloadJoinedSuccess(result)) {
    return "参与条件已满足，本机记录不完整";
  }
  if (job.action !== "participate_triple" || !activities(result).length) return "";
  const { total, joined, unknown, failed, missing } = summarizeTripleResult(result);
  const remaining = failed - unknown - missing;
  return [`${total} 个活动`, joined && `${joined} 个已参与`, unknown && `${unknown} 个待核实`,
    remaining && `${remaining} 个未完成`, missing && `${missing} 个无回执`].filter(Boolean).join(" · ");
}

function opusLink(label: string, id: unknown) {
  if (typeof id !== "string" || !/^\d{18,19}$/.test(id)) return "";
  return `<a href="https://www.bilibili.com/opus/${id}" target="_blank" rel="noopener noreferrer">${label} ${id}</a>`;
}

export function renderParticipationReceipts(job: JobStatus) {
  if (job.action !== "participate" && job.action !== "participate_triple") return "";
  const result = job.result || {};
  if (result.skipped || job.state === "running" || !job.result) return "";
  const items = job.action === "participate" ? [result] : activities(result);
  const targets = Array.isArray(result.targets) && result.targets.length ? result.targets : items;
  if (!targets.length) return "";
  const rows = targets.map(target => {
    const id = target?.dynamic_id;
    const item = items.find(row => row?.dynamic_id === id) || target || {};
    const kind = item.lottery_type || target?.lottery_type;
    const title = sanitizeUserText(item.activity_title || target?.activity_title || kind || "参与活动");
    const actions: ActionResult[] = Array.isArray(item.actions) ? item.actions : [];
    const repost = actions.find(a => a?.action === "repost" && a.ok && !a.partial &&
      !a.extra?.outcome_unknown && !a.extra?.skipped && !a.extra?.ownership_unknown);
    const created = repost?.extra?.created_dynamic_id;
    const source = opusLink("原动态", id);
    const forward = created !== id ? opusLink("我的转发", created) : "";
    const uncertain = item.outcome_unknown || actions.some(a => a?.extra?.outcome_unknown || a?.partial);
    const joined = !uncertain && payloadJoinedSuccess(item);
    const status = uncertain ? "待核实" : joined ? "已参与" : !actions.length ? "无回执"
      : job.state === "cancelled" ? "已停止" : "未完成";
    const tone = joined ? "success" : !uncertain && actions.length && job.state === "error" ? "failed" : "skipped";
    return `
      <div class="participation-result-item">
        <div class="participation-result-item-title" title="${escapeHtml(title)}">${escapeHtml(truncateText(title, 42))}</div>
        ${kind && title !== kind ? `<span class="participation-result-item-meta">${escapeHtml(kind)}</span>` : ""}
        <span class="participation-result-status ${tone}">${status}</span>
        ${actions.length ? renderActionChips(actions) : `<p class="caption">${escapeHtml(sanitizeUserText(item.message) || "没有步骤回执，无法判断执行结果。")}</p>`}
        ${source || forward ? `<div class="receipt-links">${source}${forward}</div>` : ""}
        ${item.receipt_incomplete && (job.action === "participate_triple" || uncertain) ? '<p class="receipt-warning">本机记录不完整，自动清理可能无法识别本次操作。</p>' : ""}
      </div>`;
  });
  return `<div class="participation-result-list">${rows.join("")}</div>`;
}
