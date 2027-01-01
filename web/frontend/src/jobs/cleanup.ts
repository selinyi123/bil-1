import { isRecord } from "../extra/config";
import type { JobStatus } from "../types";
import { formatUnixTimestamp } from "../utils/format";
import { escapeHtml } from "../utils/text";

const reasons: Record<string, string> = {
  exact_repost: "转发编号已核对", legacy_repost: "旧记录中同源转发唯一",
  owned_follow: "由 Binggo 新增并移入分区", whitelist: "在白名单内",
  unknown_author: "无法确认作者，按白名单保护", unowned: "无匹配的归属记录",
  ambiguous_source: "无法唯一核实转发来源", invalid_target: "转发编号不符合要求", not_expired: "未超过保留天数",
  unknown_time: "无法确认转发时间", rejected: "平台未确认成功",
  outcome_unknown: "回执不明，请到 B 站核实", cancelled: "已停止，未发出请求",
  in_flight: "正在处理", interrupted_write: "清理中断，请到 B 站核实这一项",
  checkpoint_failed: "本机未能保存处理进度，未发出请求",
};

function id(value: unknown) {
  return typeof value === "string" && /^[1-9]\d{0,19}$/.test(value) ? value : "";
}

function readRow(raw: unknown) {
  if (!isRecord(raw)) return null;
  const action = raw.action;
  const uid = id(raw.uid), dynamic = id(raw.dynamic_id), source = id(raw.source_dynamic_id);
  if (action !== "delete" && action !== "unfollow") return null;
  if (action === "delete" ? !dynamic : !uid || raw.dynamic_id !== undefined) return null;
  if (raw.uid !== undefined && !uid) return null;
  return {
    action, uid, dynamic, source, status: String(raw.status), reason: String(raw.reason),
    name: typeof raw.name === "string" ? raw.name.slice(0, 64) : "",
    date: typeof raw.published_at === "number" ? formatUnixTimestamp(raw.published_at).slice(0, 10) : "",
    relationTime: typeof raw.relation_mtime === "number" ? formatUnixTimestamp(raw.relation_mtime) : "",
    incomplete: raw.receipt_incomplete === true,
  };
}

type Row = NonNullable<ReturnType<typeof readRow>>;

function rows(value: unknown): Row[] {
  return Array.isArray(value) ? value.map(readRow).filter((row): row is Row => !!row) : [];
}

export function cleanupReceipt(job: JobStatus) {
  const r = job.result;
  if (job.action !== "clear_follows" || !r || !Array.isArray(r.items) || typeof r.dry_run !== "boolean") return null;
  const items = rows(r.items);
  const planned = items.filter(item => item.status === "planned");
  const deletes = planned.filter(item => item.action === "delete").length;
  const unfollows = planned.length - deletes;
  const tag = id(r.partition_tagid);
  const complete = items.length === r.items.length && !r._truncated && !r.receipt_incomplete &&
    (r.item_count === undefined || items.length === r.item_count);
  return {
    items, added: rows(r.added), removed: rows(r.removed), preview: r.dry_run, deletes, unfollows,
    scope: r.unfollow === false ? "仅删除转发" : r.delete_dynamic === false ? "仅取关" : "",
    partition: String(r.partition_name || ""), showPartition: r.unfollow !== false, tag, uid: id(r.account_uid),
    expires: typeof r.expires_at === "number" && Number.isSafeInteger(r.expires_at) ? r.expires_at * 1000 : 0,
    from: Number.isSafeInteger(r.preview_job_id) ? String(r.preview_job_id) : "",
    blocked: Boolean(r.blocked_reason), truncated: Boolean(r._truncated) || items.length !== r.items.length,
    count: typeof r.item_count === "number" ? r.item_count : r.items.length,
    ready: complete && job.state === "success" && r.dry_run && !job.attention && !r.partial && !r.cancelled &&
      !r.blocked_reason && !r.failed && planned.length > 0 && deletes === r.deleted && unfollows === r.unfollowed &&
      (!unfollows || !!tag) && !r.outcome_unknown &&
      [r.added, r.removed].every(list => list === undefined || (Array.isArray(list) && list.length === 0)) &&
      items.length === new Set(items.map(row => row.action + (row.dynamic || row.uid))).size &&
      planned.every(row => !row.incomplete && (row.dynamic
        ? r.delete_dynamic === true && row.source !== row.dynamic && ["exact_repost", "legacy_repost"].includes(row.reason)
        : r.unfollow === true && row.reason === "owned_follow")) &&
      items.every(item => ["planned", "skipped", "protected"].includes(item.status)),
  };
}

type Receipt = NonNullable<ReturnType<typeof cleanupReceipt>>;

function rowHtml(row: Row, canProtect: boolean) {
  const post = row.action === "delete";
  const href = post ? `https://www.bilibili.com/opus/${row.dynamic}` : `https://space.bilibili.com/${row.uid}`;
  const target = post ? `转发 ${row.dynamic}` : `${row.name || "UP 主"} · UID ${row.uid}`;
  const info = [
    post && row.uid ? `${row.name || "作者"} · UID ${row.uid}` : "",
    row.date, row.relationTime ? `关系更新时间 ${row.relationTime}` : "",
    row.source ? `${post ? "原动态" : "来源动态"} ${row.source}` : "",
  ].filter(Boolean).join(" · ");
  const reason = Object.prototype.hasOwnProperty.call(reasons, row.reason) ? reasons[row.reason] : "本批未执行";
  return `<li>
    <div class="cleanup-target">
      <a href="${href}" target="_blank" rel="noopener noreferrer">${escapeHtml(target)}</a>
      ${canProtect && row.uid && row.status === "planned"
        ? `<button type="button" data-protect-uid="${row.uid}" aria-label="将 UID ${row.uid} 加入本次白名单">加入白名单</button>` : ""}
    </div>
    ${info ? `<span>${escapeHtml(info)}</span>` : ""}
    <span>${reason}${row.incomplete ? " · 本机归属记录更新失败" : ""}</span>
  </li>`;
}

export function renderCleanupReceipt(host: HTMLElement, data: Receipt) {
  const meta = [
    `UID ${data.uid}`, data.scope,
    data.showPartition ? `${data.partition}${data.tag ? " · 分区 " + data.tag : ""}` : "",
    data.from && `来自预演 #${data.from}`,
  ];
  host.innerHTML = `<div class="cleanup-meta">${meta.filter(Boolean).map(text => `<span>${escapeHtml(text)}</span>`).join("")}</div>
    ${data.truncated ? `<p class="receipt-warning">显示 ${data.items.length} / ${data.count} 项明细，优先保留异常项。请以任务汇总为准，此记录不能用于执行清理。</p>` : ""}
    <div class="cleanup-groups"></div>`;
  const groups = host.querySelector<HTMLElement>(".cleanup-groups")!;
  const planned = data.preview ? "planned" : "confirmed";
  const sections: [string, Row[], string, boolean][] = [
    ["新增目标", data.added, "change", true],
    ["移出目标", data.removed, "change", true],
    ["待核实", data.items.filter(i => i.status === "unknown"), "risk", true],
    ["处理中", data.items.filter(i => i.status === "pending"), "change", true],
    ["执行失败", data.items.filter(i => i.status === "failed"), "risk", true],
    [data.preview ? "将删除的转发" : "已删除的转发", data.items.filter(i => i.status === planned && i.dynamic), "post", true],
    [data.preview ? "将取关的 UP 主" : "已取关的 UP 主", data.items.filter(i => i.status === planned && !i.dynamic), "follow", true],
    ["已保护", data.items.filter(i => i.status === "protected"), "keep", false],
    ["已跳过", data.items.filter(i => i.status === "skipped"), "skip", false],
    ["取消后未执行", data.items.filter(i => i.status === "cancelled"), "skip", false],
  ];
  function render(query: string) {
    groups.replaceChildren();
    for (const [title, all, style, open] of sections) {
      const matches = query ? all.filter(r => [r.dynamic, r.source, r.uid, r.name].some(s => s.includes(query))) : all;
      if (!matches.length) continue;
      const group = document.createElement("details");
      group.className = `cleanup-group cleanup-${style}`;
      group.open = open || Boolean(query);
      group.innerHTML = `<summary>${title} <b>${matches.length}${query ? " / " + all.length : ""}</b></summary>
        <ul tabindex="0" aria-label="${title}"></ul>`;
      const list = group.querySelector("ul")!;
      let offset = 0;
      const more = document.createElement("button");
      more.className = "btn btn-ghost btn-pill";
      more.type = "button";
      const append = () => {
        const chunk = matches.slice(offset, offset + 40);
        list.insertAdjacentHTML("beforeend", chunk.map(row => rowHtml(row, data.ready)).join(""));
        offset += chunk.length;
        more.textContent = `继续查看（还剩 ${matches.length - offset} 项）`;
        more.hidden = offset === matches.length;
      };
      more.addEventListener("click", () => {
        const height = list.scrollHeight;
        append();
        list.scrollTop = height;
        list.focus({ preventScroll: true });
      });
      append();
      group.append(more);
      groups.append(group);
    }
    if (!groups.childElementCount) groups.textContent = query ? "没有匹配的记录" : "没有相关记录";
  }
  if (data.items.length + data.added.length + data.removed.length > 12) {
    const label = document.createElement("label");
    label.className = "cleanup-search";
    label.textContent = "查找";
    const input = document.createElement("input");
    input.type = "search";
    input.placeholder = "昵称、动态 ID 或 UID";
    input.addEventListener("input", () => render(input.value.trim()));
    label.append(input);
    if (data.ready) label.append("查找只影响显示，确认时仍执行整份清单。");
    host.insertBefore(label, groups);
  }
  render("");
}
