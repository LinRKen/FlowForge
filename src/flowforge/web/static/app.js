import { apiFetch, esc } from "./api.js";
import { createChatWorkbench } from "./chat_workbench.js";
import { createPlanStudio } from "./plan_studio.js";
import { createRunMonitor } from "./run_monitor.js";

const THEME_KEY = "ffa.theme";
const ACTIVE_VIEW_KEY = "ffa.active_view_v1";
const VALID_VIEWS = new Set(["chat", "studio", "monitor"]);

const SUN_SVG = `
  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
    <circle cx="12" cy="12" r="4"/>
    <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>
  </svg>
`;

const MOON_SVG = `
  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
    <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>
  </svg>
`;

function currentTheme() {
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

function applyTheme(theme) {
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem(THEME_KEY, next);
  } catch {
    // ignore storage errors
  }
  const btn = document.getElementById("btn-theme-toggle");
  if (btn) {
    btn.innerHTML = next === "dark" ? SUN_SVG : MOON_SVG;
    const tip = next === "dark" ? "切换到浅色主题 (Light)" : "切换到深色主题 (Dark)";
    btn.title = tip;
    btn.setAttribute("aria-label", tip);
  }
}

function renderMetaSummary(meta) {
  const el = document.getElementById("meta-summary");
  if (!el) return;
  if (!meta) {
    el.textContent = "离线";
    return;
  }
  const raHarnesses = Array.isArray(meta.ra?.harnesses) ? meta.ra.harnesses : [];
  if (meta.ra?.enabled && raHarnesses.length > 0) {
    el.textContent = `Ra · ${raHarnesses.length} 引擎`;
  } else {
    el.textContent = `${meta.agy?.executable || "agy"}`;
  }
}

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

function openMetaModal(meta) {
  if (!meta) {
    toast("暂无环境元信息", "err");
    return;
  }
  const harnesses = Array.isArray(meta.ra?.harnesses) ? meta.ra.harnesses.join(", ") : "agy";
  openModal(
    "FlowForge-agy 运行环境",
    `<div class="stack" style="gap:10px;">
      <div class="meta-kv-grid">
        <div class="meta-kv"><span class="muted">仓库根目录</span><code class="mono">${esc(meta.repository_root || "")}</code></div>
        <div class="meta-kv"><span class="muted">计划目录</span><code class="mono">${esc(meta.plans_dir || "")}</code></div>
        <div class="meta-kv"><span class="muted">Runs 目录</span><code class="mono">${esc(meta.runs_dir || "")}</code></div>
        <div class="meta-kv"><span class="muted">协议日志</span><code class="mono">${esc(meta.protocol_log_dir || "")}</code></div>
        <div class="meta-kv"><span class="muted">Ra 线程表</span><code class="mono">${esc(meta.threads_file || "未配置")}</code></div>
        <div class="meta-kv"><span class="muted">可用引擎</span><code class="mono">${esc(harnesses)}</code></div>
        <div class="meta-kv"><span class="muted">AGY 默认配置</span><code class="mono">mode=${esc(meta.agy?.mode || "default")} · warn_after=${esc(meta.agy?.warn_after || "none")}</code></div>
        <div class="meta-kv"><span class="muted">服务实例</span><code class="mono">boot=${esc(meta.runtime?.boot_id || "-")} · active_tasks=${esc(meta.runtime?.active_tasks ?? 0)}</code></div>
      </div>
    </div>`
  );
}

async function bootstrap() {
  applyTheme(currentTheme());
  const themeBtn = document.getElementById("btn-theme-toggle");
  if (themeBtn) {
    themeBtn.onclick = () => applyTheme(currentTheme() === "dark" ? "light" : "dark");
  }

  document.getElementById("modal-close").onclick = closeModal;
  document.getElementById("modal-backdrop").onclick = (e) => {
    if (e.target.id === "modal-backdrop") closeModal();
  };
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      const mb = document.getElementById("modal-backdrop");
      if (mb && !mb.classList.contains("hidden")) closeModal();
    }
  });

  let meta = null;
  try {
    meta = await apiFetch("/api/meta");
    renderMetaSummary(meta);
  } catch (err) {
    const el = document.getElementById("meta-summary");
    if (el) el.textContent = "连接失败";
    toast(`元信息加载失败: ${err.message}`, "err");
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

  const metaBtn = document.getElementById("meta-info-btn");
  if (metaBtn) {
    metaBtn.onclick = () => openMetaModal(ctx.meta);
  }

  const chatEl = document.getElementById("view-chat");
  const studioEl = document.getElementById("view-studio");
  const monitorEl = document.getElementById("view-monitor");

  const chat = createChatWorkbench(chatEl, ctx);
  const studio = createPlanStudio(studioEl, ctx);
  const monitor = createRunMonitor(monitorEl, ctx);

  function switchView(name) {
    const viewName = VALID_VIEWS.has(name) ? name : "chat";
    try {
      localStorage.setItem(ACTIVE_VIEW_KEY, viewName);
    } catch {
      // ignore storage errors
    }
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });
    chatEl.classList.toggle("active", viewName === "chat");
    studioEl.classList.toggle("active", viewName === "studio");
    monitorEl.classList.toggle("active", viewName === "monitor");
    if (viewName === "chat") {
      chat.onActivate();
    } else {
      chat.onDeactivate();
    }
    if (viewName === "studio") {
      studio.onActivate();
    } else {
      studio.onDeactivate();
    }
    if (viewName === "monitor") {
      monitor.onActivate?.();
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
  };

  await Promise.all([chat.init(), studio.init(), monitor.init()]);

  let savedView = "chat";
  try {
    const v = localStorage.getItem(ACTIVE_VIEW_KEY);
    if (VALID_VIEWS.has(v)) savedView = v;
  } catch {
    // ignore
  }
  switchView(savedView);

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
    renderMetaSummary(latest);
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
