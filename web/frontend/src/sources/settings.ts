import { fetchJSON } from "../api/client";
import { sourceGrid } from "../dom";
import { setMutationEnabled } from "../utils/motion";
import { openAppConfirm } from "../shell/confirm";
import { showToast } from "../shell/toast";
import { escapeHtml } from "../utils/text";

interface SourceSettingsPayload {
  ok?: boolean;
  ds8?: { dynamic_ids?: string[]; count?: number };
  ds9?: { tags?: string[]; count?: number };
  ds10?: {
    entries?: Array<{ id: string; kind: string; display: string }>;
    count?: number;
    file_scope?: string;
  };
}

let sourceSettingsLoadSeq = 0;
let ready = false;
let writing = false;

function panel(): HTMLElement | null {
  return document.getElementById("managed-source-settings");
}

function buildPanel(): HTMLElement {
  const wrap = document.createElement("article");
  wrap.className = "panel managed-source-settings";
  wrap.id = "managed-source-settings";
  wrap.innerHTML = `
    <div class="settings-panel-head">
      <div class="settings-panel-intro">
        <p class="eyebrow">Managed Sources</p>
        <h2 class="section-title">可管理数据源</h2>
        <p class="section-desc">保存后再更新对应数据源。未保存的改动仅保留在当前页面，刷新页面会丢失。</p>
      </div>
    </div>
    <p class="inline-feedback" role="status" data-source-settings-feedback hidden></p>
    <button type="button" class="btn btn-secondary btn-pill" data-reload-sources hidden>重新读取配置</button>
    <div class="managed-source-grid">
      <section class="managed-source-card" data-managed-source="DS-8">
        <div class="managed-source-head">
          <div><span class="source-kicker">DS-8</span><h3>手动动态清单</h3></div>
          <span class="source-count" data-ds8-count>—</span>
        </div>
        <p class="caption">每行一个 18–19 位动态 ID 或 B 站动态链接；保存时自动规范化和去重。</p>
        <textarea class="textarea managed-source-textarea" rows="7" aria-label="手动动态清单" data-ds8-input spellcheck="false" placeholder="https://www.bilibili.com/opus/123456789012345678"></textarea>
        <div class="settings-action-row">
          <button type="button" class="btn btn-primary btn-pill" data-source-setting-action="save-ds8">保存 DS-8</button>
          <button type="button" class="btn btn-secondary btn-pill" data-action="refresh_source" data-source-id="DS-8">更新 DS-8</button>
        </div>
      </section>

      <section class="managed-source-card" data-managed-source="DS-9">
        <div class="managed-source-head">
          <div><span class="source-kicker">DS-9</span><h3>话题源</h3></div>
          <span class="source-count" data-ds9-count>—</span>
        </div>
        <p class="caption">每行一个话题；首尾 # 会在保存时规范化。内容变化后下一次刷新会触发增量扫描。</p>
        <textarea class="textarea managed-source-textarea" rows="7" aria-label="话题源" data-ds9-input spellcheck="false" placeholder="抽奖\n福利"></textarea>
        <div class="settings-action-row">
          <button type="button" class="btn btn-primary btn-pill" data-source-setting-action="save-ds9">保存 DS-9</button>
          <button type="button" class="btn btn-secondary btn-pill" data-action="refresh_source" data-source-id="DS-9">更新 DS-9</button>
        </div>
      </section>

      <section class="managed-source-card managed-source-card-wide" data-managed-source="DS-10">
        <div class="managed-source-head">
          <div><span class="source-kicker">DS-10</span><h3>外部 API / JSON 源</h3></div>
          <span class="source-count" data-ds10-count>—</span>
        </div>
        <p class="caption">HTTP(S) 地址及其跳转目标必须在公网。通过此页面添加的 file:// 文件须位于 BINGGO_HOME 内。</p>
        <div class="managed-source-entry-list" data-ds10-list></div>
        <div class="managed-source-add-row">
          <input class="input" type="password" autocomplete="new-password" aria-label="外部源地址" data-ds10-input placeholder="https://example.com/lottery.json?token=...">
          <button type="button" class="btn btn-primary btn-pill" data-source-setting-action="add-ds10">添加外部源</button>
        </div>
        <p class="caption" data-ds10-scope></p>
        <div class="settings-action-row">
          <button type="button" class="btn btn-secondary btn-pill" data-action="refresh_source" data-source-id="DS-10">更新 DS-10</button>
        </div>
      </section>
    </div>`;
  return wrap;
}

function setFeedback(text: string, tone = "info"): void {
  const el = panel()?.querySelector<HTMLElement>("[data-source-settings-feedback]");
  if (!el) return;
  el.hidden = !text;
  el.textContent = text;
  el.dataset.tone = tone;
}

function lineValues(value: string): string[] {
  return value
    .split(/\r?\n/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export function syncSourceControls(): void {
  const wrap = panel();
  if (!wrap) return;
  const enabled = ready && !writing;
  for (const key of ["ds8", "ds9", "ds10"]) {
    const input = wrap.querySelector<HTMLInputElement | HTMLTextAreaElement>(`[data-${key}-input]`)!;
    const dirty = input.value !== input.defaultValue;
    const sourceId = "DS-" + key.slice(2);
    document.querySelectorAll<HTMLButtonElement>(`[data-action="refresh_source"][data-source-id="${sourceId}"]`).forEach(button => {
      setMutationEnabled(button, enabled && !dirty && !button.classList.contains("is-loading"));
    });
    if (key === "ds10") {
      wrap.querySelectorAll<HTMLButtonElement>('[data-source-setting-action$="ds10"]').forEach(button => {
        setMutationEnabled(button, enabled);
      });
      continue;
    }
    const count = wrap.querySelector<HTMLElement>(`[data-${key}-count]`)!;
    count.classList.toggle("is-dirty", dirty);
    count.textContent = dirty ? "未保存" : count.dataset.savedCount || "—";
    setMutationEnabled(wrap.querySelector(`[data-source-setting-action="save-${key}"]`)!, enabled && dirty);
  }
}

function renderList(key: "ds8" | "ds9", items: string[] | undefined, submitted?: string) {
  if (!Array.isArray(items) || !items.every(item => typeof item === "string")) throw new Error("清单数据不完整");
  const wrap = panel()!;
  const input = wrap.querySelector<HTMLTextAreaElement>(`[data-${key}-input]`)!;
  const unchanged = input.value === (submitted ?? input.defaultValue);
  input.defaultValue = items.join("\n");
  if (unchanged) input.value = input.defaultValue;
  wrap.querySelector<HTMLElement>(`[data-${key}-count]`)!.dataset.savedCount =
    items.length + (key === "ds8" ? " 条" : " 个话题");
}
function renderDs10(data: NonNullable<SourceSettingsPayload["ds10"]>): void {
  const wrap = panel();
  if (!wrap) return;
  const entries = data.entries || [];
  const list = wrap.querySelector<HTMLElement>("[data-ds10-list]");
  const count = wrap.querySelector<HTMLElement>("[data-ds10-count]");
  const scope = wrap.querySelector<HTMLElement>("[data-ds10-scope]");
  if (count) count.textContent = `${Number(data.count ?? entries.length)} 个来源`;
  if (scope) scope.textContent = data.file_scope ? `Web file:// 安全范围：${data.file_scope}` : "";
  if (!list) return;
  if (!entries.length) {
    list.innerHTML = '<p class="caption">尚未配置外部源。</p>';
    return;
  }
  list.innerHTML = entries
    .map(
      (entry) => `
        <div class="managed-source-entry" data-source-entry-id="${escapeHtml(entry.id)}">
          <span class="source-kind">${escapeHtml(entry.kind.toUpperCase())} · <code>${escapeHtml(entry.id.slice(0, 12))}</code></span>
          <code title="${escapeHtml(entry.display)}">${escapeHtml(entry.display)}</code>
          <button type="button" class="btn btn-ghost btn-compact btn-pill" data-source-setting-action="remove-ds10" data-source-entry-id="${escapeHtml(entry.id)}">删除</button>
        </div>`,
    )
    .join("");
}

export async function loadDataSourceSettings(): Promise<void> {
  const wrap = panel();
  if (!wrap || writing) return;
  const seq = ++sourceSettingsLoadSeq;
  const retry = wrap.querySelector<HTMLButtonElement>("[data-reload-sources]")!;
  retry.hidden = true;
  ready = false;
  syncSourceControls();
  try {
    const data = await fetchJSON<SourceSettingsPayload>("/api/source-settings");
    if (seq !== sourceSettingsLoadSeq) return;
    if (!Array.isArray(data?.ds10?.entries)) throw new Error("数据源配置不完整");
    renderList("ds8", data.ds8?.dynamic_ids);
    renderList("ds9", data.ds9?.tags);
    renderDs10(data.ds10);
    ready = true;
    setFeedback("");
  } catch (error) {
    if (seq !== sourceSettingsLoadSeq) return;
    retry.hidden = false;
    setFeedback(`数据源配置加载失败，保存已禁用：${error instanceof Error ? error.message : String(error)}`, "error");
  }
  syncSourceControls();
}

async function changeSource(button: HTMLButtonElement): Promise<void> {
  const wrap = panel()!;
  const action = button.dataset.sourceSettingAction!;
  const key = action.split("-")[1];
  const input = wrap.querySelector<HTMLInputElement | HTMLTextAreaElement>(`[data-${key}-input]`)!;
  const submitted = input.value;
  let url = `/api/source-settings/${key}`;
  let method = "PUT";
  let body: string | undefined;
  if (action === "remove-ds10") {
    const sourceId = button.dataset.sourceEntryId;
    if (!sourceId || !await openAppConfirm({
      eyebrow: "DS-10", title: "删除这个外部源？",
      desc: button.closest(".managed-source-entry")?.querySelector("code[title]")?.textContent || "该外部源",
      confirmLabel: "删除外部源", danger: true,
    })) return;
    if (!button.isConnected || button.disabled) return;
    method = "DELETE";
    url += "/" + encodeURIComponent(sourceId);
  } else if (action === "add-ds10") {
    if (!submitted.trim()) {
      setFeedback("请输入 DS-10 外部源 URL。", "error");
      input.focus();
      return;
    }
    method = "POST";
    body = JSON.stringify({ source: submitted.trim() });
  } else {
    body = JSON.stringify({ [key === "ds8" ? "dynamic_ids" : "tags"]: lineValues(submitted) });
  }
  writing = true;
  syncSourceControls();
  try {
    const data = await fetchJSON<SourceSettingsPayload>(url, {
      method, headers: { "Content-Type": "application/json" }, body,
    });
    if (key === "ds8" || key === "ds9") {
      renderList(key, key === "ds8" ? data.ds8?.dynamic_ids : data.ds9?.tags, submitted);
      showToast(`DS-${key.slice(2)} 已保存${input.value === input.defaultValue ? "" : "，新编辑尚未保存"}`, "success");
    } else {
      if (!Array.isArray(data?.ds10?.entries)) throw new Error("未能确认外部源配置，请重新读取");
      renderDs10(data.ds10);
      if (method === "POST" && input.value === submitted) input.value = "";
      showToast(method === "POST" ? "DS-10 外部源已添加" : "DS-10 外部源已删除", "success");
    }
    setFeedback("");
  } catch (error) {
    showToast(error instanceof Error ? error.message : "保存失败，请检查配置", "error");
  } finally {
    writing = false;
    syncSourceControls();
  }
}
export function mountDataSourceSettings(): void {
  if (!sourceGrid || panel()) return;
  const wrap = buildPanel();
  sourceGrid.after(wrap);
  wrap.addEventListener("input", syncSourceControls);
  wrap.querySelector("[data-reload-sources]")!.addEventListener("click", loadDataSourceSettings);
  wrap.addEventListener("click", (event) => {
    const button = (event.target as Element).closest<HTMLButtonElement>("[data-source-setting-action]");
    if (!button || button.disabled || document.body.classList.contains("job-running")) return;
    void changeSource(button);
  });
  void loadDataSourceSettings();
}
