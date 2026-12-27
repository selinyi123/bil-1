/* eslint-disable */

import { fetchJSON } from "../api/client";
import { showToast } from "../shell/toast";
import { setButtonLoading } from "../utils/motion";
import { safeUrl, sanitizeUserText } from "../utils/text";

const RELEASES_URL = document.querySelector<HTMLAnchorElement>("#open-releases")?.href || "";

const severity = {
  error: { label: "异常", order: 0 },
  warning: { label: "注意", order: 1 },
  info: { label: "提示", order: 2 },
};

interface RuntimeInfo {
  ok: boolean;
  version: string;
  runtime: string;
  user_home: string;
  data_dir: string;
  findings: { severity: keyof typeof severity; message: string }[];
}

export function bindRuntime() {
  const version = document.getElementById("runtime-version")!;
  const runtime = document.getElementById("runtime-label")!;
  const dir = document.getElementById("runtime-data-dir")!;
  const home = document.querySelector<HTMLInputElement>("#runtime-home")!;
  const hint = document.getElementById("runtime-health-hint")!;
  const list = document.getElementById("runtime-findings")!;
  const alert = document.getElementById("runtime-alert")!;
  const copy = document.querySelector<HTMLButtonElement>("#copy-user-dir")!;
  const refresh = document.querySelector<HTMLButtonElement>("#refresh-runtime")!;

  async function check() {
    setButtonLoading(refresh, true, { label: "检查中…" });
    copy.disabled = home.hidden = true;
    try {
      const data = await fetchJSON<RuntimeInfo>("/api/runtime", { timeoutMs: 8000 });
      if (!data?.ok || ![data.version, data.runtime, data.user_home, data.data_dir].every(v => typeof v === "string" && v.trim()) ||
          !Array.isArray(data.findings) || !data.findings.every(f => f && Object.hasOwnProperty.call(severity, f.severity) &&
            typeof f.message === "string" && f.message.trim())) {
        throw new Error("自检结果不完整");
      }
      version.textContent = data.version;
      const modes: Record<string, string> = { dev: "开发版", portable: "便携版", installed: "安装版" };
      runtime.textContent = modes[data.runtime] || data.runtime;
      dir.textContent = data.data_dir;
      home.value = copy.title = data.user_home;
      copy.disabled = false;
      const findings = data.findings.sort((a, b) => severity[a.severity].order - severity[b.severity].order);
      list.replaceChildren(...findings.map(f => {
        const row = document.createElement("li");
        const tag = document.createElement("strong");
        tag.textContent = severity[f.severity].label;
        row.dataset.level = f.severity;
        row.append(tag, sanitizeUserText(f.message) || "请检查本机配置");
        return row;
      }));
      const count = findings.filter(f => f.severity !== "info").length;
      const status = count ? `${count} 项需留意` : "未发现异常";
      hint.textContent = `${status} · ${new Date().toLocaleTimeString("zh-CN")} 检查`;
      hint.dataset.level = findings[0]?.severity || "ok";
      alert.hidden = count === 0;
      alert.textContent = `本机自检有 ${status}　查看详情 ↓`;
    } catch {
      version.textContent = runtime.textContent = dir.textContent = "—";
      home.value = copy.title = "";
      list.replaceChildren();
      hint.textContent = "自检未完成，请确认本机服务可用后重试。";
      hint.dataset.level = "warning";
      alert.hidden = false;
      alert.textContent = "本机自检未完成　查看详情 ↓";
    } finally {
      setButtonLoading(refresh, false);
    }
  }

  alert.addEventListener("click", () => {
    const title = document.getElementById("runtime-title")!;
    title.focus({ preventScroll: true });
    title.scrollIntoView({ block: "center" });
  });
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(home.value);
      showToast("已复制用户目录路径", "success");
    } catch {
      home.hidden = false;
      home.focus();
      home.select();
      showToast("已选中路径，请手动复制", "info");
    }
  });
  refresh.addEventListener("click", check);
  void check();
}

export function bindCheckUpdates() {
  const button = document.getElementById("check-updates") as HTMLButtonElement | null;
  if (!button || button.dataset.bound === "1") {
    return;
  }
  button.dataset.bound = "1";
  button.addEventListener("click", () => {
    checkForUpdates(button).catch(() => {});
  });
}

function openUpdateUrl(data: Record<string, any>) {
  if (!RELEASES_URL) return;
  const target = [safeUrl(data?.download_url), safeUrl(data?.release_url)]
    .find((url) => url.startsWith(RELEASES_URL + "/download/") || url.startsWith(RELEASES_URL + "/tag/"));
  window.open(target || RELEASES_URL, "_blank", "noopener");
}

async function checkForUpdates(button: HTMLButtonElement) {
  setButtonLoading(button, true, { label: "检查中…" });
  try {
    const data = await fetchJSON<Record<string, any>>("/api/updates/check", {
      method: "POST",
      timeoutMs: 12000,
    });
    const message = sanitizeUserText(data?.message) || "检查完成";
    const hint = sanitizeUserText(data?.hint) || "";

    if (!data?.ok) {
      showToast(message, "error", hint, [
        {
          label: "打开 Releases",
          onClick: () => {
            if (RELEASES_URL) window.open(RELEASES_URL, "_blank", "noopener");
          },
        },
      ]);
      return;
    }

    if (data.update_available) {
      showToast(message, "info", hint || "可前往 Releases 下载对应平台安装包", [
        {
          label: "前往下载",
          onClick: () => openUpdateUrl(data),
        },
      ]);
      return;
    }

    showToast(message, "success", hint);
  } catch (error: any) {
    showToast(sanitizeUserText(error?.message || error) || "检查更新失败", "error");
  } finally {
    setButtonLoading(button, false);
  }
}
