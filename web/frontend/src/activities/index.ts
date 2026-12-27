/* eslint-disable */
/** Migrated from web/static/app.js — logic preserved. */

import { initialFilters, state } from "../state";
import { switchSection } from "../shell/nav";
import { fetchJSON } from "../api/client";
import { isSetupComplete } from "../account/index";
import { activitiesBody, activitiesCards, filterDrawWindowHint, filterResultSummary, pagination, statsGrid } from "../dom";
import { bindActionButtons } from "../jobs/index";
import { showToast } from "../shell/toast";
import { activityStatusTone, badgeClass, formatFilterSummary, formatHeat, formatLastParticipation, formatLotteryTime, isLotterySoon, lotteryTypeTone } from "../utils/format";
import { animateStatValue, flashFilterPill, playActivityListEnter, pulseFilterSummary } from "../utils/motion";
import { escapeHtml, safeUrl, truncateText } from "../utils/text";
import { renderSources } from "../watch/index";
import type { JobStatus } from "../types";
import type { LastParticipation } from "../utils/format";

interface ActivityItem {
  dynamic_id?: unknown;
  activity_title?: string;
  prize?: string;
  activity_status?: string;
  lottery_type?: string;
  lottery_time?: string | null;
  source_url?: string;
  can_participate?: boolean;
  heat_missing?: boolean;
  repost_count?: number | string;
  last_participation?: LastParticipation | null;
}

interface ActivitiesPayload {
  items?: ActivityItem[];
  page?: number | string;
  pages?: number | string;
  total?: number | string;
  triple_targets?: TripleTargetsData | null;
}

interface TripleTargetItem {
  dynamic_id?: unknown;
  activity_title?: string;
  lottery_type?: string;
  activity_status?: string;
}

interface TripleTargetsData {
  count: number;
  limit: number;
  items: unknown[];
}

interface SummaryPayload {
  user_status_counts?: Record<string, number>;
  counts?: Record<string, number>;
  total_count?: number;
  new_count?: number;
  sources?: Array<{ id: string | number }> | null;
  job?: JobStatus | null;
}

export function renderStats(summary: SummaryPayload) {
  if (!statsGrid) return;
  const counts: Record<string, number> = summary.user_status_counts || {};
  const drawCounts: Record<string, number> = summary.counts || {};
  const cards = [
    { key: "total", label: "活动总数", value: summary.total_count || 0 },
    { key: "pending", label: "未参加", value: counts["未参加"] || 0 },
    { key: "joined", label: "已参加", value: counts["已参加"] || 0 },
    { key: "ended", label: "已结束", value: counts["已结束"] || 0 },
    { key: "active", label: "进行中", value: drawCounts.active || 0 },
    { key: "new", label: "上次新入库", value: summary.new_count ?? 0 },
  ];
  const previous: Record<string, number> = state.statValues || {};
  statsGrid.innerHTML = cards.map((card, index) => {
    const tag = card.key === "new" ? "article" : "button";
    return `<${tag} class="stat-card is-entering" style="--card-delay:${index * 55}ms" data-stat-key="${card.key}">
      <span class="stat-label">${card.label}</span>
      <span class="stat-value">${escapeHtml(previous[card.key] ?? card.value)}</span>
    </${tag}>`;
  }).join("");
  cards.forEach((card) => {
    const valueEl = statsGrid!.querySelector<HTMLElement>(`[data-stat-key="${card.key}"] .stat-value`);
    animateStatValue(valueEl, previous[card.key] ?? card.value, card.value);
  });
  state.statValues = Object.fromEntries(cards.map((card) => [card.key, card.value] as const));
}

export function buildActivityParticipateBtn(item: ActivityItem) {
  if (item.can_participate) {
    const dynamicId = escapeHtml(item.dynamic_id);
    return `<span class="activity-participate-actions">
      <button class="btn btn-primary btn-compact btn-pill" data-action="participate" data-dynamic-id="${dynamicId}">参与</button>
    </span>`;
  }
  return `<span class="caption">—</span>`;
}

export function buildActivityLastNote(item: ActivityItem) {
  if (!item.last_participation) return "";
  return `<div class="last-result ${escapeHtml(item.last_participation.status || "")}">上次：${escapeHtml(formatLastParticipation(item.last_participation))}</div>`;
}

export function buildActivityLink(item: ActivityItem) {
  if (item.source_url) {
    return `<a class="activity-link" href="${escapeHtml(safeUrl(item.source_url))}" target="_blank" rel="noopener">打开动态</a>`;
  }
  return `<span class="caption">—</span>`;
}

export function renderActivityTableRow(item: ActivityItem, index = 0) {
  const title = escapeHtml(item.activity_title || item.prize || "未知活动");
  const statusTone = activityStatusTone(item.activity_status || "");
  const soon = isLotterySoon(item.lottery_time);
  const typeTone = lotteryTypeTone(item.lottery_type || "");
  return `
    <tr class="activity-row is-${statusTone}${soon ? " is-soon" : ""}" data-dynamic-id="${escapeHtml(item.dynamic_id || "")}" style="--row-delay:${Math.min(index, 12) * 28}ms">
      <td class="activity-cell">
        <div class="activity-title">${title}</div>
        ${buildActivityLastNote(item)}
      </td>
      <td class="link-cell">${buildActivityLink(item)}</td>
      <td class="chip-cell"><span class="type-chip type-chip--${typeTone}">${escapeHtml(item.lottery_type)}</span></td>
      <td class="heat-cell"><span class="heat-pill${item.heat_missing ? " heat-pill-missing" : ""}">${formatHeat(item)}</span></td>
      <td class="chip-cell"><span class="${badgeClass(item.activity_status || "")}">${escapeHtml(item.activity_status)}</span></td>
      <td class="time-cell"><span class="time-pill${soon ? " is-soon" : ""}">${escapeHtml(formatLotteryTime(item.lottery_time))}</span></td>
      <td class="chip-cell action-cell">${buildActivityParticipateBtn(item)}</td>
    </tr>`;
}

export function renderActivityCard(item: ActivityItem, index = 0) {
  const title = escapeHtml(item.activity_title || item.prize || "未知活动");
  const statusTone = activityStatusTone(item.activity_status || "");
  const ended = statusTone === "ended" ? " is-ended" : "";
  const soon = isLotterySoon(item.lottery_time);
  const typeTone = lotteryTypeTone(item.lottery_type || "");
  return `
    <article class="activity-card is-${statusTone}${ended}${soon ? " is-soon" : ""}" data-dynamic-id="${escapeHtml(item.dynamic_id || "")}" style="--row-delay:${Math.min(index, 12) * 28}ms">
      <div class="activity-card-head">
        <h3 class="activity-card-title">${title}</h3>
        <span class="${badgeClass(item.activity_status || "")}">${escapeHtml(item.activity_status)}</span>
      </div>
      ${buildActivityLastNote(item)}
      <div class="activity-card-meta">
        <span class="type-chip type-chip--${typeTone}">${escapeHtml(item.lottery_type)}</span>
        <span class="heat-pill${item.heat_missing ? " heat-pill-missing" : ""}">${formatHeat(item)}</span>
        <span class="time-pill${soon ? " is-soon" : ""}">${escapeHtml(formatLotteryTime(item.lottery_time))}</span>
      </div>
      <div class="activity-card-actions">
        ${buildActivityLink(item)}
        ${buildActivityParticipateBtn(item)}
      </div>
    </article>`;
}

// 竞态防护：翻页/筛选快速切换时，只接受最新一次请求的响应
let activitiesLoadSeq = 0;

export function showLocalActivities() {
  // 冷启动的账号网络检查可能较慢，先展示本机库，身份确认后由启动流程重取候选。
  if (!activitiesLoadSeq) void loadActivities();
}

function renderActivitiesLoading() {
  const html = `<tr class="empty-row"><td colspan="7"><div class="activity-empty activity-loading">正在加载活动…</div></td></tr>`;
  activitiesBody!.innerHTML = html;
  if (activitiesCards) {
    activitiesCards.innerHTML = `<div class="activity-empty activity-loading">正在加载活动…</div>`;
  }
}

function renderActivitiesError(message: unknown) {
  const text = escapeHtml(String(message || "未知错误"));
  const block = `<div class="activity-empty activity-error" role="alert">
    <span>活动加载失败，${text}</span>
    <button type="button" class="btn btn-secondary btn-compact btn-pill" data-activities-retry>重试</button>
  </div>`;
  activitiesBody!.innerHTML = `<tr class="empty-row"><td colspan="7">${block}</td></tr>`;
  if (activitiesCards) activitiesCards.innerHTML = block;
  if (filterResultSummary) filterResultSummary.hidden = true;
  pagination?.replaceChildren();
  document.querySelectorAll("[data-activities-retry]").forEach(button => button.addEventListener("click", loadActivities));
}

export function renderActivities(payload: ActivitiesPayload) {
  const items = payload.items || [];

  if (filterResultSummary) {
    filterResultSummary.innerHTML = formatFilterSummary(payload);
    filterResultSummary.hidden = false;
    pulseFilterSummary();
  }

  if (!items.length) {
    activitiesBody!.innerHTML = `<tr class="empty-row"><td colspan="7"><div class="activity-empty">没有匹配的活动<span class="activity-empty-hint">试试调整筛选或换个关键词</span></div></td></tr>`;
    if (activitiesCards) {
      activitiesCards.innerHTML = `<div class="activity-empty">没有匹配的活动<span class="activity-empty-hint">试试调整筛选或换个关键词</span></div>`;
    }
  } else {
    activitiesBody!.innerHTML = items.map((item, index) => renderActivityTableRow(item, index)).join("");
    if (activitiesCards) {
      activitiesCards.innerHTML = items.map((item, index) => renderActivityCard(item, index)).join("");
    }
    playActivityListEnter();
  }

  const page = Number(payload.page) || 1;
  const pages = Math.max(1, Number(payload.pages) || 1);
  const total = Number(payload.total) || 0;
  pagination!.innerHTML = `
    <span class="caption pagination-summary">第 ${page} / ${pages} 页 · 本页 ${items.length} 条 · 共 ${total} 条</span>
    <div class="action-row pagination-actions">
      <button class="btn btn-secondary btn-compact btn-pill" id="page-prev" ${page <= 1 ? "disabled" : ""}>上一页</button>
      <button class="btn btn-secondary btn-compact btn-pill" id="page-next" ${page >= pages ? "disabled" : ""}>下一页</button>
    </div>`;

  document.getElementById("page-prev")?.addEventListener("click", () => {
    state.page = Math.max(1, state.page - 1);
    loadActivities();
  });
  document.getElementById("page-next")?.addEventListener("click", () => {
    state.page += 1;
    loadActivities();
  });
  bindActionButtons();
}

let summaryLoadSeq = 0;
export async function loadSummary() {
  const seq = ++summaryLoadSeq;
  const summary = await fetchJSON<SummaryPayload>("/api/summary");
  if (seq !== summaryLoadSeq) return;
  renderStats(summary);
  renderSources(summary.sources);
  return summary.job;
}

export function setFilterPillGroup(selector: string, activeButton: Element) {
  document.querySelectorAll(selector).forEach((item) => {
    const active = item === activeButton;
    item.classList.toggle("active", active);
    item.setAttribute("aria-pressed", active ? "true" : "false");
  });
  flashFilterPill(activeButton as HTMLElement);
}

export function setStatusFilter(value: string, draw = "") {
  state.filters.status = value;
  state.filters.draw = draw;
  document.querySelectorAll<HTMLElement>("[data-filter-status], [data-filter-draw]").forEach(button => {
    const active = draw ? button.dataset.filterDraw === draw : button.dataset.filterStatus === value;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
}

export function setDrawWindowFilter(value: string) {
  state.filters.drawWindow = value || "";
  document.querySelectorAll("[data-filter-draw-window]").forEach((button) => {
    const isActive = (button.getAttribute("data-filter-draw-window") || "") === state.filters.drawWindow;
    button.classList.toggle("active", isActive);
    button.setAttribute("aria-pressed", isActive ? "true" : "false");
    if (isActive) flashFilterPill(button as HTMLElement);
  });
  if (filterDrawWindowHint) {
    filterDrawWindowHint.hidden = !state.filters.drawWindow;
  }
}

export function updateDrawWindowHint() {
  if (!filterDrawWindowHint || !state.filters.drawWindow) return;
  filterDrawWindowHint.textContent = "仅筛选你已参加、且 3 天内即将开奖的活动";
}

export function buildActivityFilterQueryParams() {
  const params = new URLSearchParams();
  if (state.filters.draw) params.set("draw", state.filters.draw);
  if (state.filters.q) params.set("q", state.filters.q);
  if (state.filters.type) params.set("type", state.filters.type);
  if (state.filters.status) params.set("status", state.filters.status);
  if (state.filters.drawWindow) params.set("draw_window", state.filters.drawWindow);
  if (state.filters.sort) params.set("sort", state.filters.sort);
  if (state.filters.order) params.set("order", state.filters.order);
  return params;
}

export function renderTripleParticipateBar(
  data: TripleTargetsData | null = state.tripleFilterKey === getActiveFilterKey() ? state.tripleTargets : null
) {
  const bar = document.getElementById("triple-participate-bar");
  const descEl = document.getElementById("triple-participate-desc");
  const targetsEl = document.getElementById("triple-participate-targets");
  const btn = document.getElementById("triple-participate-btn");
  const labelEl = document.getElementById("triple-participate-btn-label");
  if (!btn || !targetsEl || !labelEl) return;
  const btnEl = btn as HTMLButtonElement;
  btnEl.removeAttribute("aria-disabled");

  const items = (data?.items || []) as TripleTargetItem[];
  const count = items.length;
  const jobRunning = state.currentJob?.state === "running";
  const setupOk = isSetupComplete();

  let tone = "blocked";
  if (setupOk && jobRunning) tone = "running";
  else if (setupOk && count > 0) tone = "ready";
  else if (setupOk) tone = "empty";

  if (bar) {
    bar.dataset.tone = tone;
    bar.classList.toggle("is-ready", tone === "ready");
    bar.classList.toggle("is-empty", tone === "empty");
    bar.classList.toggle("is-blocked", tone === "blocked");
    bar.classList.toggle("is-running", tone === "running");
  }

  if (!setupOk) {
    if (descEl) descEl.textContent = "完成登录与 LLM 配置后，可一键并行参与最多 3 个活动";
    targetsEl.innerHTML = `<span class="triple-participate-empty">需先完成登录与 LLM 配置</span>`;
    btnEl.disabled = true;
    labelEl.textContent = "三连参与";
    return;
  }

  if (!data) {
    if (descEl) descEl.textContent = "正在更新候选活动…";
    targetsEl.replaceChildren();
    btnEl.disabled = true;
    labelEl.textContent = "三连参与";
    return;
  }

  if (count <= 0) {
    if (descEl) descEl.textContent = "当前筛选列表下没有可参与的未参加活动";
    targetsEl.innerHTML = `<span class="triple-participate-empty">暂无可参与目标</span>`;
    btnEl.disabled = true;
    labelEl.textContent = "三连参与";
    return;
  }

  if (descEl) {
    const sortHint =
      state.filters.sort === "heat"
        ? state.filters.order === "asc"
          ? "（按热度升序）"
          : "（按热度降序）"
        : "";
    descEl.textContent = `点击后将实际参与以下 ${count} 个活动${sortHint}`;
  }
  targetsEl.innerHTML = items
    .map(
      (item, index) => `
      <span class="triple-target-chip is-entering type-${lotteryTypeTone(item.lottery_type || "")}" style="--chip-delay:${index * 55}ms" title="${escapeHtml(item.activity_title || item.dynamic_id)}">
        <span class="triple-target-chip-index">${index + 1}</span>
        <span class="triple-target-chip-title">${escapeHtml(truncateText(item.activity_title || item.dynamic_id))}</span>
        <span class="triple-target-chip-type">${escapeHtml(item.lottery_type || "")}</span>
      </span>`
    )
    .join("");
  btnEl.disabled = jobRunning;
  labelEl.textContent = count >= 3 ? "三连参与 (3)" : `三连参与 (${count})`;
}

export function buildActivityFilterJobParams() {
  const params: Record<string, string | string[]> = {
    expected_dynamic_ids: (state.tripleTargets.items as TripleTargetItem[]).map(item => String(item.dynamic_id)),
  };
  if (state.filters.draw) params.draw = state.filters.draw;
  if (state.filters.q) params.q = state.filters.q;
  if (state.filters.type) params.lottery_type = state.filters.type;
  if (state.filters.status) params.status = state.filters.status;
  if (state.filters.drawWindow) params.draw_window = state.filters.drawWindow;
  if (state.filters.sort) params.sort = state.filters.sort;
  if (state.filters.order) params.order = state.filters.order;
  return params;
}

export function getActiveFilterKey() {
  return JSON.stringify([state.account?.mid, state.filters]);
}

export function computeTripleTargetsFromItems(items: ActivityItem[] | null | undefined) {
  const eligible = (items || []).filter(
    (item) => item?.can_participate && item.activity_status === "未参加"
  );
  const picked = eligible.slice(0, 3);
  return {
    count: picked.length,
    limit: 3,
    items: picked.map((item) => ({
      dynamic_id: String(item.dynamic_id || ""),
      activity_title: String(item.activity_title || item.prize || "未知活动"),
      lottery_type: String(item.lottery_type || ""),
      activity_status: String(item.activity_status || ""),
    })),
  };
}

export function resolveTripleTargets(payload: ActivitiesPayload) {
  if (payload?.triple_targets && Array.isArray(payload.triple_targets.items)) {
    return payload.triple_targets;
  }
  if (state.page === 1) {
    return computeTripleTargetsFromItems(payload?.items || []);
  }
  return null;
}

let searchTimer: number | null = null;

export function canUseTripleTargets() {
  return isSetupComplete() && state.tripleTargets.items.length > 0 && state.tripleFilterKey === getActiveFilterKey();
}

function invalidateTripleTargets() {
  state.tripleTargets = { count: 0, limit: 3, items: [] };
  state.tripleFilterKey = "";
  renderTripleParticipateBar(null);
}

export async function loadActivities() {
  window.clearTimeout(searchTimer ?? undefined);
  const seq = ++activitiesLoadSeq;
  const filterKey = getActiveFilterKey();
  const isCurrent = () => seq === activitiesLoadSeq && filterKey === getActiveFilterKey();
  const filters = buildActivityFilterQueryParams();
  const params = new URLSearchParams(filters);
  params.set("page", String(state.page));
  params.set("page_size", String(state.pageSize));
  invalidateTripleTargets();
  renderActivitiesLoading();
  try {
    const payload = await fetchJSON<ActivitiesPayload>(`/api/activities?${params}`);
    if (!isCurrent()) return;
    renderActivities(payload);
    const preview = resolveTripleTargets(payload) ?? await fetchJSON<TripleTargetsData>(
      filters.size ? `/api/activities/triple-targets?${filters}` : "/api/activities/triple-targets"
    );
    if (!isCurrent()) return;
    state.tripleTargets = preview;
    state.tripleFilterKey = filterKey;
    renderTripleParticipateBar(preview);
  } catch (error) {
    if (!isCurrent()) return;
    renderTripleParticipateBar(state.tripleTargets);
    renderActivitiesError(error instanceof Error ? error.message || error : error);
  }
}


function resetFilters(stat = "total") {
  const statuses: Record<string, string> = { pending: "未参加", joined: "已参加", ended: "已结束" };
  state.filters = { ...initialFilters };
  state.page = 1;
  (document.getElementById("filter-q") as HTMLInputElement).value = "";
  setStatusFilter(statuses[stat] || "", stat === "active" ? "active" : "");
  setDrawWindowFilter("");
  setFilterPillGroup("[data-filter-type]", document.querySelector('[data-filter-type=""]')!);
  setFilterPillGroup("[data-filter-sort]", document.querySelector('[data-filter-sort=""]')!);
  void loadActivities();
}

export function bindFilterPills() {
  statsGrid?.addEventListener("click", event => {
    const stat = (event.target as Element).closest<HTMLElement>("button[data-stat-key]")?.dataset.statKey;
    if (!stat) return;
    resetFilters(stat);
    switchSection("activities");
  });
  document.getElementById("reset-filters")?.addEventListener("click", () => resetFilters());
  document.querySelectorAll(".filter-pill").forEach(button => {
    button.setAttribute("aria-pressed", String(button.classList.contains("active")));
  });
  document.querySelectorAll("[data-filter-type]").forEach((button) => {
    button.addEventListener("click", () => {
      setFilterPillGroup("[data-filter-type]", button);
      state.filters.type = button.getAttribute("data-filter-type") || "";
      state.page = 1;
      loadActivities();
    });
  });
  document.querySelectorAll<HTMLElement>("[data-filter-status], [data-filter-draw]").forEach(button => {
    button.addEventListener("click", () => {
      setDrawWindowFilter("");
      setStatusFilter(button.dataset.filterStatus || "", button.dataset.filterDraw);
      flashFilterPill(button);
      state.page = 1;
      loadActivities();
    });
  });
  document.querySelectorAll("[data-filter-sort]").forEach((button) => {
    button.addEventListener("click", () => {
      setFilterPillGroup("[data-filter-sort]", button);
      state.filters.sort = button.getAttribute("data-filter-sort") || "";
      state.filters.order = button.getAttribute("data-filter-order") || "";
      state.page = 1;
      loadActivities();
    });
  });
  document.querySelectorAll("[data-filter-draw-window]").forEach((button) => {
    button.addEventListener("click", () => {
      const value = button.getAttribute("data-filter-draw-window") || "";
      const isActive = button.classList.contains("active");
      if (isActive) {
        setDrawWindowFilter("");
      } else {
        setStatusFilter("");
        setDrawWindowFilter(value);
        updateDrawWindowHint();
      }
      state.page = 1;
      loadActivities();
    });
  });
  const filterQ = document.getElementById("filter-q");
  if (!filterQ) return;
  filterQ.addEventListener("input", () => {
    window.clearTimeout(searchTimer ?? undefined);
    state.page = 1;
    state.filters.q = (filterQ as HTMLInputElement).value.trim();
    invalidateTripleTargets();
    searchTimer = window.setTimeout(() => {
      loadActivities();
    }, 320);
  });
}
