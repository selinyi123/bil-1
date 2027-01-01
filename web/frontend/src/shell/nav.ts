/* eslint-disable */
/** Migrated from web/static/app.js — logic preserved. */

import { qrcodeModal } from "../dom";
import { setAutoDockOpen } from "../auto/index";
import { showLocalActivities } from "../activities/index";
import { hideQrcodeModal, setLogDockOpen } from "../jobs/index";
import { loadProxySettings } from "../settings/page";
import { loadDataSourceSettings } from "../sources/settings";
import { playActivitiesEnter, playOverviewEnter, playSourcesEnter, prefersReducedMotion } from "../utils/motion";
import { loadWatchUsers } from "../watch/index";

let sectionSwitchTimer: number | null = null;

function refreshSectionData(sectionId: string): void {
  if (sectionId === "activities") showLocalActivities();
  if (sectionId === "sources") {
    loadWatchUsers().catch(() => {});
    void loadDataSourceSettings();
  }
  if (sectionId === "settings") {
    void loadProxySettings();
  }
}

export function activateSection(sectionId: string) {
  const target = document.getElementById(`section-${sectionId}`);
  document.querySelectorAll<HTMLElement>(".nav-item").forEach((item) => {
    const active = item.dataset.section === sectionId;
    item.classList.toggle("active", active);
    if (active) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
    if (active && !prefersReducedMotion()) {
      item.classList.remove("is-nav-flash");
      void item.offsetWidth;
      item.classList.add("is-nav-flash");
      window.setTimeout(() => item.classList.remove("is-nav-flash"), 480);
    }
  });
  document.querySelectorAll<HTMLElement>(".view-section").forEach((section) => {
    const active = section === target;
    section.classList.remove("is-leaving");
    section.classList.toggle("active", active);
    if (active) {
      section.classList.remove("is-entering");
      void section.offsetWidth;
      if (!prefersReducedMotion()) {
        section.classList.add("is-entering");
      }
      document.getElementById("page-title")!.textContent = section.dataset.title || sectionId;
      document.getElementById("page-subtitle")!.textContent = section.dataset.subtitle || "";
      if (sectionId === "overview") playOverviewEnter();
      if (sectionId === "sources") playSourcesEnter();
      if (sectionId === "activities") playActivitiesEnter();
    }
  });
  window.scrollTo({ top: 0, behavior: "instant" });
  refreshSectionData(sectionId);
}

export function switchSection(sectionId: string) {
  const target = document.getElementById(`section-${sectionId}`);
  const current = document.querySelector(".view-section.active");
  if (!target) return;

  if (sectionSwitchTimer) {
    window.clearTimeout(sectionSwitchTimer);
    sectionSwitchTimer = null;
    current?.classList.remove("is-leaving");
  }
  if (current === target) return;

  if (!prefersReducedMotion() && current) {
    current.classList.add("is-leaving");
    current.classList.remove("is-entering");
    sectionSwitchTimer = window.setTimeout(() => {
      current.classList.remove("active", "is-leaving", "is-entering");
      activateSection(sectionId);
      sectionSwitchTimer = null;
    }, 220);
    return;
  }

  if (current) {
    current.classList.remove("active", "is-leaving", "is-entering");
  }
  activateSection(sectionId);
}

export function bindNavigation() {
  const sidebar = document.getElementById("sidebar")!;
  const menu = document.getElementById("sidebar-toggle")!;
  const narrow = window.matchMedia("(max-width: 720px)");
  function setMenu(open: boolean) {
    sidebar.classList.toggle("open", open);
    sidebar.inert = narrow.matches && !open;
    menu.setAttribute("aria-expanded", String(open));
    if (open) sidebar.querySelector<HTMLElement>(".nav-item.active")?.focus();
  }
  setMenu(false);
  narrow.addEventListener("change", () => setMenu(false));
  menu.addEventListener("click", () => setMenu(!sidebar.classList.contains("open")));
  sidebar.querySelector(".nav-item.active")?.setAttribute("aria-current", "page");
  document.querySelectorAll<HTMLElement>("[data-section]").forEach((button) => {
    button.addEventListener("click", () => {
      if (sidebar.classList.contains("open")) {
        setMenu(false);
        menu.focus();
      }
      switchSection(button.dataset.section!);
    });
  });
  document.querySelectorAll<HTMLElement>("[data-section-jump]").forEach((button) => {
    button.addEventListener("click", () => switchSection(button.dataset.sectionJump!));
  });
  const docks = [
    { id: "auto-dock", setOpen: setAutoDockOpen },
    { id: "log-dock", setOpen: setLogDockOpen },
  ];
  for (const { id, setOpen } of docks) {
    const toggle = document.getElementById(`${id}-toggle`)!;
    const collapse = document.getElementById(`${id}-collapse`)!;
    toggle.addEventListener("click", () => {
      const open = toggle.getAttribute("aria-expanded") !== "true";
      setOpen(open);
      if (open) collapse.focus({ preventScroll: true });
    });
    collapse.addEventListener("click", () => {
      setOpen(false);
      toggle.focus({ preventScroll: true });
    });
  }
  document.addEventListener("click", event => {
    const target = event.target as Element;
    if (target.closest("dialog")) return;
    if (!target.closest("#sidebar, #sidebar-toggle") && sidebar.classList.contains("open")) setMenu(false);
    for (const { id, setOpen } of docks) {
      if (!target.closest(`#${id}`) && document.getElementById(id)?.classList.contains("open")) setOpen(false);
    }
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.defaultPrevented || document.querySelector("dialog[open]")) return;
    if (sidebar.classList.contains("open")) {
      setMenu(false);
      menu.focus();
    }
    for (const { id } of docks) {
      if (document.getElementById(id)?.classList.contains("open")) document.getElementById(`${id}-collapse`)?.click();
    }
  });
  document.getElementById("qrcode-close")?.addEventListener("click", () => hideQrcodeModal(true));
  // 点 ::backdrop 时事件目标是 dialog 本身（面板在内层 div 上）
  qrcodeModal?.addEventListener("click", (event) => {
    if (event.target === qrcodeModal) hideQrcodeModal(true);
  });
  // Esc 由 <dialog> 原生处理，这里只补上「手动关闭」的取消登录任务语义
  qrcodeModal?.addEventListener("cancel", () => hideQrcodeModal(true));
}
