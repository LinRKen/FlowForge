import { apiFetch, esc } from "./api.js?v=78";
import { createChatWorkbench } from "./chat_workbench.js?v=79";
import { createBuildView } from "./wb_build.js?v=79";
import { createGitGraphView } from "./wb_git_graph.js?v=78";
import { createTerminalDrawer } from "./wb_terminal.js?v=78";

const THEME_KEY = "ffa.theme";
const ACTIVE_VIEW_KEY = "ffa.active_view_v1";
const GLOW_PREFS_KEY = "ffa.glow_prefs_v1";
const DEFAULT_GLOW_PREFS = Object.freeze({
  enabled: true,
  spin: true,
  breathe: true,
  spinSec: 2.8,
  breatheSec: 2.2,
});
const VALID_VIEWS = new Set(["chat", "build", "git"]);

function clampGlowNum(val, min, max, fallback) {
  const n = Number(val);
  if (!Number.isFinite(n)) return fallback;
  return Math.round(Math.min(max, Math.max(min, n)) * 10) / 10;
}

function normalizeGlowPrefs(raw) {
  return {
    enabled: raw?.enabled !== false,
    spin: raw?.spin !== false,
    breathe: raw?.breathe !== false,
    spinSec: clampGlowNum(raw?.spinSec, 0.8, 8.0, DEFAULT_GLOW_PREFS.spinSec),
    breatheSec: clampGlowNum(raw?.breatheSec, 0.8, 6.0, DEFAULT_GLOW_PREFS.breatheSec),
  };
}

function loadGlowPrefs() {
  try {
    const raw = localStorage.getItem(GLOW_PREFS_KEY);
    if (!raw) return { ...DEFAULT_GLOW_PREFS };
    return normalizeGlowPrefs(JSON.parse(raw));
  } catch {
    return { ...DEFAULT_GLOW_PREFS };
  }
}

function saveGlowPrefs(prefs) {
  const normalized = normalizeGlowPrefs(prefs);
  try {
    localStorage.setItem(GLOW_PREFS_KEY, JSON.stringify(normalized));
  } catch {
    // ignore storage errors
  }
  return normalized;
}

function applyGlowPrefs(prefs) {
  const p = normalizeGlowPrefs(prefs);
  const root = document.documentElement;
  root.dataset.glowEnabled = p.enabled ? "on" : "off";
  root.dataset.glowSpin = p.spin ? "on" : "off";
  root.dataset.glowBreathe = p.breathe ? "on" : "off";
  root.style.setProperty("--ag-glow-spin-dur", `${p.spinSec.toFixed(1)}s`);
  root.style.setProperty("--ag-glow-breathe-dur", `${p.breatheSec.toFixed(1)}s`);
  return p;
}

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
  const favicon = document.getElementById("app-favicon");
  if (favicon) {
    favicon.setAttribute("href", next === "dark" ? "/static/favicon-dark.svg?v=78" : "/static/favicon-light.svg?v=78");
  }
  if (typeof window !== "undefined" && window.ffaDesktop?.setTheme) {
    window.ffaDesktop.setTheme(next).catch(() => {});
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
    el.textContent = `多引擎 · ${raHarnesses.length} 引擎`;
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

function buildEnvInfoHtml(meta) {
  if (!meta) {
    return `<div class="muted" style="font-size:13px;">暂无环境元信息</div>`;
  }
  const harnesses = Array.isArray(meta.ra?.harnesses) ? meta.ra.harnesses.join(", ") : "agy";
  return `<div class="stack" style="gap:10px;">
    <div class="meta-kv-grid">
      <div class="meta-kv"><span class="muted">仓库根目录</span><code class="mono">${esc(meta.repository_root || "")}</code></div>
      <div class="meta-kv"><span class="muted">状态数据库</span><code class="mono">${esc(meta.state_db_path || "")}</code></div>
      <div class="meta-kv"><span class="muted">协议日志</span><code class="mono">${esc(meta.protocol_log_dir || "")}</code></div>
      <div class="meta-kv"><span class="muted">项目线程表</span><code class="mono">${esc(meta.threads_file || "未配置")}</code></div>
      <div class="meta-kv"><span class="muted">可用引擎</span><code class="mono">${esc(harnesses)}</code></div>
      <div class="meta-kv"><span class="muted">AGY 默认配置</span><code class="mono">mode=${esc(meta.agy?.mode || "default")} · warn_after=${esc(meta.agy?.warn_after || "none")}</code></div>
      <div class="meta-kv"><span class="muted">服务实例</span><code class="mono">boot=${esc(meta.runtime?.boot_id || "-")} · active_tasks=${esc(meta.runtime?.active_tasks ?? 0)}</code></div>
    </div>
  </div>`;
}

async function bootstrap() {
  applyTheme(currentTheme());
  applyGlowPrefs(loadGlowPrefs());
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

  const isDesktop = typeof window !== "undefined" && Boolean(window.ffaDesktop?.isDesktop);
  let activeView = "chat";
  let sidebarCollapsed = false;

  const syncCornerSettingsVisibility = () => {
    const cornerBtn = document.getElementById("btn-corner-settings");
    if (!cornerBtn) return;
    const shouldShow = activeView !== "chat" || sidebarCollapsed;
    cornerBtn.classList.toggle("hidden", !shouldShow);
  };

  let ctx = null;
  const openSettingsModal = async (opts = {}) => {
    const desktop = isDesktop ? window.ffaDesktop : null;
    const defaultTab = opts.tab || (desktop ? "desktop" : "appearance");
    let activeTab = (!desktop && defaultTab === "desktop") ? "appearance" : defaultTab;

    let cfgRes = null;
    let statusRes = null;
    if (desktop) {
      [cfgRes, statusRes] = await Promise.all([
        desktop.getSettings().catch(() => null),
        desktop.getBackendStatus().catch(() => null),
      ]);
    }
    const s = cfgRes?.settings || {};
    const notif = s.notifications || {};
    const svcState = statusRes?.service?.activeState || "unknown";
    const healthOk = Boolean(statusRes?.health?.ok);
    const activeTasks = Number(statusRes?.health?.meta?.runtime?.active_tasks || 0);
    const themeNow = currentTheme();

    const tabsHtml = `
      <div class="settings-tabs" role="tablist">
        ${desktop ? `<button class="settings-tab-btn ${activeTab === "desktop" ? "active" : ""}" data-settings-tab="desktop" type="button" role="tab">桌面端与后端</button>` : ""}
        <button class="settings-tab-btn ${activeTab === "appearance" ? "active" : ""}" data-settings-tab="appearance" type="button" role="tab">外观与通用</button>
        <button class="settings-tab-btn ${activeTab === "context" ? "active" : ""}" data-settings-tab="context" type="button" role="tab">上下文上限</button>
        <button class="settings-tab-btn ${activeTab === "env" ? "active" : ""}" data-settings-tab="env" type="button" role="tab">运行环境</button>
      </div>
    `;

    const desktopPaneHtml = desktop ? `
      <div class="settings-pane ${activeTab === "desktop" ? "" : "hidden"}" data-settings-pane="desktop">
        <div class="stack" style="gap:12px;">
          <div class="desktop-settings-section">
            <h3>WSL2 后端服务（${esc(s.wslDistro || "Ubuntu-24.04")}）</h3>
            <div class="desktop-settings-row">
              <span>运行状态：<strong id="ds-backend-state">${healthOk ? `在线 (${esc(svcState)})` : `离线 (${esc(svcState)})`}</strong> · 活跃任务：<span id="ds-active-tasks">${activeTasks}</span></span>
              <div class="row" style="gap:6px;">
                <button id="ds-btn-restart" class="btn btn-sm" type="button">重启后端</button>
                <button id="ds-btn-stop" class="btn btn-sm btn-ghost" type="button">停止后端</button>
                <button id="ds-btn-logs" class="btn btn-sm btn-ghost" type="button">查看日志</button>
              </div>
            </div>
            <pre id="ds-logs-box" class="desktop-logs-pre ${opts?.showLogs ? "" : "hidden"}">${opts?.showLogs ? "正在加载日志..." : ""}</pre>
          </div>

          <div class="desktop-settings-section">
            <h3>窗口与启动</h3>
            <div class="desktop-settings-row">
              <label for="ds-close-action">点击关闭按钮时</label>
              <select id="ds-close-action" class="input" style="width:auto;">
                <option value="minimize_to_tray" ${s.closeAction === "minimize_to_tray" ? "selected" : ""}>最小化到系统托盘</option>
                <option value="quit" ${s.closeAction === "quit" ? "selected" : ""}>直接退出桌面端</option>
              </select>
            </div>
            <div class="desktop-settings-row">
              <label for="ds-quit-backend">退出桌面端时对 WSL2 后端</label>
              <select id="ds-quit-backend" class="input" style="width:auto;">
                <option value="keep_running" ${s.quitBackendAction === "keep_running" ? "selected" : ""}>保持后端在后台继续运行（推荐）</option>
                <option value="ask_if_idle" ${s.quitBackendAction === "ask_if_idle" ? "selected" : ""}>无活跃任务时弹窗询问</option>
                <option value="stop_backend" ${s.quitBackendAction === "stop_backend" ? "selected" : ""}>停止 WSL2 后端</option>
              </select>
            </div>
            <div class="desktop-settings-checks">
              <label><input id="ds-autolaunch" type="checkbox" ${s.autoLaunch ? "checked" : ""} /> 开机自启（静默驻留托盘并拉起后端）</label>
            </div>
            <div class="desktop-settings-row">
              <label><input id="ds-shortcut-on" type="checkbox" ${s.globalShortcutEnabled !== false ? "checked" : ""} /> 全局呼出 / 隐藏快捷键</label>
              <div class="row" style="gap:6px;">
                <input id="ds-shortcut-val" class="input mono" type="text" style="width:150px;" value="${esc(s.globalShortcut || "Alt+Shift+F")}" placeholder="如 Alt+Shift+F" />
                <button id="ds-shortcut-reset" class="btn btn-sm btn-ghost" type="button">恢复默认</button>
              </div>
            </div>
          </div>

          <div class="desktop-settings-section">
            <h3>Windows 原生桌面通知</h3>
            <div class="desktop-settings-row">
              <label for="ds-notify-mode">触发时机</label>
              <div class="row" style="gap:6px;">
                <select id="ds-notify-mode" class="input" style="width:auto;">
                  <option value="background_only" ${notif.mode === "background_only" ? "selected" : ""}>仅窗口在后台或托盘时提醒（推荐）</option>
                  <option value="always" ${notif.mode === "always" ? "selected" : ""}>无论前后台总是提醒</option>
                  <option value="action_only" ${notif.mode === "action_only" ? "selected" : ""}>仅需人工介入时（选项 / Monitor / 报错）</option>
                  <option value="off" ${notif.mode === "off" ? "selected" : ""}>关闭全部系统通知</option>
                </select>
                <button id="ds-test-notify" class="btn btn-sm" type="button">测试通知</button>
              </div>
            </div>
            <div class="desktop-settings-checks">
              <label><input id="ds-n-complete" type="checkbox" ${notif.onComplete !== false ? "checked" : ""} /> 任务完成</label>
              <label><input id="ds-n-question" type="checkbox" ${notif.onQuestion !== false ? "checked" : ""} /> 待选确认卡片</label>
              <label><input id="ds-n-monitor" type="checkbox" ${notif.onMonitor !== false ? "checked" : ""} /> Monitor 监控触发</label>
              <label><input id="ds-n-timeout" type="checkbox" ${notif.onTimeout !== false ? "checked" : ""} /> 长耗时提醒</label>
            </div>
          </div>

          <div class="row" style="justify-content:space-between; gap:8px;">
            <span class="muted mono" style="font-size:11px;">${esc(cfgRes?.settingsPath || "")}</span>
            <div class="row" style="gap:8px;">
              <button id="ds-btn-cancel" class="btn btn-sm btn-ghost" type="button">取消</button>
              <button id="ds-btn-save" class="btn btn-sm btn-primary" type="button">保存设置</button>
            </div>
          </div>
        </div>
      </div>
    ` : "";

    let glowNow = loadGlowPrefs();
    const glowStatusText = (p) => {
      if (!p.enabled) return "已关闭";
      const parts = [];
      if (p.spin) parts.push(`转动 ${p.spinSec.toFixed(1)}s`);
      if (p.breathe) parts.push(`呼吸 ${p.breatheSec.toFixed(1)}s`);
      return parts.length ? parts.join(" · ") : "静态常亮";
    };

    const appearancePaneHtml = `
      <div class="settings-pane ${activeTab === "appearance" ? "" : "hidden"}" data-settings-pane="appearance">
        <div class="stack" style="gap:12px;">
          <div class="desktop-settings-section">
            <h3>界面外观主题</h3>
            <div class="theme-option-grid">
              <button class="theme-option-card ${themeNow === "light" ? "active" : ""}" data-theme-choice="light" type="button">
                <span class="theme-swatch theme-swatch-light"></span>
                <span class="theme-option-meta">
                  <strong>浅色模式 (Light)</strong>
                  <span class="muted">明亮高对比，同步切换浅色图标与标题栏</span>
                </span>
              </button>
              <button class="theme-option-card ${themeNow === "dark" ? "active" : ""}" data-theme-choice="dark" type="button">
                <span class="theme-swatch theme-swatch-dark"></span>
                <span class="theme-option-meta">
                  <strong>深色模式 (Dark)</strong>
                  <span class="muted">低眩光深灰背景，同步切换深色图标与标题栏</span>
                </span>
              </button>
            </div>
          </div>

          <div class="desktop-settings-section">
            <div class="row" style="justify-content:space-between; align-items:center; gap:8px;">
              <h3 style="margin:0;">运行中呼吸灯效</h3>
              <button id="glow-opt-reset" class="btn btn-sm btn-ghost" type="button">恢复默认</button>
            </div>
            <div class="glow-settings-box">
              <div class="glow-toggle-grid">
                <label class="glow-switch-label"><input id="glow-opt-enabled" type="checkbox" ${glowNow.enabled ? "checked" : ""} /> 启用彩色环绕灯</label>
                <label class="glow-switch-label"><input id="glow-opt-spin" type="checkbox" ${glowNow.spin ? "checked" : ""} ${glowNow.enabled ? "" : "disabled"} /> 流光转动</label>
                <label class="glow-switch-label"><input id="glow-opt-breathe" type="checkbox" ${glowNow.breathe ? "checked" : ""} ${glowNow.enabled ? "" : "disabled"} /> 呼吸光晕</label>
              </div>
              <div class="glow-slider-row">
                <span class="glow-slider-label">转动速度</span>
                <span class="glow-slider-end">快</span>
                <input id="glow-opt-spin-sec" class="glow-slider-input" type="range" min="0.8" max="8.0" step="0.2" value="${glowNow.spinSec.toFixed(1)}" ${glowNow.enabled && glowNow.spin ? "" : "disabled"} />
                <span class="glow-slider-end">慢</span>
                <span id="glow-val-spin-sec" class="glow-slider-value mono">${glowNow.spinSec.toFixed(1)}s/圈</span>
              </div>
              <div class="glow-slider-row">
                <span class="glow-slider-label">呼吸速度</span>
                <span class="glow-slider-end">快</span>
                <input id="glow-opt-breathe-sec" class="glow-slider-input" type="range" min="0.8" max="6.0" step="0.2" value="${glowNow.breatheSec.toFixed(1)}" ${glowNow.enabled && glowNow.breathe ? "" : "disabled"} />
                <span class="glow-slider-end">慢</span>
                <span id="glow-val-breathe-sec" class="glow-slider-value mono">${glowNow.breatheSec.toFixed(1)}s/次</span>
              </div>
              <div class="glow-preview-wrap">
                <div class="ag-composer-shell is-running glow-preview-shell">
                  <div class="ag-composer-halo" aria-hidden="true"><div class="ag-glow-rotor"></div></div>
                  <div class="ag-composer-ring" aria-hidden="true"><div class="ag-glow-rotor"></div></div>
                  <div class="glow-preview-inner">
                    <span>运行状态实时预览</span>
                    <span id="glow-preview-badge" class="mono">${esc(glowStatusText(glowNow))}</span>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    `;

    const ctxLimitsResp = await apiFetch("/api/context-limits").catch(() => ({ items: [] }));
    const ctxLimitItems = Array.isArray(ctxLimitsResp?.items) ? ctxLimitsResp.items : [];
    const renderCtxLimitRows = (items) => {
      if (!items.length) {
        return `<div class="muted" style="font-size:12px;">尚未配置自定义上下文软上限（默认：agy 120k / codex 100k / claude 120k / kimi 96k / deepseek 64k）</div>`;
      }
      return items.map((it) => {
        const mVal = it.model || it.model_pattern || "*";
        return `
        <div class="desktop-settings-row ctx-limit-row">
          <span class="mono" style="font-size:12px;">${esc(it.harness)} / ${esc(mVal)}</span>
          <div class="row" style="gap:8px; align-items:center;">
            <span class="badge">${esc(Math.round(Number(it.soft_limit_tokens || 0) / 1000))}k tokens</span>
            <button class="btn btn-sm btn-ghost ctx-limit-del" data-harness="${esc(it.harness)}" data-model="${esc(mVal)}" type="button">删除</button>
          </div>
        </div>
      `;
      }).join("");
    };

    const contextPaneHtml = `
      <div class="settings-pane ${activeTab === "context" ? "" : "hidden"}" data-settings-pane="context">
        <div class="stack" style="gap:12px;">
          <div class="desktop-settings-section">
            <h3>自定义模型上下文软上限（D3）</h3>
            <p class="muted" style="font-size:12px; margin:0 0 8px;">当切换引擎或单轮历史估算 token 超过软上限时，FlowForge 自动保留第 1 轮与最近关键轮次原文，中间段生成结构化摘要，避免上下文溢出与缓存失效。</p>
            <div class="row" style="gap:6px; flex-wrap:wrap; margin-bottom:10px;">
              <select id="ctx-limit-harness" class="input" style="width:auto;">
                <option value="*">全部引擎 (*)</option>
                <option value="agy">agy</option>
                <option value="codex">codex</option>
                <option value="claude">claude</option>
                <option value="kimi">kimi</option>
                <option value="deepseek">deepseek</option>
              </select>
              <input id="ctx-limit-model" class="input mono" type="text" style="flex:1; min-width:140px;" placeholder="模型名或通配符，如 * 或 gpt-*" value="*" />
              <input id="ctx-limit-tokens" class="input mono" type="number" min="4000" step="4000" style="width:120px;" value="120000" placeholder="tokens" />
              <button id="ctx-limit-save" class="btn btn-sm btn-primary" type="button">保存规则</button>
            </div>
            <div id="ctx-limit-list" class="stack" style="gap:6px;">
              ${renderCtxLimitRows(ctxLimitItems)}
            </div>
          </div>
        </div>
      </div>
    `;

    const envPaneHtml = `
      <div class="settings-pane ${activeTab === "env" ? "" : "hidden"}" data-settings-pane="env">
        ${buildEnvInfoHtml(ctx?.meta)}
      </div>
    `;

    openModal("FlowForge 设置", `${tabsHtml}${desktopPaneHtml}${appearancePaneHtml}${contextPaneHtml}${envPaneHtml}`);

    const body = document.getElementById("modal-body");
    if (!body) return;

    body.querySelectorAll("[data-settings-tab]").forEach((btn) => {
      btn.onclick = () => {
        activeTab = btn.dataset.settingsTab || "appearance";
        body.querySelectorAll("[data-settings-tab]").forEach((b) => {
          b.classList.toggle("active", b.dataset.settingsTab === activeTab);
        });
        body.querySelectorAll("[data-settings-pane]").forEach((pane) => {
          pane.classList.toggle("hidden", pane.dataset.settingsPane !== activeTab);
        });
      };
    });

    body.querySelectorAll("[data-theme-choice]").forEach((btn) => {
      btn.onclick = () => {
        const nextTheme = btn.dataset.themeChoice === "dark" ? "dark" : "light";
        applyTheme(nextTheme);
        body.querySelectorAll("[data-theme-choice]").forEach((b) => {
          b.classList.toggle("active", b.dataset.themeChoice === nextTheme);
        });
      };
    });

    const elGlowEnabled = document.getElementById("glow-opt-enabled");
    const elGlowSpin = document.getElementById("glow-opt-spin");
    const elGlowBreathe = document.getElementById("glow-opt-breathe");
    const elGlowSpinSec = document.getElementById("glow-opt-spin-sec");
    const elGlowBreatheSec = document.getElementById("glow-opt-breathe-sec");
    const elGlowSpinVal = document.getElementById("glow-val-spin-sec");
    const elGlowBreatheVal = document.getElementById("glow-val-breathe-sec");
    const elGlowPreviewBadge = document.getElementById("glow-preview-badge");
    const elGlowReset = document.getElementById("glow-opt-reset");

    const syncGlowControls = (next) => {
      glowNow = applyGlowPrefs(saveGlowPrefs(next));
      if (elGlowEnabled) elGlowEnabled.checked = glowNow.enabled;
      if (elGlowSpin) {
        elGlowSpin.checked = glowNow.spin;
        elGlowSpin.disabled = !glowNow.enabled;
      }
      if (elGlowBreathe) {
        elGlowBreathe.checked = glowNow.breathe;
        elGlowBreathe.disabled = !glowNow.enabled;
      }
      if (elGlowSpinSec) {
        elGlowSpinSec.value = glowNow.spinSec.toFixed(1);
        elGlowSpinSec.disabled = !(glowNow.enabled && glowNow.spin);
      }
      if (elGlowBreatheSec) {
        elGlowBreatheSec.value = glowNow.breatheSec.toFixed(1);
        elGlowBreatheSec.disabled = !(glowNow.enabled && glowNow.breathe);
      }
      if (elGlowSpinVal) elGlowSpinVal.textContent = `${glowNow.spinSec.toFixed(1)}s/圈`;
      if (elGlowBreatheVal) elGlowBreatheVal.textContent = `${glowNow.breatheSec.toFixed(1)}s/次`;
      if (elGlowPreviewBadge) elGlowPreviewBadge.textContent = glowStatusText(glowNow);
    };

    if (elGlowEnabled) {
      elGlowEnabled.onchange = () => syncGlowControls({ ...glowNow, enabled: elGlowEnabled.checked });
    }
    if (elGlowSpin) {
      elGlowSpin.onchange = () => syncGlowControls({ ...glowNow, spin: elGlowSpin.checked });
    }
    if (elGlowBreathe) {
      elGlowBreathe.onchange = () => syncGlowControls({ ...glowNow, breathe: elGlowBreathe.checked });
    }
    if (elGlowSpinSec) {
      elGlowSpinSec.oninput = () => syncGlowControls({ ...glowNow, spinSec: elGlowSpinSec.value });
    }
    if (elGlowBreatheSec) {
      elGlowBreatheSec.oninput = () => syncGlowControls({ ...glowNow, breatheSec: elGlowBreatheSec.value });
    }
    if (elGlowReset) {
      elGlowReset.onclick = () => syncGlowControls({ ...DEFAULT_GLOW_PREFS });
    }

    const bindCtxLimitDelete = () => {
      body.querySelectorAll(".ctx-limit-del").forEach((delBtn) => {
        delBtn.onclick = async () => {
          const h = delBtn.dataset.harness || "*";
          const m = delBtn.dataset.model || "*";
          try {
            const res = await apiFetch(`/api/context-limits?harness=${encodeURIComponent(h)}&model_pattern=${encodeURIComponent(m)}`, {
              method: "DELETE",
            });
            const listEl = document.getElementById("ctx-limit-list");
            if (listEl) listEl.innerHTML = renderCtxLimitRows(res.items || []);
            bindCtxLimitDelete();
            toast("已删除上下文上限规则", "ok");
          } catch (err) {
            toast(err.message, "err");
          }
        };
      });
    };
    bindCtxLimitDelete();
    const ctxSaveBtn = document.getElementById("ctx-limit-save");
    if (ctxSaveBtn) {
      ctxSaveBtn.onclick = async () => {
        const harness = document.getElementById("ctx-limit-harness")?.value || "*";
        const model_pattern = (document.getElementById("ctx-limit-model")?.value || "*").trim() || "*";
        const soft_limit_tokens = Number(document.getElementById("ctx-limit-tokens")?.value || 0);
        if (!Number.isFinite(soft_limit_tokens) || soft_limit_tokens < 4000) {
          toast("软上限需至少 4000 tokens", "err");
          return;
        }
        try {
          const res = await apiFetch("/api/context-limits", {
            method: "PUT",
            body: { harness, model_pattern, soft_limit_tokens },
          });
          const listEl = document.getElementById("ctx-limit-list");
          if (listEl) listEl.innerHTML = renderCtxLimitRows(res.items || []);
          bindCtxLimitDelete();
          toast(`已保存 ${harness}/${model_pattern} 软上限`, "ok");
        } catch (err) {
          toast(err.message, "err");
        }
      };
    }

    if (desktop) {
      const loadLogs = async () => {
        const pre = document.getElementById("ds-logs-box");
        if (!pre) return;
        pre.classList.remove("hidden");
        pre.textContent = "正在加载 WSL2 后端日志...";
        const res = await desktop.getBackendLogs(150).catch((e) => ({ logs: e.message }));
        pre.textContent = res?.logs || "暂无日志";
        pre.scrollTop = pre.scrollHeight;
      };
      if (opts?.showLogs) {
        loadLogs();
      }

      document.getElementById("ds-btn-logs").onclick = loadLogs;
      document.getElementById("ds-btn-restart").onclick = async () => {
        const btn = document.getElementById("ds-btn-restart");
        btn.disabled = true;
        btn.textContent = "重启中...";
        const res = await desktop.restartBackend().catch((e) => ({ ok: false, error: e.message }));
        btn.disabled = false;
        btn.textContent = "重启后端";
        if (res?.ok) {
          toast("WSL2 后端已重启", "ok");
          const st = await desktop.getBackendStatus().catch(() => null);
          const lbl = document.getElementById("ds-backend-state");
          if (lbl && st) lbl.textContent = st.health?.ok ? `在线 (${st.service?.activeState || "active"})` : "离线";
        } else {
          toast(`重启失败：${res?.error || "未知错误"}`, "err");
        }
      };
      document.getElementById("ds-btn-stop").onclick = async () => {
        const res = await desktop.stopBackend().catch((e) => ({ ok: false, error: e.message }));
        if (res?.ok) {
          toast("WSL2 后端已停止", "ok");
          const lbl = document.getElementById("ds-backend-state");
          if (lbl) lbl.textContent = "离线 (inactive)";
        } else {
          toast(`停止失败：${res?.error || "未知错误"}`, "err");
        }
      };
      document.getElementById("ds-shortcut-reset").onclick = () => {
        const inp = document.getElementById("ds-shortcut-val");
        if (inp) inp.value = "Alt+Shift+F";
      };
      document.getElementById("ds-test-notify").onclick = () => {
        desktop.testNotify().then((r) => {
          if (r?.ok === false) toast(r.reason || "系统通知不可用", "err");
        });
      };
      document.getElementById("ds-btn-cancel").onclick = closeModal;
      document.getElementById("ds-btn-save").onclick = async () => {
        const patch = {
          closeAction: document.getElementById("ds-close-action").value,
          quitBackendAction: document.getElementById("ds-quit-backend").value,
          autoLaunch: document.getElementById("ds-autolaunch").checked,
          globalShortcutEnabled: document.getElementById("ds-shortcut-on").checked,
          globalShortcut: document.getElementById("ds-shortcut-val").value.trim() || "Alt+Shift+F",
          notifications: {
            mode: document.getElementById("ds-notify-mode").value,
            onComplete: document.getElementById("ds-n-complete").checked,
            onQuestion: document.getElementById("ds-n-question").checked,
            onMonitor: document.getElementById("ds-n-monitor").checked,
            onTimeout: document.getElementById("ds-n-timeout").checked,
          },
        };
        const res = await desktop.updateSettings(patch).catch((e) => ({ error: e.message }));
        if (res?.error) {
          toast(res.error, "err");
          return;
        }
        if (res?.shortcutResult && !res.shortcutResult.ok) {
          toast(`设置已保存，但${res.shortcutResult.error}`, "warn");
        } else {
          toast("桌面端设置已保存", "ok");
        }
        closeModal();
      };
    }
  };

  ctx = {
    meta,
    toast,
    openModal,
    closeModal,
    openSettingsModal: (opts) => openSettingsModal(opts).catch((e) => toast(e.message, "err")),
    onSidebarStateChange: (collapsed) => {
      sidebarCollapsed = Boolean(collapsed);
      syncCornerSettingsVisibility();
    },
    openRunInMonitor: null,
    openPlansMdInStudio: null,
    openConversationInChat: null,
  };

  const metaBtn = document.getElementById("meta-info-btn");
  if (metaBtn) {
    metaBtn.onclick = () => ctx.openSettingsModal({ tab: "env" });
  }
  const cornerSettingsBtn = document.getElementById("btn-corner-settings");
  if (cornerSettingsBtn) {
    cornerSettingsBtn.onclick = () => ctx.openSettingsModal();
  }

  const chatEl = document.getElementById("view-chat");
  const buildEl = document.getElementById("view-build");
  const gitEl = document.getElementById("view-git");
  const termDrawerEl = document.getElementById("terminal-drawer");

  const chat = createChatWorkbench(chatEl, ctx);
  const buildView = createBuildView(buildEl, ctx);
  const gitView = createGitGraphView(gitEl, ctx);
  const terminalDrawer = createTerminalDrawer(termDrawerEl, ctx);

  function switchView(name) {
    const viewName = VALID_VIEWS.has(name) ? name : "chat";
    activeView = viewName;
    try {
      localStorage.setItem(ACTIVE_VIEW_KEY, viewName);
    } catch {
      // ignore storage errors
    }
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });
    chatEl.classList.toggle("active", viewName === "chat");
    buildEl?.classList.toggle("active", viewName === "build");
    gitEl?.classList.toggle("active", viewName === "git");
    syncCornerSettingsVisibility();
    if (viewName === "chat") {
      chat.onActivate();
    } else {
      chat.onDeactivate();
    }
    if (viewName === "build") buildView.onActivate();
    else buildView.onDeactivate();
    if (viewName === "git") gitView.onActivate();
    else gitView.onDeactivate();
  }

  ctx.switchView = switchView;
  ctx.openTerminalDrawer = (opts) => terminalDrawer.openWith(opts);
  ctx.openConversationInChat = async (convId) => {
    switchView("chat");
    await chat.refreshThreads();
    await chat.selectConversation(convId);
  };
  ctx.openBuildProject = (projectId) => {
    switchView("build");
    return buildView.selectProject(projectId);
  };

  document.getElementById("tab-chat").onclick = () => switchView("chat");
  document.getElementById("tab-build")?.addEventListener("click", () => switchView("build"));
  document.getElementById("tab-git")?.addEventListener("click", () => switchView("git"));
  document.getElementById("btn-terminal-toggle")?.addEventListener("click", () => terminalDrawer.toggle());
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey && e.key === "`") {
      e.preventDefault();
      terminalDrawer.toggle();
    }
  });

  await Promise.all([chat.init(), buildView.init(), gitView.init()]);

  if (isDesktop) {
    document.documentElement.classList.add("is-desktop-app");
    window.ffaDesktop.setTheme?.(currentTheme()).catch(() => {});

    window.ffaDesktop.onOpenSettings?.((opts) => {
      ctx.openSettingsModal({ tab: "desktop", showLogs: Boolean(opts?.showLogs) });
    });

    window.ffaDesktop.onNavigate?.(async (route) => {
      if (!route || typeof route !== "object") return;
      if (route.view) switchView(route.view);
      if (route.roomId) {
        switchView("chat");
        await chat.selectRoom?.(route.roomId).catch(() => {});
      } else if (route.convId) {
        switchView("chat");
        await chat.selectConversation?.(route.convId).catch(() => {});
      }
    });
  }

  // Mount external plugins into generic topbar / banner slots without hardcoding plugin logic in FFa core.
  (async () => {
    const slotRoot = document.getElementById("plugin-slots");
    const bannerRoot = document.getElementById("plugin-banner-slot");
    if (!slotRoot) return;
    const resp = await apiFetch("/api/plugins").catch(() => null);
    const list = Array.isArray(resp?.plugins) ? resp.plugins : [];
    for (const p of list) {
      if (!p || !p.ui_url) continue;
      try {
        const ver = encodeURIComponent(p.version || "1");
        const mod = await import(`${p.ui_url}?v=${ver}`);
        if (typeof mod?.mountPlugin !== "function") continue;
        const pSlot = document.createElement("div");
        pSlot.className = "plugin-slot-item";
        pSlot.dataset.pluginId = p.id;
        slotRoot.appendChild(pSlot);

        const pBanner = document.createElement("div");
        pBanner.className = "plugin-banner-item hidden";
        pBanner.dataset.pluginId = p.id;
        if (bannerRoot) bannerRoot.appendChild(pBanner);

        const syncBannerVisibility = () => {
          if (!bannerRoot) return;
          const anyVisible = Array.from(bannerRoot.children).some((el) => !el.classList.contains("hidden"));
          bannerRoot.classList.toggle("hidden", !anyVisible);
        };

        await mod.mountPlugin({
          plugin: p,
          apiBase: p.api_base || `/api/plugins/${encodeURIComponent(p.id)}`,
          slotEl: pSlot,
          bannerEl: pBanner,
          setBannerVisible: (visible) => {
            pBanner.classList.toggle("hidden", !visible);
            syncBannerVisibility();
          },
          apiFetch,
          esc,
          toast,
          openModal,
          closeModal,
          refreshViews: () => {
            chat.onActivate();
          },
        });
      } catch (err) {
        console.warn(`[FFa plugin:${p.id}] UI mount failed:`, err);
      }
    }
  })();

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
