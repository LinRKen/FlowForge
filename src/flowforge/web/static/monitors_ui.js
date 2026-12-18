/**
 * FFa Universal Monitors UI:
 * - Shared SSE client (`/api/monitors/stream`)
 * - Header badge summary helper (`renderMonitorPillHtml`)
 * - Scoped modal/drawer (`openMonitorsDrawer`) for War Rooms and Single Chats / Ra Threads
 * - Global console panel (`renderGlobalMonitorsPanel`) inside Task Console (`#view-monitor`)
 */

import { apiFetch, esc } from "./api.js";

const _state = {
  monitors: [],
  config: { default_webhook_url: "", webhook_enabled: true, max_ssh_concurrency: 2 },
  loaded: false,
  es: null,
  reconnectTimer: null,
  hideTimer: null,
  lifecycleBound: false,
  listeners: new Set(),
};

const PROBE_LABELS = {
  process_log: "进程/日志",
  artifact: "产物文件",
  http: "HTTP 探活",
  room_watchdog: "群自巡检",
  timer: "定时唤醒",
  command: "只读命令",
};

const STATUS_META = {
  active: { label: "监控中", cls: "badge-running" },
  paused: { label: "已暂停", cls: "badge-paused" },
  completed: { label: "已完赛", cls: "badge-done" },
  exhausted: { label: "预算熔断", cls: "badge-failed" },
  expired: { label: "已过期", cls: "badge-unknown" },
  cancelled: { label: "已取消", cls: "badge-unknown" },
  error: { label: "异常", cls: "badge-failed" },
};

function _notify() {
  for (const fn of _state.listeners) {
    try {
      fn(_state);
    } catch {
      // ignore listener errors
    }
  }
}

function _upsertMonitor(mon) {
  if (!mon || !mon.id) return;
  const idx = _state.monitors.findIndex((m) => m.id === mon.id);
  if (idx >= 0) {
    _state.monitors[idx] = mon;
  } else {
    _state.monitors.unshift(mon);
  }
}

function _removeMonitor(id) {
  _state.monitors = _state.monitors.filter((m) => m.id !== id);
}

export async function refreshMonitors() {
  try {
    const res = await apiFetch("/api/monitors");
    _state.monitors = Array.isArray(res?.monitors) ? res.monitors : [];
    if (res?.config && typeof res.config === "object") {
      _state.config = res.config;
    }
    _state.loaded = true;
    _notify();
  } catch {
    // ignore transient load failure
  }
}

export function subscribeMonitors(listener) {
  _state.listeners.add(listener);
  if (!_state.es) {
    _connectStream();
  }
  if (!_state.loaded) {
    refreshMonitors();
  }
  return () => _state.listeners.delete(listener);
}

function _closeStream() {
  if (_state.reconnectTimer) {
    clearTimeout(_state.reconnectTimer);
    _state.reconnectTimer = null;
  }
  if (_state.es) {
    try {
      _state.es.close();
    } catch {}
    _state.es = null;
  }
}

function _bindLifecycle() {
  if (_state.lifecycleBound) return;
  _state.lifecycleBound = true;
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") {
        if (!_state.hideTimer) {
          _state.hideTimer = setTimeout(() => {
            _state.hideTimer = null;
            if (document.visibilityState === "hidden") {
              _closeStream();
            }
          }, 15000);
        }
      } else {
        if (_state.hideTimer) {
          clearTimeout(_state.hideTimer);
          _state.hideTimer = null;
        }
        if (_state.listeners.size > 0 && !_state.es) {
          _connectStream();
          refreshMonitors();
        }
      }
    });
  }
  if (typeof window !== "undefined") {
    window.addEventListener("pagehide", () => {
      if (_state.hideTimer) {
        clearTimeout(_state.hideTimer);
        _state.hideTimer = null;
      }
      _closeStream();
    });
  }
}

function _connectStream() {
  _bindLifecycle();
  if (_state.es) return;
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
  try {
    const es = new EventSource("/api/monitors/stream");
    _state.es = es;
    es.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === "monitor_snapshot") {
          _state.monitors = Array.isArray(msg.monitors) ? msg.monitors : [];
          _state.loaded = true;
          _notify();
        } else if (msg.type === "monitor_updated" || msg.type === "monitor_triggered") {
          if (msg.action === "deleted" && msg.monitor?.id) {
            _removeMonitor(msg.monitor.id);
          } else if (msg.monitor) {
            _upsertMonitor(msg.monitor);
          }
          _notify();
          if (msg.type === "monitor_triggered" && typeof window !== "undefined" && window.ffaDesktop?.notify) {
            const mon = msg.monitor || {};
            const tgt = mon.target || {};
            const route = tgt.room_id
              ? { view: "chat", roomId: tgt.room_id }
              : (tgt.conv_id ? { view: "chat", convId: tgt.conv_id } : { view: "monitor" });
            window.ffaDesktop.notify({
              kind: "monitor",
              title: `Monitor 触发：${mon.name || mon.task_id || mon.id || "后台监控"}`,
              body: mon.last_reason || msg.reason || "条件已满足，点击查看详情。",
              route,
            }).catch(() => {});
          }
        } else if (msg.type === "monitor_config_updated" && msg.config) {
          _state.config = msg.config;
          _notify();
        }
      } catch {
        // ignore parse errors
      }
    };
    es.onerror = () => {
      try {
        es.close();
      } catch {}
      _state.es = null;
      if (!_state.reconnectTimer) {
        _state.reconnectTimer = setTimeout(() => {
          _state.reconnectTimer = null;
          if (_state.listeners.size > 0) _connectStream();
        }, 4000);
      }
    };
  } catch {
    _state.es = null;
  }
}

export function getAllMonitors() {
  return _state.monitors.slice();
}

export function getMonitorConfig() {
  return { ..._state.config };
}

export function getMonitorsForScope({ roomId = null, chatId = null, convId = null } = {}) {
  return _state.monitors.filter((m) => {
    const t = m.target || {};
    if (roomId) return t.type === "room" && t.room_id === roomId;
    if (chatId || convId) {
      return t.type === "chat" && (t.chat_id === chatId || (convId && t.chat_id === convId));
    }
    return false;
  });
}

export function renderMonitorPillHtml({ roomId = null, chatId = null, convId = null, id = "wb-monitors-btn" } = {}) {
  const list = getMonitorsForScope({ roomId, chatId, convId });
  const activeCount = list.filter((m) => m.status === "active" || m.status === "paused").length;
  const hasAlert = list.some(
    (m) =>
      m.status === "exhausted" ||
      m.status === "error" ||
      (m.status === "active" && ["error", "stalled", "probe_error"].includes(m.runtime?.phase))
  );
  const dotCls = hasAlert ? "mon-dot is-alert" : activeCount > 0 ? "mon-dot is-active" : "";
  const label = activeCount > 0 ? `监控 (${activeCount})` : "监控";
  return `<button id="${esc(id)}" class="btn btn-sm btn-ghost mon-pill-btn ${hasAlert ? "has-alert" : ""}" type="button" title="查看与管理零 Token 后台监控">${dotCls ? `<span class="${dotCls}"></span>` : ""}${esc(label)}</button>`;
}

function _shortTime(iso) {
  if (!iso) return "—";
  const s = String(iso);
  return s.length >= 19 ? s.slice(5, 19).replace("T", " ") : s;
}

function _renderMonitorCard(m, { showScope = false } = {}) {
  const st = STATUS_META[m.status] || { label: m.status, cls: "badge-unknown" };
  const p = m.probe || {};
  const rt = m.runtime || {};
  const pol = m.policy || {};
  const t = m.target || {};
  const isActive = m.status === "active";
  const isPaused = m.status === "paused";
  const isTerminal = !isActive && !isPaused;
  const pLabel = PROBE_LABELS[p.kind] || p.kind || "unknown";
  const phaseAlert = isActive && ["error", "stalled", "probe_error"].includes(rt.phase);

  const scopeTag = showScope
    ? t.type === "room"
      ? `<span class="badge badge-unknown mono">群:${esc(String(t.room_id || "").slice(-6))}${t.member ? ` · ${esc(t.member)}` : ""}</span>`
      : `<span class="badge badge-unknown mono">会话:${esc(String(t.chat_id || "").slice(0, 14))}</span>`
    : t.member
      ? `<span class="badge badge-unknown">${esc(t.member)}</span>`
      : "";

  const hostTag = p.host ? `<span class="badge badge-unknown mono">@${esc(p.host)}</span>` : "";
  const wakesText = `${rt.wakes_used || 0}/${pol.max_wakes || 5} 唤醒`;
  const digestHtml = rt.last_digest
    ? `<details class="mon-digest-box"><summary>最新探针摘要（已探测 ${esc(String(rt.checks_count || 0))} 次 · 上次 ${_shortTime(rt.last_checked_at)}）</summary><pre class="mon-digest-pre">${esc(rt.last_digest)}</pre></details>`
    : `<div class="muted" style="font-size:12px;">已探测 ${esc(String(rt.checks_count || 0))} 次 · 上次 ${_shortTime(rt.last_checked_at)} · 下次 ${_shortTime(rt.next_check_at)}</div>`;

  return `
    <div class="mon-card ${phaseAlert || m.status === "exhausted" ? "is-alert" : ""}" data-mid="${esc(m.id)}">
      <div class="mon-card-head">
        <div class="row" style="gap:6px; flex-wrap:wrap; min-width:0;">
          <strong class="mon-card-title">${esc(m.name || m.id)}</strong>
          <span class="badge ${st.cls}">${esc(st.label)}</span>
          <span class="badge badge-unknown">${esc(pLabel)}</span>
          ${hostTag}
          ${scopeTag}
          <span class="badge badge-unknown mono">${esc(wakesText)}</span>
        </div>
        <div class="row" style="gap:4px; flex-shrink:0;">
          ${!isTerminal ? `<button class="btn btn-xs" data-act="probe" data-mid="${esc(m.id)}" type="button">立即探测</button>` : ""}
          ${isActive ? `<button class="btn btn-xs btn-ghost" data-act="pause" data-mid="${esc(m.id)}" type="button">暂停</button>` : ""}
          ${isPaused ? `<button class="btn btn-xs btn-primary" data-act="resume" data-mid="${esc(m.id)}" type="button">恢复</button>` : ""}
          ${!isTerminal ? `<button class="btn btn-xs btn-ghost" data-act="cancel" data-mid="${esc(m.id)}" type="button">取消</button>` : ""}
          ${isTerminal ? `<button class="btn btn-xs btn-ghost" data-act="delete" data-mid="${esc(m.id)}" type="button">移除</button>` : ""}
        </div>
      </div>
      <div class="mon-card-reason">${esc(rt.last_reason || "等待探测")}</div>
      ${digestHtml}
    </div>
  `;
}

async function _handleCardAction(act, mid, toast) {
  try {
    if (act === "probe") {
      await apiFetch(`/api/monitors/${encodeURIComponent(mid)}/probe`, { method: "POST", body: {} });
      toast?.("已完成一次即时探测", "ok");
    } else if (act === "pause") {
      await apiFetch(`/api/monitors/${encodeURIComponent(mid)}/pause`, { method: "POST", body: {} });
      toast?.("已暂停监控", "ok");
    } else if (act === "resume") {
      await apiFetch(`/api/monitors/${encodeURIComponent(mid)}/resume`, { method: "POST", body: {} });
      toast?.("已恢复监控", "ok");
    } else if (act === "cancel") {
      await apiFetch(`/api/monitors/${encodeURIComponent(mid)}/cancel`, { method: "POST", body: {} });
      toast?.("已取消并撤防监控", "ok");
    } else if (act === "delete") {
      await apiFetch(`/api/monitors/${encodeURIComponent(mid)}`, { method: "DELETE" });
      toast?.("已移除监控记录", "ok");
    }
    await refreshMonitors();
  } catch (err) {
    toast?.(err.message || "操作失败", "err");
  }
}

function _renderCreateFormHtml({ roomId, chatId, members = [], defaultMember = "" } = {}) {
  const memberSel = roomId
    ? `
      <label class="field">
        <span>唤醒成员</span>
        <select id="mon-f-member" class="select">
          ${members.map((m) => `<option value="${esc(m)}" ${m === defaultMember ? "selected" : ""}>${esc(m)}</option>`).join("")}
        </select>
      </label>
    `
    : "";
  return `
    <div id="mon-create-box" class="mon-create-box hidden">
      <div class="row" style="gap:8px; flex-wrap:wrap;">
        <label class="field" style="flex:1; min-width:140px;">
          <span>探针类型</span>
          <select id="mon-f-kind" class="select">
            <option value="process_log">process_log（进程 + 增量日志 + GPU）</option>
            <option value="artifact">artifact（产物文件 / 目录数量）</option>
            <option value="http">http（本地/公网服务探活）</option>
            <option value="timer">timer（定时唤醒）</option>
            ${roomId ? `<option value="room_watchdog">room_watchdog（作战群自巡检）</option>` : ""}
            <option value="command">command（受限只读命令）</option>
          </select>
        </label>
        <label class="field" style="flex:1; min-width:160px;">
          <span>名称</span>
          <input id="mon-f-name" class="input" type="text" placeholder="如：LoRA-FT 压测 GPU 6" />
        </label>
        ${memberSel}
      </div>

      <div id="mon-kind-fields" class="stack" style="margin-top:8px;"></div>

      <div class="row" style="gap:8px; flex-wrap:wrap; margin-top:8px;">
        <label class="field" style="width:120px;">
          <span>最大唤醒</span>
          <input id="mon-f-maxwakes" class="input mono" type="number" min="1" max="20" value="5" />
        </label>
        <label class="field" style="width:140px;">
          <span>固定间隔(秒,可空)</span>
          <input id="mon-f-interval" class="input mono" type="number" min="10" max="3600" placeholder="自适应" />
        </label>
        <label class="field" style="flex:1; min-width:180px;">
          <span>覆盖 Webhook（可选）</span>
          <input id="mon-f-webhook" class="input mono" type="text" placeholder="留空使用全局默认" />
        </label>
      </div>
      <div class="row" style="justify-content:flex-end; gap:6px; margin-top:10px;">
        <button id="mon-f-cancel" class="btn btn-sm btn-ghost" type="button">取消</button>
        <button id="mon-f-submit" class="btn btn-sm btn-primary" type="button">创建监控</button>
      </div>
    </div>
  `;
}

function _renderKindFields(kind) {
  if (kind === "process_log") {
    return `
      <div class="row" style="gap:8px; flex-wrap:wrap;">
        <label class="field" style="width:120px;"><span>远端 Host（可空）</span><input id="mon-p-host" class="input mono" type="text" placeholder="955" /></label>
        <label class="field" style="width:120px;"><span>PID（可空）</span><input id="mon-p-pid" class="input mono" type="number" placeholder="12345" /></label>
        <label class="field" style="width:110px;"><span>GPUs（可空）</span><input id="mon-p-gpus" class="input mono" type="text" placeholder="6,7" /></label>
        <label class="field" style="flex:1; min-width:220px;"><span>日志路径</span><input id="mon-p-log" class="input mono" type="text" placeholder="/path/to/probe.log" /></label>
      </div>
    `;
  }
  if (kind === "artifact") {
    return `
      <div class="row" style="gap:8px; flex-wrap:wrap;">
        <label class="field" style="width:120px;"><span>远端 Host（可空）</span><input id="mon-p-host" class="input mono" type="text" placeholder="955" /></label>
        <label class="field" style="flex:1; min-width:200px;"><span>单文件路径（与目录二选一）</span><input id="mon-p-path" class="input mono" type="text" placeholder="/path/to/result.json" /></label>
        <label class="field" style="flex:1; min-width:180px;"><span>目录路径</span><input id="mon-p-dir" class="input mono" type="text" placeholder="/path/to/results" /></label>
        <label class="field" style="width:110px;"><span>Glob</span><input id="mon-p-glob" class="input mono" type="text" value="*.json" /></label>
        <label class="field" style="width:90px;"><span>期望数</span><input id="mon-p-mincount" class="input mono" type="number" min="1" value="1" /></label>
      </div>
    `;
  }
  if (kind === "http") {
    return `
      <div class="row" style="gap:8px; flex-wrap:wrap;">
        <label class="field" style="flex:2; min-width:240px;"><span>URL</span><input id="mon-p-url" class="input mono" type="text" placeholder="https://hub.linrken.top/_portal/api/health" /></label>
        <label class="field" style="width:110px;"><span>期望状态码</span><input id="mon-p-status" class="input mono" type="text" value="200" /></label>
        <label class="field" style="flex:1; min-width:140px;"><span>期望文本（可空）</span><input id="mon-p-expect" class="input mono" type="text" placeholder="ok" /></label>
      </div>
    `;
  }
  if (kind === "timer") {
    return `
      <div class="row" style="gap:8px; flex-wrap:wrap;">
        <label class="field" style="width:140px;"><span>延迟秒数</span><input id="mon-p-delay" class="input mono" type="number" min="10" value="300" /></label>
        <label class="field" style="flex:1; min-width:220px;"><span>唤醒提示</span><input id="mon-p-prompt" class="input" type="text" placeholder="检查实验状态并汇总下一步" /></label>
        <label class="row" style="gap:6px; align-items:center; margin-top:18px;"><input id="mon-p-repeat" type="checkbox" /><span>周期重复</span></label>
      </div>
    `;
  }
  if (kind === "room_watchdog") {
    return `
      <div class="row" style="gap:8px; flex-wrap:wrap;">
        <label class="field" style="width:180px;"><span>成员卡死阈值(秒)</span><input id="mon-p-stall" class="input mono" type="number" min="60" value="600" /></label>
        <label class="field" style="width:180px;"><span>待决策超时(秒)</span><input id="mon-p-wait" class="input mono" type="number" min="120" value="1800" /></label>
      </div>
    `;
  }
  return `
    <div class="row" style="gap:8px; flex-wrap:wrap;">
      <label class="field" style="width:120px;"><span>远端 Host（可空）</span><input id="mon-p-host" class="input mono" type="text" placeholder="955" /></label>
      <label class="field" style="flex:1; min-width:260px;"><span>只读命令（rc: 0=等 / 10=完赛 / 20=告警）</span><input id="mon-p-cmd" class="input mono" type="text" placeholder="test -f /tmp/done && exit 10 || exit 0" /></label>
    </div>
  `;
}

function _bindCreateForm(rootEl, { roomId, chatId, toast, onCreated }) {
  const box = rootEl.querySelector("#mon-create-box");
  const kindSel = rootEl.querySelector("#mon-f-kind");
  const fieldsWrap = rootEl.querySelector("#mon-kind-fields");
  if (!box || !kindSel || !fieldsWrap) return;

  const syncFields = () => {
    fieldsWrap.innerHTML = _renderKindFields(kindSel.value);
  };
  kindSel.onchange = syncFields;
  syncFields();

  rootEl.querySelector("#mon-f-cancel")?.addEventListener("click", () => box.classList.add("hidden"));
  rootEl.querySelector("#mon-f-submit")?.addEventListener("click", async () => {
    const kind = kindSel.value;
    const probe = { kind };
    const gv = (id) => (rootEl.querySelector(id)?.value || "").trim();
    if (kind === "process_log") {
      if (gv("#mon-p-host")) probe.host = gv("#mon-p-host");
      if (gv("#mon-p-pid")) probe.pid = Number(gv("#mon-p-pid"));
      if (gv("#mon-p-gpus")) probe.gpus = gv("#mon-p-gpus");
      if (gv("#mon-p-log")) probe.log_path = gv("#mon-p-log");
    } else if (kind === "artifact") {
      if (gv("#mon-p-host")) probe.host = gv("#mon-p-host");
      if (gv("#mon-p-path")) probe.path = gv("#mon-p-path");
      if (gv("#mon-p-dir")) probe.dir = gv("#mon-p-dir");
      if (gv("#mon-p-glob")) probe.glob = gv("#mon-p-glob");
      probe.min_count = Number(gv("#mon-p-mincount") || 1);
    } else if (kind === "http") {
      probe.url = gv("#mon-p-url");
      probe.expect_status = gv("#mon-p-status").split(",").map((s) => Number(s.trim())).filter(Boolean);
      if (gv("#mon-p-expect")) probe.expect_text = gv("#mon-p-expect");
    } else if (kind === "timer") {
      probe.delay_sec = Number(gv("#mon-p-delay") || 300);
      probe.prompt = gv("#mon-p-prompt");
      probe.repeat = Boolean(rootEl.querySelector("#mon-p-repeat")?.checked);
    } else if (kind === "room_watchdog") {
      probe.room_id = roomId;
      probe.member_stall_sec = Number(gv("#mon-p-stall") || 600);
      probe.waiting_user_sec = Number(gv("#mon-p-wait") || 1800);
    } else if (kind === "command") {
      if (gv("#mon-p-host")) probe.host = gv("#mon-p-host");
      probe.command = gv("#mon-p-cmd");
    }

    const target = roomId
      ? { type: "room", room_id: roomId, member: gv("#mon-f-member") || null }
      : { type: "chat", chat_id: chatId };

    const schedule = gv("#mon-f-interval")
      ? { mode: "fixed", interval_sec: Number(gv("#mon-f-interval")) }
      : { mode: "adaptive" };

    const policy = { max_wakes: Number(gv("#mon-f-maxwakes") || 5) };
    if (gv("#mon-f-webhook")) policy.webhook_url = gv("#mon-f-webhook");

    try {
      await apiFetch("/api/monitors", {
        method: "POST",
        body: { name: gv("#mon-f-name"), target, probe, schedule, policy },
      });
      toast?.("监控已创建", "ok");
      box.classList.add("hidden");
      await refreshMonitors();
      onCreated?.();
    } catch (err) {
      toast?.(err.message || "创建监控失败", "err");
    }
  });
}

export function openMonitorsDrawer({ roomId = null, chatId = null, convId = null, title = "", members = [], defaultMember = "", toast = null } = {}) {
  document.querySelectorAll(".ffa-mon-overlay").forEach((el) => el.remove());
  const overlay = document.createElement("div");
  overlay.className = "modal-backdrop ffa-mon-overlay";
  overlay.innerHTML = `
    <div class="modal-card mon-drawer-card">
      <div class="modal-header">
        <div>
          <h3>零 Token 后台监控 · ${esc(title || roomId || chatId || "当前会话")}</h3>
          <div class="muted" style="font-size:12px;">健康探测 0 Token，仅边缘触发完赛/异常时按预算唤醒 Agent</div>
        </div>
        <div class="row" style="gap:6px;">
          <button id="mon-btn-new" class="btn btn-sm btn-primary" type="button">+ 新建监控</button>
          <button id="mon-btn-close" class="btn btn-sm btn-ghost" type="button">关闭</button>
        </div>
      </div>
      <div class="modal-body stack" style="max-height:72vh; overflow-y:auto;">
        ${_renderCreateFormHtml({ roomId, chatId: chatId || convId, members, defaultMember })}
        <div id="mon-drawer-list" class="stack"></div>
      </div>
    </div>
  `;
  document.body.appendChild(overlay);

  const renderList = () => {
    const listEl = overlay.querySelector("#mon-drawer-list");
    if (!listEl) return;
    const items = getMonitorsForScope({ roomId, chatId, convId });
    if (!items.length) {
      listEl.innerHTML = `<div class="muted" style="padding:18px 0; text-align:center;">当前会话暂无监控项。你可以点击「+ 新建监控」，或直接在对话中输入 <code>/watch</code> 让 Agent 帮你挂起监控。</div>`;
      return;
    }
    listEl.innerHTML = items.map((m) => _renderMonitorCard(m, { showScope: false })).join("");
    listEl.querySelectorAll("button[data-act]").forEach((btn) => {
      btn.onclick = () => _handleCardAction(btn.dataset.act, btn.dataset.mid, toast);
    });
  };

  _bindCreateForm(overlay, { roomId, chatId: chatId || convId, toast, onCreated: renderList });
  overlay.querySelector("#mon-btn-new").onclick = () => {
    overlay.querySelector("#mon-create-box")?.classList.toggle("hidden");
  };

  const unsub = subscribeMonitors(renderList);
  const close = () => {
    unsub();
    overlay.remove();
  };
  overlay.querySelector("#mon-btn-close").onclick = close;
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) close();
  });

  refreshMonitors().then(renderList);
}

export function mountGlobalMonitorsPanel(mountEl, { toast = null } = {}) {
  if (!mountEl) return () => {};
  let filter = "active";

  const render = () => {
    const all = getAllMonitors();
    const cfg = getMonitorConfig();
    const activeCount = all.filter((m) => m.status === "active" || m.status === "paused").length;
    const alertCount = all.filter(
      (m) => m.status === "exhausted" || m.status === "error" || (m.status === "active" && ["error", "stalled", "probe_error"].includes(m.runtime?.phase))
    ).length;

    const filtered = all.filter((m) => {
      if (filter === "active") return m.status === "active" || m.status === "paused";
      if (filter === "alert") return m.status === "exhausted" || m.status === "error" || (m.status === "active" && ["error", "stalled", "probe_error"].includes(m.runtime?.phase));
      if (filter === "done") return ["completed", "cancelled", "expired"].includes(m.status);
      return true;
    });

    mountEl.innerHTML = `
      <div class="panel" style="margin-bottom:14px;">
        <div class="panel-header">
          <div class="row" style="gap:8px; align-items:center;">
            <h2>后台监控总览 (Monitors)</h2>
            <span class="badge ${activeCount ? "badge-running" : "badge-unknown"}">活跃 ${activeCount}</span>
            ${alertCount ? `<span class="badge badge-failed">告警/熔断 ${alertCount}</span>` : ""}
          </div>
          <div class="row" style="gap:6px; flex-wrap:wrap;">
            <button class="btn btn-xs ${filter === "active" ? "btn-primary" : "btn-ghost"}" data-mfilter="active" type="button">活跃 (${activeCount})</button>
            <button class="btn btn-xs ${filter === "alert" ? "btn-primary" : "btn-ghost"}" data-mfilter="alert" type="button">告警 (${alertCount})</button>
            <button class="btn btn-xs ${filter === "done" ? "btn-primary" : "btn-ghost"}" data-mfilter="done" type="button">历史</button>
            <button class="btn btn-xs ${filter === "all" ? "btn-primary" : "btn-ghost"}" data-mfilter="all" type="button">全部 (${all.length})</button>
            <button id="mon-g-webhook-toggle" class="btn btn-xs btn-ghost" type="button">Webhook 设置</button>
            <button id="mon-g-refresh" class="btn btn-xs" type="button">刷新</button>
          </div>
        </div>
        <div class="panel-body stack">
          <div id="mon-g-webhook-box" class="mon-create-box hidden">
            <div class="row" style="gap:8px; align-items:flex-end; flex-wrap:wrap;">
              <label class="field" style="flex:1; min-width:260px;">
                <span>全局默认 Webhook URL（支持飞书 / 企业微信 / Bark / 通用 JSON）</span>
                <input id="mon-g-webhook-url" class="input mono" type="text" value="${esc(cfg.default_webhook_url || "")}" placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..." />
              </label>
              <label class="row" style="gap:6px; align-items:center; padding-bottom:6px;">
                <input id="mon-g-webhook-en" type="checkbox" ${cfg.webhook_enabled !== false ? "checked" : ""} />
                <span>启用推送</span>
              </label>
              <button id="mon-g-webhook-save" class="btn btn-sm btn-primary" type="button">保存 Webhook</button>
            </div>
          </div>
          <div id="mon-g-list" class="stack">
            ${filtered.length ? filtered.map((m) => _renderMonitorCard(m, { showScope: true })).join("") : `<div class="muted" style="font-size:13px;">当前筛选下暂无后台监控项。</div>`}
          </div>
        </div>
      </div>
    `;

    mountEl.querySelectorAll("button[data-mfilter]").forEach((b) => {
      b.onclick = () => {
        filter = b.dataset.mfilter;
        render();
      };
    });
    mountEl.querySelector("#mon-g-refresh").onclick = () => refreshMonitors();
    mountEl.querySelector("#mon-g-webhook-toggle").onclick = () => {
      mountEl.querySelector("#mon-g-webhook-box")?.classList.toggle("hidden");
    };
    mountEl.querySelector("#mon-g-webhook-save").onclick = async () => {
      try {
        const url = (mountEl.querySelector("#mon-g-webhook-url")?.value || "").trim();
        const enabled = Boolean(mountEl.querySelector("#mon-g-webhook-en")?.checked);
        await apiFetch("/api/monitors/config", {
          method: "PATCH",
          body: { default_webhook_url: url, webhook_enabled: enabled },
        });
        toast?.("全局 Webhook 配置已保存", "ok");
        await refreshMonitors();
      } catch (err) {
        toast?.(err.message || "保存失败", "err");
      }
    };
    mountEl.querySelectorAll("button[data-act]").forEach((btn) => {
      btn.onclick = () => _handleCardAction(btn.dataset.act, btn.dataset.mid, toast);
    });
  };

  const unsub = subscribeMonitors(render);
  render();
  return unsub;
}
