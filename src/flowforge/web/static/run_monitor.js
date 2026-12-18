import { apiFetch, connectRunStream, esc, harnessBadgeHtml, readModelEffortSelection, syncModelEffortSelects } from "./api.js";
import { mountGlobalMonitorsPanel } from "./monitors_ui.js";

function statusBadge(status, active) {
  const label = active && status !== "running" ? `${status} (active)` : status;
  return `<span class="badge badge-${esc(status || "pending")}">${esc(label || "pending")}</span>`;
}

export function createRunMonitor(container, ctx) {
  const MONITOR_STATE_KEY = "ffa.monitor.selection_v1";

  function readMonitorSavedState() {
    try {
      const raw = localStorage.getItem(MONITOR_STATE_KEY);
      const obj = raw ? JSON.parse(raw) : null;
      return obj && typeof obj === "object" ? obj : {};
    } catch {
      return {};
    }
  }

  function saveMonitorState() {
    try {
      localStorage.setItem(
        MONITOR_STATE_KEY,
        JSON.stringify({
          runId: state.selectedRunId || null,
          evidenceTab: state.evidenceTab || "stream",
        })
      );
    } catch {
      // ignore storage errors
    }
  }

  const savedMonitor = readMonitorSavedState();

  const state = {
    runs: [],
    filterProject: "",
    filterStatus: "",
    selectedRunId: null,
    detail: null,
    inspectData: null,
    turnsData: null,
    evidenceTab: ["stream", "inspect", "turns"].includes(savedMonitor.evidenceTab) ? savedMonitor.evidenceTab : "stream",
    streamLines: [],
    closeStream: null,
    editingPlan: false,
    editDraft: null,
    editBreakpoints: new Set(),
    tuiCmdByConv: new Map(),
    unsubMonitors: null,
  };

  function appendStreamLine(ev) {
    const t = ev.type || "event";
    if (t === "snapshot") return;
    let line = "";
    let isWarn = false;
    if (t === "unit_start") {
      line = `[UNIT #${ev.unit_id}] 开始 (${ev.mode}): ${ev.caption || ""}`;
    } else if (t === "stream_event") {
      const p = ev.payload || {};
      if (p.event === "step_update") {
        const su = p.step_update || {};
        if (su.step_type === "agent_response" && su.text_delta) {
          line = su.text_delta;
        } else if (su.step_type === "tool") {
          const err = su.tool_info && su.tool_info.error ? ` ERROR=${JSON.stringify(su.tool_info.error)}` : "";
          line = `[TOOL #${su.step_index} ${su.state}] ${su.tool_name || ""}${err}`;
        }
      } else if (p.event === "timeout_warning") {
        isWarn = true;
        line = `[WARNING] ${p.message || "执行耗时较长，进程仍在继续运行"}`;
        ctx.toast(line, "warn");
      } else if (p.event === "result") {
        const r = p.result || {};
        const denied = r.denied_actions && r.denied_actions.length ? ` DENIED=${JSON.stringify(r.denied_actions)}` : "";
        line = `[RESULT] status=${r.status} reason=${r.finished_reason || "-"}${denied}`;
      }
    } else if (t === "script_output") {
      line = `[${ev.stream}] ${ev.text || ""}`;
    } else if (t === "unit_end") {
      line = `[UNIT #${ev.unit_id}] 结束 outcome=${ev.outcome} status=${ev.status}`;
    } else if (t === "pause") {
      line = `[PAUSED] unit=#${ev.unit_id} reason=${ev.reason}`;
    } else if (t === "run_completed") {
      line = `[COMPLETED] 所有单元已完成`;
    } else if (t === "harness_switched") {
      line = `[HARNESS] 引擎已切换：${ev.old_harness || "?"} -> ${ev.new_harness || "?"} (session=${ev.new_conversation_id || "-"})`;
    } else {
      line = `[${t}] ${JSON.stringify(ev)}`;
    }
    if (!line) return;
    state.streamLines.push({ type: t, text: line, isWarn, raw: ev });
    const box = container.querySelector("#sse-stream-box");
    if (box) {
      const div = document.createElement("div");
      div.className = isWarn ? "stream-line stream-warn" : "stream-line";
      div.textContent = line;
      box.appendChild(div);
      box.scrollTop = box.scrollHeight;
    }
  }

  function reconnectStream(runId) {
    if (state.closeStream) {
      state.closeStream();
      state.closeStream = null;
    }
    state.streamLines = [];
    state.closeStream = connectRunStream(runId, {
      onEvent(ev) {
        appendStreamLine(ev);
        if (["unit_end", "pause", "harness_switched", "run_completed", "run_aborted", "worker_done"].includes(ev.type)) {
          refreshSelected(true);
          loadRunsList();
        }
      },
    });
  }

  async function loadRunsList({ preferredRunId = null } = {}) {
    const qs = new URLSearchParams();
    if (state.filterProject.trim()) qs.set("project", state.filterProject.trim());
    if (state.filterStatus) qs.set("status", state.filterStatus);
    const data = await apiFetch(`/api/runs?${qs.toString()}`);
    state.runs = data.items || [];
    if (!state.selectedRunId && state.runs.length) {
      const matched = preferredRunId
        ? state.runs.find((r) => r.run_id === preferredRunId)
        : null;
      await selectRun((matched || state.runs[0]).run_id);
      return;
    }
    renderRunsSidebar();
  }

  async function refreshSelected(includeInspect = false) {
    if (!state.selectedRunId) return;
    const rid = state.selectedRunId;
    const detail = await apiFetch(`/api/runs/${encodeURIComponent(rid)}`);
    state.detail = detail;
    if (includeInspect || state.evidenceTab === "inspect") {
      state.inspectData = await apiFetch(`/api/runs/${encodeURIComponent(rid)}/inspect`);
    }
    if (state.evidenceTab === "turns") {
      state.turnsData = await apiFetch(`/api/runs/${encodeURIComponent(rid)}/turns`);
    }
    renderMain();
  }

  async function selectRun(runId) {
    state.selectedRunId = runId;
    saveMonitorState();
    state.editingPlan = false;
    state.inspectData = null;
    state.turnsData = null;
    reconnectStream(runId);
    await refreshSelected(true);
    renderRunsSidebar();
  }

  function renderRunsSidebar() {
    const el = container.querySelector("#runs-sidebar-list");
    if (!el) return;
    if (!state.runs.length) {
      el.innerHTML = `<p class="muted">暂无 Run 记录，请先从「计划编排」启动。</p>`;
      return;
    }
    el.innerHTML = state.runs
      .map((r) => `
        <div class="list-item ${r.run_id === state.selectedRunId ? "active" : ""}" data-rid="${esc(r.run_id)}">
          <div style="min-width:0; flex:1;">
            <div class="mono" style="font-size:12px; overflow:hidden; text-overflow:ellipsis;">${esc(r.run_id)}</div>
            <div class="muted" style="overflow:hidden; text-overflow:ellipsis;">${esc(r.project_root)}</div>
          </div>
          <div class="row" style="gap:4px; align-items:center;">
            ${harnessBadgeHtml(r.harness || "agy")}
            ${statusBadge(r.status, r.is_active)}
          </div>
        </div>
      `)
      .join("");
    el.querySelectorAll(".list-item").forEach((item) => {
      item.onclick = () => selectRun(item.dataset.rid).catch((err) => ctx.toast(err.message, "err"));
    });
  }

  function renderEditPlanBox(detail) {
    const box = container.querySelector("#edit-snapshot-box");
    if (!box) return;
    if (!state.editingPlan || !state.editDraft) {
      box.innerHTML = "";
      return;
    }
    const lockedCount = detail.locked_count || 0;
    const units = state.editDraft.units || [];

    box.innerHTML = `
      <div class="panel" style="margin-top:12px;">
        <div class="panel-header">
          <div>
            <h3>编辑后续未执行单元与断点（前 ${lockedCount} 个已锁定只读）</h3>
            <p class="muted">保存仅更新该 run 的 plan_snapshot.json 并在 events.jsonl 留痕，不会修改源计划文件。</p>
          </div>
          <div class="row">
            <button id="btn-add-tail-unit" class="btn btn-sm" type="button">+ 追加后续单元</button>
            <button id="btn-save-snapshot" class="btn btn-sm btn-primary" type="button">保存到当前 Run</button>
            <button id="btn-cancel-snapshot" class="btn btn-sm btn-ghost" type="button">收起</button>
          </div>
        </div>
        <div class="panel-body stack">
          ${units.map((u, idx) => {
            const locked = idx < lockedCount;
            const isPrompt = u.prompt !== null && u.prompt !== undefined;
            const bp = state.editBreakpoints.has(u.id);
            return `
              <div class="unit-card ${locked ? "locked" : ""}">
                <div class="row" style="justify-content:space-between;">
                  <div class="row">
                    <span class="mono">#${esc(u.id)}</span>
                    <span class="badge ${isPrompt ? "badge-prompt" : "badge-script"}">${isPrompt ? "prompt" : "script"}</span>
                    ${locked ? `<span class="badge badge-completed">已执行锁定</span>` : `<span class="badge badge-paused">未执行可编辑</span>`}
                  </div>
                  <label class="row" style="font-size:12px;">
                    <input type="checkbox" class="edit-bp" data-uid="${esc(u.id)}" ${bp ? "checked" : ""} /> 断点
                  </label>
                </div>
                ${locked ? `
                  <div style="margin-top:6px;">${esc(u.caption)}</div>
                  <div class="muted mono" style="margin-top:4px;">${esc(u.script || u.prompt)}</div>
                ` : `
                  <div class="stack" style="margin-top:8px;">
                    <div class="row">
                      <label class="field-label" style="width:90px;">id
                        <input class="input mono ed-id" data-idx="${idx}" type="number" value="${esc(u.id)}" />
                      </label>
                      <label class="field-label" style="flex:1;">caption
                        <input class="input ed-cap" data-idx="${idx}" type="text" value="${esc(u.caption || "")}" />
                      </label>
                      <label class="field-label" style="width:120px;">类型
                        <select class="select ed-kind" data-idx="${idx}">
                          <option value="prompt" ${isPrompt ? "selected" : ""}>prompt</option>
                          <option value="script" ${!isPrompt ? "selected" : ""}>script</option>
                        </select>
                      </label>
                    </div>
                    <textarea class="textarea ed-body" data-idx="${idx}" style="min-height:80px;">${esc(isPrompt ? (u.prompt || "") : (u.script || ""))}</textarea>
                    <div class="row" style="justify-content:flex-end;">
                      <button class="btn btn-sm btn-danger ed-del" data-idx="${idx}" type="button">删除该后续单元</button>
                    </div>
                  </div>
                `}
              </div>
            `;
          }).join("")}
        </div>
      </div>
    `;

    box.querySelectorAll(".edit-bp").forEach((cb) => {
      cb.onchange = () => {
        const uid = Number(cb.dataset.uid);
        if (cb.checked) state.editBreakpoints.add(uid);
        else state.editBreakpoints.delete(uid);
      };
    });
    box.querySelectorAll(".ed-id").forEach((el) => {
      el.onchange = () => {
        const idx = Number(el.dataset.idx);
        const oldId = units[idx].id;
        const n = Number(el.value);
        if (Number.isInteger(n)) {
          units[idx].id = n;
          if (state.editBreakpoints.has(oldId)) {
            state.editBreakpoints.delete(oldId);
            state.editBreakpoints.add(n);
          }
        }
      };
    });
    box.querySelectorAll(".ed-cap").forEach((el) => {
      el.oninput = () => { units[Number(el.dataset.idx)].caption = el.value; };
    });
    box.querySelectorAll(".ed-kind").forEach((el) => {
      el.onchange = () => {
        const u = units[Number(el.dataset.idx)];
        if (el.value === "prompt") { u.prompt = u.script || "请继续..."; u.script = null; }
        else { u.script = u.prompt || "echo ok"; u.prompt = null; }
        renderEditPlanBox(detail);
      };
    });
    box.querySelectorAll(".ed-body").forEach((el) => {
      el.oninput = () => {
        const u = units[Number(el.dataset.idx)];
        if (u.prompt !== null && u.prompt !== undefined) u.prompt = el.value;
        else u.script = el.value;
      };
    });
    box.querySelectorAll(".ed-del").forEach((b) => {
      b.onclick = () => {
        const idx = Number(b.dataset.idx);
        const [rm] = units.splice(idx, 1);
        state.editBreakpoints.delete(rm.id);
        renderEditPlanBox(detail);
      };
    });
    box.querySelector("#btn-add-tail-unit").onclick = () => {
      const maxId = Math.max(0, ...units.map((x) => Number(x.id) || 0));
      units.push({
        id: maxId + 1,
        scope: null,
        source_branch: null,
        target_branch: null,
        caption: `新增后续单元 ${maxId + 1}`,
        prompt: "请说明任务...",
        script: null,
        note: null,
      });
      renderEditPlanBox(detail);
    };
    box.querySelector("#btn-cancel-snapshot").onclick = () => {
      state.editingPlan = false;
      renderEditPlanBox(detail);
    };
    box.querySelector("#btn-save-snapshot").onclick = async () => {
      try {
        await apiFetch(`/api/runs/${encodeURIComponent(detail.run_id)}/plan`, {
          method: "PUT",
          body: { raw: state.editDraft, breakpoints: Array.from(state.editBreakpoints) },
        });
        state.editingPlan = false;
        ctx.toast("已保存后续计划修改并留痕", "ok");
        await refreshSelected(true);
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };
  }

  function renderEvidence(detail) {
    const el = container.querySelector("#evidence-body");
    if (!el) return;
    if (state.evidenceTab === "stream") {
      const insp = state.inspectData;
      const rec = insp && insp.received;
      const softDenyBanner = rec && rec.permission_denied_detected
        ? `<div class="alert alert-err" style="margin-bottom:8px;">检测到 headless soft-deny：${esc(JSON.stringify(rec.permission_denials))}</div>`
        : "";
      el.innerHTML = `
        ${softDenyBanner}
        <div id="sse-stream-box" class="stream-box">${
          state.streamLines.map((l) => `<div class="${l.isWarn ? "stream-line stream-warn" : "stream-line"}">${esc(l.text)}</div>`).join("") ||
          `<span class="muted">等待 SSE 实时事件流...</span>`
        }</div>
      `;
      const box = el.querySelector("#sse-stream-box");
      if (box) box.scrollTop = box.scrollHeight;
      return;
    }

    if (state.evidenceTab === "inspect") {
      const r = state.inspectData;
      if (!r) {
        el.innerHTML = `<p class="muted">正在加载检查材料...</p>`;
        return;
      }
      const unit = r.unit;
      const ex = r.executed;
      const rec = r.received;
      const real = r.reality || {};
      el.innerHTML = `
        <div class="stack">
          <div class="row" style="justify-content:space-between;">
            <strong>检查材料（只读，不会自动放行）</strong>
            <button id="btn-refresh-inspect" class="btn btn-sm" type="button">刷新实时仓库快照</button>
          </div>
          ${unit ? `<div class="alert alert-ok">本步目标：#${esc(unit.id)} · ${esc(unit.caption)} | harness=${esc(ex?.harness || r.harness || "agy")} | scope=${esc(unit.scope)} | ${esc(unit.source_branch)} → ${esc(unit.target_branch)}</div>` : `<p class="muted">尚无已执行单元</p>`}
          ${ex ? `<div><div class="muted">实际执行 (${esc(ex.mode)}${ex.harness ? ` · ${esc(ex.harness)}` : ""}${ex.model ? ` · ${esc(ex.model)}` : ""})：</div><pre class="code-block">${esc(ex.script || ex.prompt)}</pre></div>` : ""}
          ${rec ? `
            <div>
              <div class="muted">收到结果：outcome=${esc(rec.outcome)} | rc=${esc(rec.returncode)} | result_status=${esc(rec.result_status)} | soft_deny=${esc(rec.permission_denied_detected)}</div>
              ${rec.error ? `<div class="alert alert-err" style="margin-top:6px;">${esc(rec.error)}</div>` : ""}
              <pre class="code-block" style="margin-top:6px;">${esc(rec.response_text || rec.stdout || rec.stderr || "(无文本输出)")}</pre>
            </div>` : ""}
          <div>
            <div class="muted">目标仓库当前现实快照：</div>
            <pre class="code-block">${esc(JSON.stringify(real.current, null, 2))}</pre>
          </div>
          <div>
            <div class="muted">放行后下一单元预览：</div>
            <pre class="code-block">${esc(r.next_unit_on_resume ? JSON.stringify(r.next_unit_on_resume, null, 2) : "<计划已到末尾>")}</pre>
          </div>
        </div>
      `;
      el.querySelector("#btn-refresh-inspect").onclick = () => refreshSelected(true);
      return;
    }

    // turns tab
    const td = state.turnsData;
    if (!td) {
      el.innerHTML = `<p class="muted">正在加载双源对话历史...</p>`;
      return;
    }
    el.innerHTML = `
      <div class="stack">
        <div class="row" style="justify-content:space-between;">
          <span class="muted mono">conversation_id: ${esc(td.conversation_id)}</span>
          <button id="btn-refresh-turns" class="btn btn-sm" type="button">刷新（同步 TUI 新轮次）</button>
        </div>
        ${td.error ? `<div class="alert alert-warn">${esc(td.error)}</div>` : ""}
        ${(td.items || []).map((t) => {
          const inp = (t.inputs || []).map((i) => i.text).join("\n");
          const outs = (t.outputs || []).filter((o) => o.text || (o.tool_calls && o.tool_calls.length)).map((o) => o.text || `[tool_calls: ${o.tool_calls.map((c) => c.name).join(", ")}]`).join("\n");
          return `
            <div class="unit-card">
              <div class="row" style="justify-content:space-between;">
                <div class="row">
                  <span class="mono">Turn #${esc(t.turn_index)}</span>
                  ${harnessBadgeHtml(t.origin_harness || t.source || "unknown")}
                  <span class="badge badge-pending">${esc(t.status)}</span>
                </div>
                <span class="muted mono">steps: [${esc((t.step_indices || []).join(", "))}]</span>
              </div>
              <div style="margin-top:6px;"><strong>输入：</strong>${esc(inp)}</div>
              <pre class="code-block" style="margin-top:6px;">${esc(outs || "(无回复)")}</pre>
            </div>
          `;
        }).join("") || `<p class="muted">暂无轮次记录</p>`}
      </div>
    `;
    el.querySelector("#btn-refresh-turns").onclick = () => refreshSelected(false);
  }

  function renderMain() {
    const mainEl = container.querySelector("#run-main-pane");
    if (!mainEl) return;
    const d = state.detail;
    if (!d) {
      mainEl.innerHTML = `<div class="panel"><div class="panel-body"><p class="muted">请从左侧选择一个 Run 查看监控与断点控制。</p></div></div>`;
      return;
    }
    const st = d.state;
    const meta = d.meta;
    const units = (d.plan_snapshot && d.plan_snapshot.units) || [];
    const bps = new Set(st.breakpoints || []);
    const lockedCount = d.locked_count || 0;
    const active = Boolean(d.is_active || st.status === "running");
    const stoppedEditable = ["pending", "paused", "failed", "interrupted"].includes(st.status) && !active;
    const curHarness = String(meta.harness || "agy").trim().toLowerCase();
    const raEnabled = Boolean(ctx.meta?.ra?.enabled);
    const harnesses = Array.isArray(ctx.meta?.ra?.harnesses) && ctx.meta.ra.harnesses.length
      ? ctx.meta.ra.harnesses
      : ["agy"];
    const fallbackTuiCmd = `cd ${meta.project_root} && ${curHarness} --conversation ${meta.conversation_id}`;
    const cachedTuiCmd = state.tuiCmdByConv.get(meta.conversation_id) || fallbackTuiCmd;

    mainEl.innerHTML = `
      <div class="stack">
        <div class="panel">
          <div class="panel-header">
            <div class="row">
              <h2 class="mono">${esc(d.run_id)}</h2>
              ${harnessBadgeHtml(curHarness)}
              ${statusBadge(st.status, d.is_active)}
            </div>
            <div class="row">
              <button id="btn-copy-tui" class="btn btn-sm" type="button">复制进原生 TUI 命令</button>
              <button id="btn-refresh-run" class="btn btn-sm" type="button">刷新</button>
            </div>
          </div>
          <div class="panel-body stack">
            <div class="muted mono row" style="gap:6px;">项目：${esc(meta.project_root)} | ${harnessBadgeHtml(curHarness)} | 会话：${esc(meta.conversation_id)}</div>
            <div class="muted mono">TUI 命令：<span id="run-tui-cmd-text">${esc(cachedTuiCmd)}</span></div>

            <div class="row">
              ${active ? `
                <button id="btn-soft-pause" class="btn btn-warn" type="button">软暂停 (本步完成后停)</button>
                <button id="btn-interrupt" class="btn btn-danger" type="button">立即中断 (SIGINT)</button>
              ` : ""}
              ${stoppedEditable ? `
                <button id="btn-toggle-edit-plan" class="btn" type="button">${state.editingPlan ? "收起后续编辑" : "编辑后续未执行单元与断点"}</button>
                <button id="btn-abort-run" class="btn btn-danger" type="button">中止 (abort)</button>
              ` : ""}
            </div>

            ${stoppedEditable ? `
              <div class="panel run-resume-card">
                <div class="panel-body stack">
                  ${st.needs_state_confirmation ? `
                    <div class="alert alert-err">
                      上次单元发生故障或中断，恢复前必须先核对目标仓库现实状态并勾选确认：
                      <label class="row" style="margin-top:6px;">
                        <input id="cb-confirm-state" type="checkbox" />
                        <span>我已核对目标仓库现实状态，确认继续放行</span>
                      </label>
                    </div>
                  ` : ""}
                  <div class="row" style="flex-wrap:wrap; gap:8px;">
                    ${raEnabled ? `
                    <label class="field-label" style="min-width:140px;">
                      放行 Harness
                      <select id="resume-harness" class="select">
                        ${harnesses.map((h) => `<option value="${esc(h)}" ${h === curHarness ? "selected" : ""}>${esc(h)}</option>`).join("")}
                      </select>
                    </label>
                    ` : ""}
                    <label class="field-label" style="min-width:200px; flex:1;">
                      模型覆盖（可选）
                      <select id="resume-model" class="select"><option value="">默认配置</option></select>
                    </label>
                    <label id="resume-effort-wrap" class="field-label effort-wrap hidden" style="min-width:130px;">
                      推理强度
                      <select id="resume-effort" class="select"></select>
                    </label>
                  </div>
                  <div id="resume-switch-hint" class="muted hidden" style="font-size:12px;"></div>
                  <div class="row">
                    <button id="btn-resume-next" class="btn btn-success resume-btn" type="button">放行下一单元 (next)</button>
                    <button id="btn-resume-rerun" class="btn btn-primary resume-btn" type="button">重跑当前单元 (rerun)</button>
                    <select id="sel-goto-id" class="select" style="width:auto;">
                      ${units.map((u) => `<option value="${esc(u.id)}">跳至 #${esc(u.id)} (${esc(u.caption)})</option>`).join("")}
                    </select>
                    <button id="btn-resume-goto" class="btn resume-btn" type="button">执行 goto</button>
                  </div>
                </div>
              </div>
            ` : ""}

            <div class="unit-strip">
              ${units.map((u, idx) => {
                const isLocked = idx < lockedCount;
                const isCurr = idx === st.next_unit_index && st.status !== "completed";
                return `
                  <div class="unit-pill ${isLocked ? "locked" : ""} ${isCurr ? "current" : ""}">
                    ${bps.has(u.id) ? `<span class="bp-dot" title="断点"></span>` : ""}
                    <span class="mono">#${esc(u.id)}</span>
                    <span>${esc(u.caption)}</span>
                    ${isLocked ? `<span class="muted">🔒</span>` : ""}
                  </div>
                `;
              }).join("")}
            </div>
          </div>
        </div>

        <div id="edit-snapshot-box"></div>

        <div class="panel">
          <div class="subtabs">
            <button class="subtab ${state.evidenceTab === "stream" ? "active" : ""}" data-etab="stream" type="button">实时输出流 (SSE)</button>
            <button class="subtab ${state.evidenceTab === "inspect" ? "active" : ""}" data-etab="inspect" type="button">检查材料 (inspect)</button>
            <button class="subtab ${state.evidenceTab === "turns" ? "active" : ""}" data-etab="turns" type="button">双源对话历史 (turns)</button>
          </div>
          <div id="evidence-body" class="panel-body"></div>
        </div>
      </div>
    `;

    renderEditPlanBox(d);
    renderEvidence(d);

    const fetchLiveTuiCmd = async () => {
      try {
        const res = await apiFetch(
          `/api/conversations/${encodeURIComponent(meta.conversation_id)}/tui-cmd?harness=${encodeURIComponent(curHarness)}`
        );
        const cmdText = res.command || res.open_command || res.native_tui_command || fallbackTuiCmd;
        state.tuiCmdByConv.set(meta.conversation_id, cmdText);
        const span = mainEl.querySelector("#run-tui-cmd-text");
        if (span) span.textContent = cmdText;
        return cmdText;
      } catch {
        return cachedTuiCmd;
      }
    };
    fetchLiveTuiCmd().catch(() => {});

    mainEl.querySelector("#btn-copy-tui").onclick = async () => {
      const cmdText = state.tuiCmdByConv.get(meta.conversation_id) || await fetchLiveTuiCmd();
      try {
        await navigator.clipboard.writeText(cmdText);
        ctx.toast("已复制原生 TUI 命令到剪贴板", "ok");
      } catch {
        ctx.toast(cmdText, "ok");
      }
    };
    mainEl.querySelector("#btn-refresh-run").onclick = () => refreshSelected(true);

    const spBtn = mainEl.querySelector("#btn-soft-pause");
    if (spBtn) spBtn.onclick = async () => {
      await apiFetch(`/api/runs/${encodeURIComponent(d.run_id)}/pause`, { method: "POST", body: {} });
      ctx.toast("已设置软暂停：将在当前单元完成后停机", "ok");
    };
    const intBtn = mainEl.querySelector("#btn-interrupt");
    if (intBtn) intBtn.onclick = async () => {
      await apiFetch(`/api/runs/${encodeURIComponent(d.run_id)}/interrupt`, { method: "POST", body: {} });
      ctx.toast("已发送 SIGINT 立即中断", "ok");
    };
    const editBtn = mainEl.querySelector("#btn-toggle-edit-plan");
    if (editBtn) editBtn.onclick = () => {
      state.editingPlan = !state.editingPlan;
      if (state.editingPlan) {
        state.editDraft = JSON.parse(JSON.stringify(d.plan_snapshot));
        state.editBreakpoints = new Set(st.breakpoints || []);
      }
      renderMain();
    };
    const abortBtn = mainEl.querySelector("#btn-abort-run");
    if (abortBtn) abortBtn.onclick = async () => {
      await apiFetch(`/api/runs/${encodeURIComponent(d.run_id)}/abort`, { method: "POST", body: {} });
      ctx.toast("已中止该 Run", "ok");
      await refreshSelected(true);
      await loadRunsList();
    };

    const confirmCb = mainEl.querySelector("#cb-confirm-state");
    const syncConfirm = () => {
      const disabled = Boolean(st.needs_state_confirmation && (!confirmCb || !confirmCb.checked));
      mainEl.querySelectorAll(".resume-btn").forEach((b) => { b.disabled = disabled; });
    };
    if (confirmCb) confirmCb.onchange = syncConfirm;
    syncConfirm();

    const resumeHarnessSel = mainEl.querySelector("#resume-harness");
    const resumeModelSel = mainEl.querySelector("#resume-model");
    const resumeEffortWrap = mainEl.querySelector("#resume-effort-wrap");
    const resumeEffortSel = mainEl.querySelector("#resume-effort");
    const resumeSwitchHint = mainEl.querySelector("#resume-switch-hint");
    const refreshResumeHarnessUi = async () => {
      const targetH = resumeHarnessSel ? resumeHarnessSel.value : curHarness;
      if (resumeSwitchHint) {
        if (targetH !== curHarness) {
          resumeSwitchHint.textContent = `放行前将自动把该 Run 从 ${curHarness} 切到 ${targetH} 并同步上下文。`;
          resumeSwitchHint.classList.remove("hidden");
        } else {
          resumeSwitchHint.textContent = "";
          resumeSwitchHint.classList.add("hidden");
        }
      }
      if (resumeModelSel) {
        await syncModelEffortSelects({
          harness: targetH,
          modelSelect: resumeModelSel,
          effortSelect: resumeEffortSel,
          effortWrap: resumeEffortWrap,
          defaultLabel: "默认配置",
          preferredEffort: targetH === curHarness ? (meta.effort ?? undefined) : undefined,
        });
      }
    };
    if (resumeHarnessSel) {
      resumeHarnessSel.onchange = () => refreshResumeHarnessUi().catch(() => {});
    }
    if (stoppedEditable) {
      refreshResumeHarnessUi().catch(() => {});
    }

    const doResume = async (action, gotoId = null) => {
      const targetH = resumeHarnessSel ? resumeHarnessSel.value : curHarness;
      const { model: chosenModel, effort: chosenEffort } = readModelEffortSelection(resumeModelSel, resumeEffortSel, resumeEffortWrap);
      try {
        await apiFetch(`/api/runs/${encodeURIComponent(d.run_id)}/resume`, {
          method: "POST",
          body: {
            action,
            goto_unit_id: gotoId,
            confirm_state: Boolean(confirmCb && confirmCb.checked),
            harness: targetH,
            effort: chosenEffort,
            ...(chosenModel ? { overrides: { model: chosenModel } } : {}),
          },
        });
        ctx.toast(`已放行 (${action}, ${targetH})`, "ok");
        await refreshSelected(false);
        await loadRunsList();
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };

    const rNext = mainEl.querySelector("#btn-resume-next");
    if (rNext) rNext.onclick = () => doResume("next");
    const rRerun = mainEl.querySelector("#btn-resume-rerun");
    if (rRerun) rRerun.onclick = () => doResume("rerun");
    const rGoto = mainEl.querySelector("#btn-resume-goto");
    if (rGoto) rGoto.onclick = () => {
      const uid = Number(mainEl.querySelector("#sel-goto-id").value);
      doResume("goto", uid);
    };

    mainEl.querySelectorAll(".subtab[data-etab]").forEach((tab) => {
      tab.onclick = async () => {
        state.evidenceTab = tab.dataset.etab;
        saveMonitorState();
        await refreshSelected(state.evidenceTab === "inspect");
      };
    });
  }

  function render() {
    if (state.unsubMonitors) {
      state.unsubMonitors();
      state.unsubMonitors = null;
    }
    container.innerHTML = `
      <div id="global-monitors-panel"></div>
      <div class="grid-2">
        <div class="panel">
          <div class="panel-header">
            <h2>任务列表 (Runs)</h2>
            <button id="btn-refresh-runs" class="btn btn-sm" type="button">刷新</button>
          </div>
          <div class="panel-body stack">
            <input id="filter-project" class="input mono" type="text" placeholder="按项目路径过滤..." value="${esc(state.filterProject)}" />
            <select id="filter-status" class="select">
              <option value="">全部状态</option>
              <option value="running">running</option>
              <option value="paused">paused</option>
              <option value="failed">failed</option>
              <option value="interrupted">interrupted</option>
              <option value="completed">completed</option>
              <option value="aborted">aborted</option>
            </select>
            <div id="runs-sidebar-list" class="stack"></div>
          </div>
        </div>
        <div id="run-main-pane"></div>
      </div>
    `;
    container.querySelector("#btn-refresh-runs").onclick = () => loadRunsList();
    container.querySelector("#filter-project").onchange = (e) => {
      state.filterProject = e.target.value;
      loadRunsList();
    };
    container.querySelector("#filter-status").onchange = (e) => {
      state.filterStatus = e.target.value;
      loadRunsList();
    };
    renderRunsSidebar();
    renderMain();
    state.unsubMonitors = mountGlobalMonitorsPanel(container.querySelector("#global-monitors-panel"), {
      toast: (m, k) => ctx.toast(m, k),
    });
  }

  return {
    async init() {
      render();
      await loadRunsList({ preferredRunId: savedMonitor.runId || null });
    },
    onActivate() {
      if (!container.querySelector("#runs-sidebar-list")) render();
      loadRunsList().catch(() => {});
    },
    async openRun(runId) {
      if (!container.querySelector("#runs-sidebar-list")) render();
      await loadRunsList();
      await selectRun(runId);
    },
  };
}
