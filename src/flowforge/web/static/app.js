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
  }

  ctx.openRunInMonitor = async (runId) => {
    switchView("monitor");
    await monitor.openRun(runId);
  };

  ctx.openPlansMdInStudio = (plansMdPath) => {
    switchView("studio");
    studio.openImportMd(plansMdPath);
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
    studio.refresh().catch(() => {});
  };
  document.getElementById("tab-monitor").onclick = () => {
    switchView("monitor");
    monitor.init().catch(() => {});
  };

  await Promise.all([chat.init(), studio.init(), monitor.init()]);
}

bootstrap().catch((err) => toast(err.message, "err"));
