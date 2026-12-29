import { cleanupReceipt, renderCleanupReceipt } from "../jobs/cleanup";
import { startJob } from "../jobs/index";
import { closeAppConfirm, openAppConfirm } from "../shell/confirm";
import { showToast } from "../shell/toast";
import { state } from "../state";
import type { JobStatus } from "../types";
import { setMutationEnabled } from "../utils/motion";
import { sanitizeUserText } from "../utils/text";

type Report = NonNullable<ReturnType<typeof cleanupReceipt>>;

export function bindCleanup(tools: HTMLElement) {
  const partition = tools.querySelector<HTMLInputElement>("#cleanup-partition-name")!;
  const whitelist = tools.querySelector<HTMLInputElement>("#cleanup-whitelist")!;
  const posts = tools.querySelector<HTMLInputElement>("#cleanup-delete-dynamic")!;
  const follows = tools.querySelector<HTMLInputElement>("#cleanup-unfollow")!;
  const days = tools.querySelector<HTMLInputElement>("#cleanup-max-days")!;
  const scope = tools.querySelector<HTMLElement>("[data-cleanup-scope]")!;
  const fullScope = scope.textContent;
  const hint = tools.querySelector<HTMLElement>("[data-cleanup-hint]")!;
  const report = tools.querySelector<HTMLElement>(".cleanup-report")!;
  const title = report.querySelector<HTMLElement>("[data-cleanup-title]")!;
  const clock = report.querySelector<HTMLElement>("[data-cleanup-clock]")!;
  const message = report.querySelector<HTMLElement>("[data-cleanup-message]")!;
  const list = report.querySelector<HTMLElement>("[data-cleanup-list]")!;
  const approval = report.querySelector<HTMLElement>(".cleanup-approval")!;
  const preview = tools.querySelector<HTMLButtonElement>("[data-extra-tool='clear_dry']")!;
  const run = tools.querySelector<HTMLButtonElement>("[data-extra-tool='clear_run']")!;
  let name = "";
  let generation = 0;
  let account = "";
  let latestJob = 0;
  let confirming = false;
  let timer: number | undefined;
  let current: { ref: string; data: Report; params: ReturnType<typeof options> } | null = null;

  function lockOptions(applying: boolean) {
    posts.disabled = follows.disabled = whitelist.disabled = applying;
    days.disabled = applying || !posts.checked;
  }

  function canPreview() {
    return Boolean(name) && (posts.checked || follows.checked);
  }

  function options() {
    if (!canPreview()) throw new Error("请先核对分区并选择清理范围。");
    const max_days = posts.checked ? Number(days.value) : 30;
    if (!Number.isInteger(max_days) || max_days < 1 || max_days > 365) {
      throw new Error("清理天数必须是 1～365 的整数");
    }
    const uids = whitelist.value.trim().split(/[,，\s]+/).filter(Boolean);
    if (uids.some(uid => !/^\d{1,20}$/.test(uid) || /^0+$/.test(uid))) {
      throw new Error("白名单只能填写正整数 UID，并用逗号分隔");
    }
    return { max_days, delete_dynamic: posts.checked, unfollow: follows.checked, white_list: uids.join(","), expected_partition: name };
  }

  function invalidate(note: string, keepReport = false) {
    ++generation;
    if (current) current.data.ready = false;
    current = null;
    if (confirming) {
      confirming = false;
      closeAppConfirm();
      showToast("原清单已失效，未执行清理。请重新预演。", "warning");
    }
    lockOptions(false);
    tools.ariaBusy = "false";
    delete tools.dataset.cleanupJob;
    window.clearTimeout(timer);
    setMutationEnabled(run, false);
    approval.hidden = true;
    hint.textContent = note;
    clock.textContent = keepReport ? note : "";
    if (!keepReport) {
      list.replaceChildren();
      report.hidden = true;
    } else {
      list.querySelectorAll("[data-protect-uid]").forEach(button => button.remove());
    }
  }

  function expire() {
    if (current && current.data.expires <= Date.now()) {
      invalidate("清单已过期，请重新预演。", true);
    }
  }

  function show(job: JobStatus, params: ReturnType<typeof options>, ref: string | undefined) {
    const data = cleanupReceipt(job);
    const uid = String(state.account?.mid ?? "");
    if ((job.account_uid && job.account_uid !== uid) || (data && data.uid !== uid)) {
      invalidate("账号已切换，请重新预演。");
      return;
    }
    const dry = data?.preview;
    if (dry && Number(job.id) < latestJob) {
      invalidate("已有更新的清理任务，请重新预演。");
      return;
    }
    lockOptions(false);
    tools.ariaBusy = "false";
    tools.dataset.cleanupJob = String(job.id);
    const protectedUids = new Set(params.white_list.split(",").filter(Boolean).map(id => id.replace(/^0+/, "")));
    const eligible = data?.ready && data.uid === uid && job.account_uid === uid &&
      (!protectedUids.size || data.items.every(row =>
        row.status !== "planned" || (row.uid && !protectedUids.has(row.uid)))) &&
      data.partition === params.expected_partition && job.result?.delete_dynamic === params.delete_dynamic &&
      job.result.unfollow === params.unfollow && job.result.max_days === params.max_days && data.expires > Date.now() &&
      typeof ref === "string" && /^[0-9a-f]{32}$/.test(ref);
    hint.textContent = "";
    report.hidden = false;
    title.textContent = data?.blocked && !job.result?.deleted && !job.result?.unfollowed && !job.result?.failed
      ? "清单复核结果" : dry ? "预演清单" : "清理结果";
    message.textContent = sanitizeUserText(job.message) || "未取得完整结果，请核对最近任务。";
    const needsPreview = data?.ready && !eligible;
    if (data) {
      data.ready = Boolean(eligible);
      renderCleanupReceipt(list, data);
    }
    if (eligible) {
      current = { ref, data, params };
      const time = new Date(data.expires).toTimeString().slice(0, 8);
      clock.textContent = `有效至 ${time} · 仅可确认一次`;
      timer = window.setTimeout(expire, data.expires - Date.now() + 1);
      approval.hidden = false;
      setMutationEnabled(run, true);
    } else if (needsPreview) {
      hint.textContent = "无法核实这份清单或已过期，请重新预演。";
    }
    if (tools.getClientRects().length && (tools.contains(document.activeElement) || document.activeElement === document.body)) {
      title.focus({ preventScroll: true });
      report.scrollIntoView({ block: "start" });
    }
  }

  async function submit(params: ReturnType<typeof options>, ref?: string) {
    invalidate(ref ? "正在复核清单…" : "正在读取动态与关注…");
    tools.ariaBusy = "true";
    const request = generation;
    lockOptions(Boolean(ref));
    setMutationEnabled(preview, false);
    try {
      const started = await startJob("clear_follows", { ...params, dry_run: !ref, preview_id: ref }, (job, id) => {
        if (generation === request) show(job, params, ref ? undefined : id);
      });
      if (!started && generation === request) invalidate("任务未启动，请重新预演。");
    } catch (error) {
      if (generation === request) invalidate(ref ? "请核对最近任务，避免重复提交。" : "预演未完成，请重新预演。");
      showToast(error instanceof Error ? error.message : "任务启动失败", "error");
    } finally {
      setMutationEnabled(preview, canPreview());
    }
  }

  tools.addEventListener("binggo:cleanup-job", event => {
    const job = (event as CustomEvent<JobStatus>).detail;
    const id = Number(job?.id);
    if (!Number.isSafeInteger(id) || id <= 0 || id < latestJob) return;
    latestJob = id;
    if (current && latestJob > Number(tools.dataset.cleanupJob)) {
      invalidate("其他页面已启动新的清理任务，原清单已失效，请重新预演。", true);
    }
    if (tools.ariaBusy === "true" && job.state === "running" && job.progress_message) {
      hint.textContent = sanitizeUserText(job.progress_message);
    }
  });
  for (const input of [whitelist, days, posts, follows]) {
    input.addEventListener("input", () => {
      if (posts.checked && follows.checked) scope.textContent = fullScope;
      else if (posts.checked) scope.textContent = "只删除超期转发，不取关任何人。白名单内作者的转发会保留。";
      else if (follows.checked) scope.textContent = "只清理临时关注，不删除转发。白名单内的用户会保留。";
      else scope.textContent = "请至少选择一项清理操作。";
      invalidate(canPreview() ? "条件已修改，请重新预演。" : "");
      setMutationEnabled(preview, canPreview());
    });
  }
  list.addEventListener("click", event => {
    expire();
    const button = event.target instanceof Element ? event.target.closest<HTMLButtonElement>("[data-protect-uid]") : null;
    const uid = button?.dataset.protectUid;
    if (!current || !uid || !current.data.items.some(row => row.status === "planned" && row.uid === uid)) return;
    whitelist.value = [current.params.white_list, uid].filter(Boolean).join(",");
    invalidate(`已将 UID ${uid} 加入本次白名单，请重新预演。`);
    preview.focus();
  });
  preview.addEventListener("click", () => {
    try {
      void submit(options());
    } catch (error) {
      invalidate(error instanceof Error ? error.message : "请检查清理条件。");
      showToast(hint.textContent || "", "error");
    }
  });
  run.addEventListener("click", async () => {
    expire();
    if (!current) return;
    const request = current;
    const { data, params, ref } = request;
    confirming = true;
    const confirmed = await openAppConfirm({
      eyebrow: `清理 · UID ${data.uid} · 不可撤销`,
      title: "确认执行整份清单？",
      desc: `删除 ${data.deletes} 条转发，取关 ${data.unfollows} 人。查找和折叠不会缩小范围。`,
      bullets: [
        params.unfollow ? `分区「${data.partition}」。取关不限天数。` : "本次不取关任何人。",
        params.delete_dynamic ? `仅删除超过 ${params.max_days} 天的已核对转发。` : "本次不删除转发。",
        params.white_list ? `白名单 UID　${params.white_list}` : "本次未设置白名单。",
        "执行前重新核对。清单变化或读取不全时，不会删除或取关。",
      ],
      confirmLabel: `确认清理 ${data.deletes + data.unfollows} 项`,
      cancelLabel: "返回核对",
      danger: true,
    });
    confirming = false;
    if (!confirmed) return;
    expire();
    let matches = false;
    try {
      matches = JSON.stringify(options()) === JSON.stringify(params);
    } catch {
      matches = false;
    }
    if (current !== request || String(state.account?.mid) !== data.uid || !matches) {
      invalidate("清单已失效，请重新预演。");
      showToast("账号、清理条件已变化或清单已过期，未执行清理。", "warning");
      return;
    }
    await submit(params, ref);
  });
  document.addEventListener("visibilitychange", expire);

  return (partitionName: string) => {
    const next = String(state.account?.mid ?? "");
    const switched = account !== next;
    if (switched) {
      account = next;
      whitelist.value = "";
    }
    if (switched || partitionName !== name || !partitionName) {
      name = partitionName;
      partition.value = name || "请先读取参与增强配置";
      invalidate(name ? "先预演，核对清单后才能执行。" : "正在核对分区设置…");
    }
    setMutationEnabled(preview, canPreview());
  };
}
