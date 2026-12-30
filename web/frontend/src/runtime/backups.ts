import { fetchJSON } from "../api/client";
import { isRecord } from "../extra/config";
import { setButtonLoading, setMutationEnabled } from "../utils/motion";
import { sanitizeUserText } from "../utils/text";
import "./backups.css";

interface Snapshot {
  id: string;
  kind: "manual" | "upgrade";
  created_at: number;
  size_bytes: number;
  schema_version: number;
}

const fields = ["participations", "receipts", "reposts", "legacy_reposts", "follows"] as const;

type Account = { uid: string } & Record<typeof fields[number], number>;

interface Report {
  backup: Snapshot;
  schema_version: number;
  activities: number;
  jobs: number;
  last_job_id: number;
  accounts: Account[];
}

function count(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function snapshot(value: unknown): value is Snapshot {
  return isRecord(value) && typeof value.id === "string" && /^[a-z0-9_-]{1,140}$/.test(value.id)
    && (value.kind === "manual" || value.kind === "upgrade")
    && count(value.created_at) && value.created_at <= 9999999999
    && count(value.size_bytes) && value.size_bytes > 0 && count(value.schema_version) && value.schema_version > 0;
}

function reportFor(value: unknown, selected: string): value is Report {
  return isRecord(value) && snapshot(value.backup) && value.backup.id === selected
    && count(value.schema_version) && value.schema_version >= value.backup.schema_version
    && count(value.activities) && count(value.jobs) && count(value.last_job_id)
    && Array.isArray(value.accounts) && value.accounts.every(row =>
      isRecord(row) && typeof row.uid === "string" && /^(?:[0-9]{1,20}|__legacy__)$/.test(row.uid)
      && fields.every(key => count(row[key])));
}

function size(bytes: number) {
  if (bytes < 1024 ** 2) return Math.ceil(bytes / 1024) + " KB";
  return bytes < 1024 ** 3 ? (bytes / 1024 ** 2).toFixed(1) + " MB" : (bytes / 1024 ** 3).toFixed(2) + " GB";
}

function optionDetails(item: Snapshot) {
  return ["v" + item.schema_version, size(item.size_bytes), "#" + item.id.slice(-6)].join(" · ");
}

function showReport(report: Report) {
  const panel = document.getElementById("backup-report")!;
  const table = panel.querySelector("table")!;
  const columns = [...table.querySelectorAll("thead th")];
  const body = table.tBodies[0];
  body.replaceChildren();
  for (const account of report.accounts) {
    const row = body.insertRow();
    const title = document.createElement("th");
    title.scope = "row";
    if (account.uid !== "__legacy__") title.className = "backup-uid";
    title.textContent = account.uid === "__legacy__" ? "旧版未归属" : account.uid;
    row.append(title);
    fields.forEach((key, index) => {
      const cell = row.insertCell();
      cell.dataset.label = columns[index + 1].textContent ?? "";
      cell.textContent = account[key].toLocaleString("zh-CN");
    });
  }
  table.hidden = !report.accounts.length;
  const version = report.backup.schema_version === report.schema_version
    ? "库版本 v" + report.schema_version : `副本已从 v${report.backup.schema_version} 升级到 v${report.schema_version}`;
  const totals = document.getElementById("backup-totals")!;
  totals.replaceChildren();
  for (const value of [version, `${report.activities} 条活动`, `${report.jobs} 条任务`,
    report.last_job_id ? `已分配至任务 #${report.last_job_id}` : "尚未分配任务编号"]) {
    const item = document.createElement("span");
    item.textContent = value;
    totals.append(item);
  }
  document.getElementById("backup-description")!.textContent = report.accounts.length
    ? "转发和关注只统计快照中的归属记录。如需清理，请先预演并核对目标。"
    : "这份快照中没有参与、动作回执或清理归属记录。";
  panel.hidden = false;
}

export function bindBackups() {
  const select = document.querySelector<HTMLSelectElement>("#backup-select")!;
  const usage = document.getElementById("backup-usage")!;
  const details = document.getElementById("backup-details")!;
  const status = document.getElementById("backup-status")!;
  const panel = document.getElementById("backup-report")!;
  const buttons = {
    list: document.querySelector<HTMLButtonElement>("#backup-refresh")!,
    create: document.querySelector<HTMLButtonElement>("#backup-create")!,
    rehearse: document.querySelector<HTMLButtonElement>("#backup-rehearse")!,
  };
  const pending = { list: "读取中…", create: "保存中…", rehearse: "演练中…" };
  let items: Snapshot[] = [];
  let busy = false;
  let ready = false;

  function message(text: string, tone = "") {
    status.dataset.tone = tone;
    status.textContent = text;
  }

  function syncButtons() {
    buttons.list.disabled = busy;
    select.disabled = busy || !items.length;
    setMutationEnabled(buttons.create, !busy && ready);
    setMutationEnabled(buttons.rehearse, !busy && ready && !!select.value);
  }

  function selectionDetails() {
    const item = items[select.selectedIndex];
    details.hidden = !item;
    details.textContent = item ? optionDetails(item) : "";
  }

  function renderList(next: Snapshot[], selected: string) {
    items = next;
    const options = items.map((item, index) => {
      const date = new Date(item.created_at * 1000).toLocaleString("zh-CN", { hour12: false });
      const kind = item.kind === "upgrade" ? "升级前" : "手动";
      const sameSecond = [items[index - 1], items[index + 1]].some(other => other?.created_at === item.created_at);
      const suffix = sameSecond ? " · #" + item.id.slice(-6) : "";
      return new Option(date + " · " + kind + suffix, item.id);
    });
    select.replaceChildren(...(options.length ? options : [new Option("尚无快照", "")]));
    if (items.some(item => item.id === selected)) select.value = selected;
    const total = size(items.reduce((sum, item) => sum + item.size_bytes, 0));
    usage.textContent = items.length ? `${items.length} 份 · ${total}` : "";
    selectionDetails();
    ready = true;
  }

  function describeSelection() {
    panel.hidden = true;
    message(items.length ? "选择快照后，可演练恢复并按账号核对记录。" : "点击「创建快照」保存当前数据库。");
  }

  async function run(action: keyof typeof buttons) {
    if (busy || (action !== "list" && buttons[action].disabled)) return;
    const selected = select.value;
    busy = true;
    panel.hidden = true;
    syncButtons();
    setButtonLoading(buttons[action], true, { label: pending[action] });
    message(action === "list" ? "正在读取本机快照…" : action === "create" ? "正在保存并校验快照…" : "正在副本中检查完整性、版本和历史记录…");
    try {
      if (action === "list") {
        const data = await fetchJSON("/api/backups");
        if (!Array.isArray(data) || !data.every(snapshot)) throw new Error("快照列表不完整，请刷新列表。");
        renderList(data, selected);
        describeSelection();
      } else if (action === "create") {
        const data = await fetchJSON("/api/backups", { method: "POST", timeoutMs: 120000 });
        if (!snapshot(data) || data.kind !== "manual") throw new Error("未收到完整的快照信息。");
        renderList([data, ...items.filter(item => item.id !== data.id)], data.id);
        message("快照已保存并选中。可点击「恢复演练」核对记录。", "success");
      } else {
        const data = await fetchJSON("/api/backups/rehearse", {
          method: "POST", timeoutMs: 120000, headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ backup_id: selected }),
        });
        if (selected !== select.value || !reportFor(data, selected)) throw new Error("演练结果与所选快照不符或数据不完整。");
        showReport(data);
        message("恢复演练通过，工作库未改动。", "success");
      }
    } catch (error) {
      const detail = sanitizeUserText(error instanceof Error ? error.message : "") || "操作未完成。";
      if (action === "list") {
        ready = false;
        items = [];
        usage.textContent = "";
        details.hidden = true;
        select.replaceChildren(new Option("读取失败，请刷新列表", ""));
      }
      if (action === "create" && !(error instanceof Error && "httpStatus" in error)) {
        ready = false;
        message("保存结果未确认，请先刷新列表核对，避免重复创建。", "error");
      } else {
        message((action === "rehearse" ? "演练未通过。" : "") + detail, "error");
      }
    } finally {
      busy = false;
      setButtonLoading(buttons[action], false);
      syncButtons();
    }
  }

  select.addEventListener("change", () => {
    selectionDetails();
    describeSelection();
  });
  buttons.create.addEventListener("click", () => void run("create"));
  buttons.rehearse.addEventListener("click", () => void run("rehearse"));
  buttons.list.addEventListener("click", () => void run("list"));
  void run("list");
}
