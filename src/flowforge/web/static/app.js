import { apiFetch } from "./api.js";
import { createChatWorkbench } from "./chat_workbench.js";
import { createPlanStudio } from "./plan_studio.js";
import { createRunMonitor } from "./run_monitor.js";

function toast(message, kind = "ok") {
  const box = document.getElementById("toast-container");
  const item = document.createElement("div");
  item.className = `toast ${kind}`;
  item.textContent = message;
  box.appendChild(item);
  setTimeout(() => item.remove(), 4200);
}

function openModal(title, html) {
  document.getElementById("modal-title").textContent = title;
  document.getElementById("modal-body").innerHTML = html;
  document.getElementById("modal-backdrop").classList.remove("hidden");
}

function closeModal() {
  document.getElementById("modal-backdrop").classList.add("hidden");
  document.getElementById("modal-body").innerHTML = "";
}

async function bootstrap() {
  document.getElementById("modal-close").onclick = closeModal;
  document.getElementById("modal-backdrop").onclick = (e) => {
    if (e.target.id === "modal-backdrop") closeModal();
  };

  let meta = null;
  try {
    meta = await apiFetch("/api/meta");
    const threadsNote = meta.threads_file ? ` · 线程表: ${meta.threads_file}` : "";
    document.getElementById("meta-summary").textContent =
      `计划目录: ${meta.plans_dir} · Runs: ${meta.runs_dir} · agy: ${meta.agy.executable}${threadsNote}`;
  } catch (err) {
    document.getElementById("meta-summary").textContent = `元信息加载失败: ${err.message}`;
  }

  const ctx = {
    meta,
    toast,
    openModal,
    closeModal,
    openRunInMonitor: null,
    openPlansMdInStudio: null,
    openConversationInChat: null,
  };

  const chatEl = document.getElementById("view-chat");
  const studioEl = document.getElementById("view-studio");
  const monitorEl = document.getElementById("view-monitor");

  const chat = createChatWorkbench(chatEl, ctx);
  const studio = createPlanStudio(studioEl, ctx);
  const monitor = createRunMonitor(monitorEl, ctx);

  function switchView(name) {
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === name);
    });
    chatEl.classList.toggle("active", name === "chat");
    studioEl.classList.toggle("active", name === "studio");
    monitorEl.classList.toggle("active", name === "monitor");
    if (name === "chat") {
      chat.onActivate();
    } else {
      chat.onDeactivate();
    }
    if (name === "studio") {
      studio.onActivate();
    } else {
      studio.onDeactivate();
    }
  }

  ctx.openRunInMonitor = async (runId) => {
    switchView("monitor");
    await monitor.openRun(runId);
  };

  ctx.openPlansMdInStudio = async (plansMdPath) => {
    switchView("studio");
    await studio.openProjectPlan(plansMdPath);
  };

  ctx.openConversationInChat = async (convId) => {
    switchView("chat");
    await chat.selectConversation(convId);
  };

  document.getElementById("tab-chat").onclick = () => {
    switchView("chat");
  };
  document.getElementById("tab-studio").onclick = () => {
    switchView("studio");
  };
  document.getElementById("tab-monitor").onclick = () => {
    switchView("monitor");
    monitor.init().catch(() => {});
  };

  await Promise.all([chat.init(), studio.init(), monitor.init()]);

  let currentBootId = meta?.runtime?.boot_id || null;
  let currentStaticVersion = meta?.runtime?.static_version || null;
  const reloadBtn = document.getElementById("btn-ui-reload");
  if (reloadBtn) {
    reloadBtn.onclick = () => window.location.reload();
  }

  setInterval(async () => {
    if (document.visibilityState !== "visible") return;
    const latest = await apiFetch("/api/meta").catch(() => null);
    if (!latest) return;
    ctx.meta = latest;
    const rt = latest.runtime || {};
    if (rt.boot_id && currentBootId && rt.boot_id !== currentBootId) {
      currentBootId = rt.boot_id;
      toast("检测到后端服务已热重启，数据已同步", "ok");
      chat.onActivate();
      studio.refresh().catch(() => {});
    } else if (rt.boot_id && !currentBootId) {
      currentBootId = rt.boot_id;
    }
    if (rt.static_version && currentStaticVersion && rt.static_version !== currentStaticVersion) {
      if (reloadBtn) reloadBtn.classList.remove("hidden");
    } else if (rt.static_version && !currentStaticVersion) {
      currentStaticVersion = rt.static_version;
    }
  }, 5000);
}

bootstrap().catch((err) => toast(err.message, "err"));
