import { allThreadSessionIds, apiFetch, esc, harnessBadgeHtml, readModelEffortSelection, syncModelEffortSelects } from "./api.js";

function createDefaultUnit(id = 1) {
  return {
    id,
    scope: null,
    source_branch: null,
    target_branch: null,
    caption: `单元 ${id}`,
    prompt: "请说明本步骤的具体任务...",
    script: null,
    note: null,
  };
}

function emptyPlan() {
  return { units: [createDefaultUnit(1)] };
}

function detectCommitPlaceholder(script) {
  if (typeof script !== "string") return null;
  const m = script.trim().match(/^(?:python3|python)\s+['"]?(?:.+\/)?template\/scripts\/render_template\.py['"]?\s+(?:\.\/template\/prompt\/)?(commit_(?:feat|fix|test|merge))(?:\.md)?\s*$/);
  return m ? `@${m[1]}` : null;
}

async function fetchRegisteredThreads() {
  const data = await apiFetch("/api/threads").catch(() => ({ threads: [] }));
  return Array.isArray(data.threads) ? data.threads : [];
}

export function createPlanStudio(container, ctx) {
  const STUDIO_STATE_KEY = "ffa.studio.selection_v1";

  function saveStudioSelection(sel) {
    try {
      localStorage.setItem(STUDIO_STATE_KEY, JSON.stringify(sel));
    } catch {
      // ignore storage errors
    }
  }

  function readStudioSelection() {
    try {
      const raw = localStorage.getItem(STUDIO_STATE_KEY);
      const obj = raw ? JSON.parse(raw) : null;
      return obj && typeof obj === "object" ? obj : null;
    } catch {
      return null;
    }
  }

  const state = {
    isVisible: false,
    plans: [],
    projectPlans: [],
    allThreads: [],
    projectPlansError: null,
    activeConversations: {},
    latestRunByConv: new Map(),
    latestRunByThread: new Map(),
    runningPlanNames: new Set(),
    lastRenderedRunningUnitId: null,
    templates: [],
    activeSource: { kind: "new", name: "new-plan.json", path: null },
    linkedPlansMdPath: null,
    linkedPhase: null,
    linkedProjectName: null,
    linkedConvId: null,
    linkedBaseSha256: null,
    autoSyncEnabled: true,
    dirty: false,
    syncState: "idle", // idle | pending | syncing | synced | invalid | conflict | error
    syncMessage: "",
    lastSyncedAt: null,
    conflictDiff: "",
    conflictDiskSha256: null,
    emptyProjectContext: null,
    debounceTimer: null,
    pollTimer: null,
    validationSeq: 0,
    syncInFlight: false,
    resyncAfterInFlight: false,
    plan: emptyPlan(),
    breakpoints: new Set(),
    selectedIdx: 0,
    editorTab: "form", // "form" | "raw"
    rawText: "",
    validation: { valid: true, error: null },
    dragIdx: null,
  };

  function cancelPendingAutoSync() {
    if (state.debounceTimer) {
      clearTimeout(state.debounceTimer);
      state.debounceTimer = null;
    }
  }

  function clearProjectLink() {
    cancelPendingAutoSync();
    state.linkedPlansMdPath = null;
    state.linkedPhase = null;
    state.linkedProjectName = null;
    state.linkedConvId = null;
    state.linkedBaseSha256 = null;
    state.emptyProjectContext = null;
    state.dirty = false;
    state.syncState = "idle";
    state.syncMessage = "";
    state.lastSyncedAt = null;
    state.conflictDiff = "";
    state.conflictDiskSha256 = null;
    state.resyncAfterInFlight = false;
  }

  async function validateCurrent() {
    const seq = ++state.validationSeq;
    let nextVal;
    try {
      nextVal = await apiFetch("/api/plans/validate", {
        method: "POST",
        body: { raw: state.plan },
      });
    } catch (err) {
      nextVal = { valid: false, error: err.message };
    }
    if (seq !== state.validationSeq) return false;
    state.validation = nextVal;
    renderValidationBar();
    return true;
  }

  function syncRawText() {
    state.rawText = JSON.stringify(state.plan, null, 2);
  }

  function findActiveSlotForThread(threadObj) {
    if (!threadObj) return null;
    for (const sid of allThreadSessionIds(threadObj)) {
      const slot = state.activeConversations[sid];
      if (slot && slot.active) return slot;
    }
    if (threadObj.name) {
      for (const slot of Object.values(state.activeConversations)) {
        if (slot && slot.active && slot.thread_name === threadObj.name) return slot;
      }
    }
    return null;
  }

  function findLatestRunForThread(threadObj) {
    if (!threadObj) return null;
    if (threadObj.name && state.latestRunByThread.has(threadObj.name)) {
      return state.latestRunByThread.get(threadObj.name);
    }
    for (const sid of allThreadSessionIds(threadObj)) {
      if (state.latestRunByConv.has(sid)) return state.latestRunByConv.get(sid);
    }
    return null;
  }

  function renderProjectListOnly() {
    const heading = container.querySelector("#studio-projects-heading");
    if (heading) {
      const runningCount = state.projectPlans.filter((item) => {
        const rt = findActiveSlotForThread(item);
        return Boolean(rt && rt.active && rt.kind === "plan_run");
      }).length;
      heading.innerHTML = runningCount > 0
        ? `项目 PLANS.md（自动双向同步）· <span class="badge badge-running" style="font-size:10px; padding:1px 6px;">${runningCount} 执行中</span>`
        : "项目 PLANS.md（自动双向同步）";
    }
    const box = container.querySelector("#studio-project-list");
    if (!box) return;
    if (state.projectPlansError) {
      box.innerHTML = `<div class="alert alert-err" style="font-size:12px;">项目列表加载失败：${esc(state.projectPlansError)}（若刚升级过代码请确认后端已重启）</div>`;
      return;
    }
    if (!state.projectPlans.length) {
      box.innerHTML = `<p class="muted" style="font-size:12px;">暂无包含 PLANS.md 的已登记项目</p>`;
      return;
    }
    box.innerHTML = state.projectPlans
      .map((item) => {
        const st = item.status || {};
        const rt = findActiveSlotForThread(item);
        const latestRun = findLatestRunForThread(item);
        const isPlanRunning = Boolean(rt && rt.active && rt.kind === "plan_run");
        const isChatBusy = Boolean(rt && rt.active && rt.kind !== "plan_run");
        const isActive = state.linkedPlansMdPath === item.plans_md;
        let badgeCls = "badge-empty";
        let badgeLabel = "暂无阶段";
        let subLine = "未设置激活阶段";
        if (st.state === "ready") {
          badgeCls = "badge-completed";
          badgeLabel = `${st.unit_count} 单元`;
          subLine = st.phase || "进行中";
        } else if (st.state === "error") {
          badgeCls = "badge-failed";
          badgeLabel = "格式错误";
          subLine = st.error || "解析失败";
        } else if (st.state === "missing") {
          badgeCls = "badge-failed";
          badgeLabel = "缺失";
          subLine = "文件不存在";
        }
        let runtimeBadge = "";
        if (isPlanRunning) {
          const unitLabel = rt.unit_id != null ? ` #${esc(rt.unit_id)}` : "";
          runtimeBadge = `<span class="badge badge-running">执行中${unitLabel}</span>`;
        } else if (isChatBusy) {
          runtimeBadge = `<span class="badge badge-running">${rt.kind === "plan_review" ? "评审中" : "对话中"}</span>`;
        } else if (latestRun && latestRun.status === "paused") {
          runtimeBadge = `<span class="badge badge-paused">已暂停</span>`;
        } else if (latestRun && latestRun.status === "failed") {
          runtimeBadge = `<span class="badge badge-failed">异常</span>`;
        } else if (latestRun && latestRun.status === "interrupted") {
          runtimeBadge = `<span class="badge badge-interrupted">已中断</span>`;
        }
        return `
          <div class="list-item project-plan-item ${isActive ? "active" : ""} ${isPlanRunning ? "item-running" : ""}" data-plans-md="${esc(item.plans_md)}">
            <div style="min-width:0; flex:1;">
              <div class="row" style="gap:6px;">
                ${isPlanRunning || isChatBusy ? `<span class="status-dot busy"></span>` : ""}
                ${item.group ? `<span class="badge badge-unknown">${esc(item.group)}</span>` : ""}
                <strong style="font-size:13px; word-break:break-word;">${esc(item.name)}</strong>
                ${harnessBadgeHtml(item.active_harness || "agy")}
              </div>
              <div class="muted" style="font-size:11px; margin-top:2px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${esc(subLine)}">${esc(subLine)}</div>
            </div>
            <div class="row" style="gap:4px; flex-wrap:wrap; justify-content:flex-end;">
              ${runtimeBadge}
              <span class="badge ${badgeCls}">${esc(badgeLabel)}</span>
            </div>
          </div>
        `;
      })
      .join("");

    box.querySelectorAll(".project-plan-item[data-plans-md]").forEach((el) => {
      el.onclick = () => openProjectPlan(el.dataset.plansMd).catch((err) => ctx.toast(err.message, "err"));
    });
  }

  function renderBuiltinListOnly() {
    const box = container.querySelector("#studio-builtin-list");
    if (!box) return;
    box.innerHTML = state.plans
      .map((p) => {
        const isRunning = state.runningPlanNames.has(p.name);
        return `
        <div class="list-item ${!state.emptyProjectContext && state.activeSource.kind === "builtin" && state.activeSource.name === p.name ? "active" : ""} ${isRunning ? "item-running" : ""}" data-name="${esc(p.name)}">
          <div style="min-width:0; flex:1;">
            <div class="row" style="gap:6px;">
              ${isRunning ? `<span class="status-dot busy"></span>` : ""}
              <div class="mono" style="font-size:13px; word-break:break-all;">${esc(p.name)}</div>
            </div>
            <div class="muted">${p.unit_count} 单元 · ${p.valid ? "合法" : "格式异常"}</div>
          </div>
          <div class="row" style="gap:4px; align-items:center;">
            ${isRunning ? `<span class="badge badge-running">执行中</span>` : ""}
            <button class="btn btn-sm btn-ghost del-plan" data-name="${esc(p.name)}" type="button">删</button>
          </div>
        </div>
      `;
      })
      .join("") || `<p class="muted">runtime/plans/ 暂无计划文件</p>`;

    box.querySelectorAll(".list-item[data-name]").forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest(".del-plan")) return;
        openBuiltin(el.dataset.name).catch((err) => ctx.toast(err.message, "err"));
      };
    });
    box.querySelectorAll(".del-plan").forEach((btn) => {
      btn.onclick = async () => {
        try {
          await apiFetch(`/api/plans/${encodeURIComponent(btn.dataset.name)}`, { method: "DELETE" });
          await loadBuiltinList({ quiet: true });
          renderBuiltinListOnly();
          ctx.toast(`已删除 ${btn.dataset.name}`, "ok");
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
    });
  }

  async function loadBuiltinList({ quiet = false } = {}) {
    const data = await apiFetch("/api/plans");
    state.plans = data.items || [];
    if (quiet) {
      renderBuiltinListOnly();
    } else {
      render();
    }
  }

  async function loadProjectPlans({ quiet = false } = {}) {
    try {
      const data = await apiFetch("/api/plans/projects");
      state.projectPlans = data.items || [];
      state.projectPlansError = data.error || null;
    } catch (err) {
      state.projectPlans = [];
      state.projectPlansError = err.message || "请求失败";
    }
    if (quiet) {
      renderProjectListOnly();
    } else {
      render();
    }
    return state.projectPlans;
  }

  async function loadTemplates() {
    const data = await apiFetch("/api/templates");
    state.templates = data.items || [];
  }

  async function openBuiltin(name) {
    clearProjectLink();
    const res = await apiFetch(`/api/plans/load?name=${encodeURIComponent(name)}`);
    state.activeSource = { kind: "builtin", name: res.name, path: res.path };
    saveStudioSelection({ kind: "builtin", name: res.name });
    state.plan = res.raw && Array.isArray(res.raw.units) ? res.raw : emptyPlan();
    state.breakpoints = new Set();
    state.selectedIdx = 0;
    syncRawText();
    await validateCurrent();
    render();
  }

  async function openExternalPath(absPath) {
    clearProjectLink();
    const res = await apiFetch(`/api/plans/load?path=${encodeURIComponent(absPath)}`);
    state.activeSource = { kind: "path", name: res.name, path: res.path };
    saveStudioSelection({ kind: "path", path: res.path });
    state.plan = res.raw && Array.isArray(res.raw.units) ? res.raw : emptyPlan();
    state.breakpoints = new Set();
    state.selectedIdx = 0;
    syncRawText();
    await validateCurrent();
    render();
    ctx.toast(`已加载：${res.path}`, "ok");
  }

  async function openProjectPlan(plansMdPath, { phase = null, silent = false } = {}) {
    cancelPendingAutoSync();
    if (!state.projectPlans.length) {
      await loadProjectPlans({ quiet: true });
    }
    const proj = state.projectPlans.find((p) => p.plans_md === plansMdPath) || null;
    if (proj && proj.status && proj.status.state !== "ready") {
      state.emptyProjectContext = proj;
      state.linkedPlansMdPath = proj.plans_md;
      state.linkedProjectName = proj.name;
      state.linkedConvId = proj.conversation_id;
      saveStudioSelection({ kind: "project_md", plansMdPath: proj.plans_md });
      state.linkedPhase = null;
      state.linkedBaseSha256 = proj.status.sha256 || null;
      state.dirty = false;
      state.syncState = "idle";
      state.syncMessage = "";
      state.conflictDiff = "";
      state.conflictDiskSha256 = null;
      render();
      return;
    }

    try {
      const res = await apiFetch("/api/plans/import-md", {
        method: "POST",
        body: { plans_md_path: plansMdPath, phase },
      });
      const parts = plansMdPath.split("/").filter(Boolean);
      const fallbackName = parts.length >= 2 ? parts[parts.length - 2] : "plan";
      const projName = proj?.name || fallbackName;
      const jsonFileName = `${projName}.json`;
      const existingBuiltin = state.plans.find((p) => p.name === jsonFileName);

      state.emptyProjectContext = null;
      state.linkedPlansMdPath = res.plans_md_path;
      state.linkedPhase = res.phase;
      state.linkedProjectName = projName;
      state.linkedConvId = proj?.conversation_id || null;
      saveStudioSelection({ kind: "project_md", plansMdPath: res.plans_md_path });
      state.linkedBaseSha256 = res.sha256 || proj?.status?.sha256 || null;
      state.activeSource = existingBuiltin
        ? { kind: "builtin", name: existingBuiltin.name, path: existingBuiltin.path }
        : { kind: "new", name: jsonFileName, path: null };
      state.plan = res.raw;
      state.breakpoints = new Set(res.suggested_breakpoints || []);
      state.selectedIdx = Math.min(state.selectedIdx, Math.max(0, (res.raw.units || []).length - 1));
      state.dirty = false;
      state.syncState = "synced";
      state.lastSyncedAt = new Date().toTimeString().slice(0, 8);
      state.syncMessage = `已与 PLANS.md 同步 (${state.lastSyncedAt})`;
      state.conflictDiff = "";
      state.conflictDiskSha256 = null;

      if (proj) {
        proj.status = {
          ...(proj.status || {}),
          exists: true,
          state: "ready",
          sha256: state.linkedBaseSha256,
          phase: res.phase,
          unit_count: res.unit_count,
          error: null,
        };
      }

      syncRawText();
      await validateCurrent();
      render();
      if (!silent) {
        ctx.toast(`已加载「${res.phase}」（${res.unit_count} 单元）`, "ok");
      }
    } catch (err) {
      if (proj) {
        state.emptyProjectContext = {
          ...proj,
          status: { ...(proj.status || {}), state: "error", error: err.message },
        };
        state.linkedPlansMdPath = proj.plans_md;
        state.linkedProjectName = proj.name;
        state.linkedConvId = proj.conversation_id;
        state.dirty = false;
        render();
      } else {
        ctx.toast(err.message, "err");
      }
    }
  }

  function renderSyncStatus() {
    const bar = container.querySelector("#studio-sync-bar");
    if (!bar) return;
    if (!state.linkedPlansMdPath || state.emptyProjectContext) {
      bar.innerHTML = "";
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    let pillCls = "sync-pill-ok";
    if (state.syncState === "pending" || state.syncState === "syncing") pillCls = "sync-pill-pending";
    else if (state.syncState === "invalid") pillCls = "sync-pill-warn";
    else if (state.syncState === "conflict" || state.syncState === "error") pillCls = "sync-pill-err";

    const label = state.syncMessage || (state.dirty ? "有未同步修改" : "已与 PLANS.md 同步");
    bar.innerHTML = `
      <span class="sync-pill ${pillCls}">${esc(label)}</span>
      <label class="row muted" style="gap:5px; font-size:12px; cursor:pointer;">
        <input id="chk-auto-sync" type="checkbox" ${state.autoSyncEnabled ? "checked" : ""} />
        自动回写 PLANS.md (1.5s)
      </label>
      <button id="btn-sync-now" class="btn btn-sm" type="button" ${!state.validation.valid || state.syncInFlight ? "disabled" : ""}>立即同步</button>
    `;
    const chk = bar.querySelector("#chk-auto-sync");
    chk.onchange = (e) => {
      state.autoSyncEnabled = e.target.checked;
      if (!state.autoSyncEnabled) {
        cancelPendingAutoSync();
        state.syncMessage = state.dirty ? "已关闭自动回写（本地未回写）" : "已关闭自动回写";
        renderSyncStatus();
      } else if (state.dirty && state.validation.valid && state.syncState !== "conflict") {
        cancelPendingAutoSync();
        state.syncState = "pending";
        state.syncMessage = "校验通过，1.5s 后自动静默回写...";
        renderSyncStatus();
        state.debounceTimer = setTimeout(() => {
          state.debounceTimer = null;
          performAutoSync();
        }, 1500);
      }
    };
    const nowBtn = bar.querySelector("#btn-sync-now");
    nowBtn.onclick = () => performAutoSync({ immediate: true });
  }

  function renderConflictBanner() {
    const banner = container.querySelector("#studio-conflict-banner");
    if (!banner) return;
    if (state.syncState !== "conflict" || !state.linkedPlansMdPath) {
      banner.innerHTML = "";
      banner.classList.add("hidden");
      return;
    }
    banner.classList.remove("hidden");
    banner.innerHTML = `
      <div class="row" style="justify-content:space-between; flex-wrap:wrap; gap:8px;">
        <strong>检测到磁盘 PLANS.md 已被项目线程或外部编辑器修改，自动回写已暂停</strong>
        <div class="row" style="gap:6px;">
          <button id="btn-conflict-reload" class="btn btn-sm btn-primary" type="button">加载磁盘新版</button>
          ${state.conflictDiff ? `<button id="btn-conflict-diff" class="btn btn-sm" type="button">查看 Diff</button>` : ""}
          <button id="btn-conflict-force" class="btn btn-sm btn-danger" type="button">强制覆盖磁盘</button>
        </div>
      </div>
    `;
    banner.querySelector("#btn-conflict-reload").onclick = () => {
      openProjectPlan(state.linkedPlansMdPath, { phase: state.linkedPhase, silent: false });
    };
    const diffBtn = banner.querySelector("#btn-conflict-diff");
    if (diffBtn) {
      diffBtn.onclick = () => {
        ctx.openModal("PLANS.md 冲突差异预览", `<pre class="code-block" style="max-height:420px;">${esc(state.conflictDiff)}</pre>`);
      };
    }
    banner.querySelector("#btn-conflict-force").onclick = () => {
      performAutoSync({ force: true, immediate: true });
    };
  }

  async function performAutoSync({ force = false, immediate = false } = {}) {
    if (!state.linkedPlansMdPath || state.emptyProjectContext || !state.validation.valid) return;
    if (state.syncInFlight) {
      state.resyncAfterInFlight = true;
      return;
    }

    const snapshotPlan = JSON.parse(JSON.stringify(state.plan));
    const snapshotStr = JSON.stringify(snapshotPlan);
    const targetPath = state.linkedPlansMdPath;
    const targetPhase = state.linkedPhase;
    const saveName = state.linkedProjectName
      ? `${state.linkedProjectName}.json`
      : (state.activeSource.kind === "builtin" ? state.activeSource.name : null);

    state.syncInFlight = true;
    state.syncState = "syncing";
    state.syncMessage = "正在静默回写 PLANS.md...";
    renderSyncStatus();

    try {
      const res = await apiFetch("/api/plans/sync-md", {
        method: "POST",
        body: {
          plans_md_path: targetPath,
          phase: targetPhase,
          raw: snapshotPlan,
          dry_run: false,
          expected_sha256: force ? null : state.linkedBaseSha256,
          force,
          save_plan_name: saveName,
        },
      });

      state.linkedBaseSha256 = res.new_sha256 || state.linkedBaseSha256;
      state.linkedPhase = res.phase;

      const proj = state.projectPlans.find((p) => p.plans_md === targetPath);
      if (proj && proj.status) {
        proj.status.sha256 = state.linkedBaseSha256;
        proj.status.phase = res.phase;
        proj.status.unit_count = res.unit_count;
      }

      if (res.saved_plan) {
        state.activeSource = {
          kind: res.saved_plan.source_kind,
          name: res.saved_plan.name,
          path: res.saved_plan.path,
        };
        await loadBuiltinList({ quiet: true });
        const pathLabel = container.querySelector("#studio-source-path");
        if (pathLabel) pathLabel.textContent = res.saved_plan.path;
      }

      if (JSON.stringify(state.plan) === snapshotStr) {
        state.dirty = false;
        state.lastSyncedAt = new Date().toTimeString().slice(0, 8);
        state.syncState = "synced";
        state.syncMessage = `已自动同步至 PLANS.md (${state.lastSyncedAt})`;
        state.conflictDiff = "";
        state.conflictDiskSha256 = null;
      }
      renderSyncStatus();
      renderConflictBanner();
      renderProjectListOnly();
      if (immediate) {
        ctx.toast("已立即同步至 PLANS.md", "ok");
      }
    } catch (err) {
      if (err.status === 409 && err.data && err.data.code === "plans_md_conflict") {
        state.syncState = "conflict";
        state.syncMessage = "冲突：磁盘 PLANS.md 已被外部修改，已暂停自动回写";
        state.conflictDiff = err.data.diff || "";
        state.conflictDiskSha256 = err.data.current_sha256 || null;
        renderSyncStatus();
        renderConflictBanner();
        ctx.toast("检测到 PLANS.md 已被外部修改，已阻止覆盖", "err");
      } else {
        state.syncState = "error";
        state.syncMessage = `回写失败：${err.message}`;
        renderSyncStatus();
        ctx.toast(`自动回写失败：${err.message}`, "err");
      }
    } finally {
      state.syncInFlight = false;
      if (state.resyncAfterInFlight && state.syncState !== "conflict") {
        state.resyncAfterInFlight = false;
        if (state.validation.valid && state.autoSyncEnabled) {
          cancelPendingAutoSync();
          state.debounceTimer = setTimeout(() => {
            state.debounceTimer = null;
            performAutoSync();
          }, 1500);
        }
      }
    }
  }

  async function handlePlanMutated({ rerender = "cards" } = {}) {
    syncRawText();
    cancelPendingAutoSync();
    if (state.linkedPlansMdPath && !state.emptyProjectContext) {
      state.dirty = true;
      if (state.syncState !== "conflict") {
        state.syncState = "pending";
        state.syncMessage = "校验中...";
      }
    }

    const isLatest = await validateCurrent();
    if (!isLatest) return;

    if (rerender === "all") {
      render();
    } else {
      renderCardsOnly();
      renderSyncStatus();
    }

    if (state.linkedPlansMdPath && !state.emptyProjectContext && state.autoSyncEnabled) {
      if (!state.validation.valid) {
        state.syncState = "invalid";
        state.syncMessage = "校验未通过（暂不回写 PLANS.md）";
        renderSyncStatus();
      } else if (state.syncState !== "conflict") {
        state.syncState = "pending";
        state.syncMessage = "校验通过，1.5s 后自动静默回写...";
        renderSyncStatus();
        state.debounceTimer = setTimeout(() => {
          state.debounceTimer = null;
          performAutoSync();
        }, 1500);
      }
    }
  }

  async function loadActiveExecutionState() {
    const [threadsData, runsData] = await Promise.all([
      apiFetch("/api/threads").catch(() => null),
      apiFetch("/api/runs").catch(() => null),
    ]);
    if (threadsData) {
      state.activeConversations = threadsData.active_conversations || {};
      state.allThreads = threadsData.threads || [];
      const nextNames = new Set();
      for (const th of state.allThreads) {
        const rt = findActiveSlotForThread(th);
        if (rt && rt.active && rt.kind === "plan_run" && th.name) {
          nextNames.add(`${th.name}.json`);
        }
      }
      state.runningPlanNames = nextNames;
      if (state.linkedPlansMdPath && !state.linkedConvId) {
        const matched = state.allThreads.find((th) => th.plans_md === state.linkedPlansMdPath);
        if (matched) state.linkedConvId = matched.conversation_id;
      }
    }
    if (runsData && Array.isArray(runsData.items)) {
      const latestMap = new Map();
      const latestThreadMap = new Map();
      for (const r of runsData.items) {
        if (r.conversation_id && !latestMap.has(r.conversation_id)) {
          latestMap.set(r.conversation_id, r);
        }
        if (r.thread_name && !latestThreadMap.has(r.thread_name)) {
          latestThreadMap.set(r.thread_name, r);
        }
      }
      state.latestRunByConv = latestMap;
      state.latestRunByThread = latestThreadMap;
    }
  }

  function getLinkedActiveRun() {
    let matchedThread = null;
    if (state.linkedPlansMdPath) {
      matchedThread = state.allThreads.find((x) => x.plans_md === state.linkedPlansMdPath)
        || state.projectPlans.find((x) => x.plans_md === state.linkedPlansMdPath)
        || null;
    }
    if (!matchedThread && state.activeSource.kind === "builtin" && state.activeSource.name) {
      matchedThread = state.allThreads.find((x) => `${x.name}.json` === state.activeSource.name)
        || state.projectPlans.find((x) => `${x.name}.json` === state.activeSource.name)
        || null;
    }
    if (matchedThread) {
      const slot = findActiveSlotForThread(matchedThread);
      if (slot && slot.active && slot.kind === "plan_run") return slot;
    }
    const convId = state.linkedConvId || matchedThread?.conversation_id;
    if (!convId) return null;
    const rt = state.activeConversations[convId];
    return rt && rt.active && rt.kind === "plan_run" ? rt : null;
  }

  function renderRunningBanner() {
    const box = container.querySelector("#studio-running-banner");
    if (!box) return;
    const activeRun = getLinkedActiveRun();
    if (!activeRun) {
      box.innerHTML = "";
      box.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    const unitInfo = activeRun.unit_id != null
      ? `正在执行 Unit #${esc(activeRun.unit_id)}${activeRun.caption ? ` · ${esc(activeRun.caption)}` : ""}`
      : "后台启动中...";
    box.innerHTML = `
      <div class="row" style="justify-content:space-between; flex-wrap:wrap; gap:8px;">
        <div class="row" style="gap:8px; min-width:0;">
          <span class="status-dot busy"></span>
          <strong>该计划正在执行中</strong>
          ${harnessBadgeHtml(activeRun.harness || "")}
          <span class="badge badge-running">${unitInfo}</span>
          <span class="muted mono" style="font-size:11px;">${esc(activeRun.id)}</span>
        </div>
        <div class="row" style="gap:6px;">
          <button id="btn-studio-jump-monitor" class="btn btn-sm btn-primary" type="button">查看任务控制台</button>
          <button id="btn-studio-jump-chat" class="btn btn-sm" type="button">去对话工作台观战</button>
        </div>
      </div>
    `;
    box.querySelector("#btn-studio-jump-monitor").onclick = () => {
      if (activeRun.id) ctx.openRunInMonitor(activeRun.id);
    };
    box.querySelector("#btn-studio-jump-chat").onclick = () => {
      if (activeRun.conversation_id) ctx.openConversationInChat(activeRun.conversation_id);
    };
  }

  async function pollProjectPlans() {
    if (!state.isVisible) return;
    const prevRun = getLinkedActiveRun();
    const prevKey = prevRun ? `${prevRun.id}:${prevRun.unit_id}` : "";
    await Promise.all([loadProjectPlans({ quiet: true }), loadActiveExecutionState()]);
    renderProjectListOnly();
    renderBuiltinListOnly();
    renderRunningBanner();
    const nextRun = getLinkedActiveRun();
    const nextKey = nextRun ? `${nextRun.id}:${nextRun.unit_id}` : "";
    if (nextKey !== prevKey && !state.emptyProjectContext) {
      renderCardsOnly();
    }

    if (!state.linkedPlansMdPath) return;
    const cur = state.projectPlans.find((p) => p.plans_md === state.linkedPlansMdPath);
    if (!cur || !cur.status) return;

    if (state.emptyProjectContext && cur.status.state === "ready") {
      await openProjectPlan(cur.plans_md, { silent: true });
      ctx.toast(`检测到 ${cur.name} 的 PLANS.md 已生成计划，已自动加载`, "ok");
      return;
    }

    if (
      !state.emptyProjectContext &&
      state.linkedBaseSha256 &&
      cur.status.sha256 &&
      cur.status.sha256 !== state.linkedBaseSha256 &&
      !state.syncInFlight
    ) {
      if (!state.dirty) {
        await openProjectPlan(cur.plans_md, { phase: state.linkedPhase, silent: true });
        ctx.toast(`检测到 ${cur.name} 的 PLANS.md 已更新，已自动刷新`, "ok");
      } else if (state.syncState !== "conflict") {
        cancelPendingAutoSync();
        state.syncState = "conflict";
        state.conflictDiskSha256 = cur.status.sha256;
        state.syncMessage = "冲突：磁盘 PLANS.md 已被外部修改，已暂停自动回写";
        renderSyncStatus();
        renderConflictBanner();
      }
    }
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(() => {
      pollProjectPlans().catch(() => {});
    }, 3000);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function saveToTarget(target) {
    if (state.editorTab === "raw") {
      try {
        state.plan = JSON.parse(state.rawText);
      } catch (err) {
        ctx.toast(`Raw JSON 语法错误：${err.message}`, "err");
        return null;
      }
    }
    const res = await apiFetch("/api/plans/save", {
      method: "POST",
      body: { ...target, raw: state.plan },
    });
    state.activeSource = { kind: res.source_kind, name: res.name, path: res.path };
    await loadBuiltinList();
    await validateCurrent();
    ctx.toast(`已保存：${res.path}`, "ok");
    return res;
  }

  function openPathModal(mode) {
    const isOpen = mode === "open";
    ctx.openModal(isOpen ? "打开任意 WSL2 计划文件" : "另存为 WSL2 绝对路径", `
      <form id="path-form" class="stack">
        <label class="field-label">
          WSL2 绝对路径（例如 /tmp/ffa-demo-plan.json）
          <input id="ext-path-input" class="input mono" type="text" required value="${esc(state.activeSource.path || "/tmp/plan.json")}" />
        </label>
        <div class="row" style="justify-content:flex-end;">
          <button class="btn btn-primary" type="submit">${isOpen ? "打开" : "保存"}</button>
        </div>
      </form>
    `);
    document.getElementById("path-form").onsubmit = async (e) => {
      e.preventDefault();
      const val = document.getElementById("ext-path-input").value.trim();
      try {
        if (isOpen) {
          await openExternalPath(val);
        } else {
          await saveToTarget({ path: val });
        }
        ctx.closeModal();
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };
  }

  function openSaveBuiltinModal() {
    ctx.openModal("保存为 FFa 内置计划", `
      <form id="save-builtin-form" class="stack">
        <label class="field-label">
          计划文件名（保存到 runtime/plans/，自动补 .json）
          <input id="builtin-name-input" class="input mono" type="text" required value="${esc(state.activeSource.name || "my-plan.json")}" />
        </label>
        <div class="row" style="justify-content:flex-end;">
          <button class="btn btn-primary" type="submit">保存</button>
        </div>
      </form>
    `);
    document.getElementById("save-builtin-form").onsubmit = async (e) => {
      e.preventDefault();
      const name = document.getElementById("builtin-name-input").value.trim();
      try {
        await saveToTarget({ name });
        ctx.closeModal();
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };
  }

  async function openLaunchModal() {
    let saved = null;
    try {
      if (state.activeSource.kind === "builtin") {
        saved = await saveToTarget({ name: state.activeSource.name });
      } else if (state.activeSource.kind === "path" && state.activeSource.path) {
        saved = await saveToTarget({ path: state.activeSource.path });
      } else {
        const defaultName = state.activeSource.name || `plan-${Date.now()}.json`;
        saved = await saveToTarget({ name: defaultName });
      }
    } catch (err) {
      ctx.toast(`启动前保存失败：${err.message}`, "err");
      return;
    }
    if (!saved) return;

    const [regThreads, convData] = await Promise.all([
      fetchRegisteredThreads(),
      apiFetch("/api/agy/conversations").catch(() => ({ items: [] })),
    ]);

    const matchedThread = state.linkedPlansMdPath
      ? regThreads.find((t) => t.plans_md === state.linkedPlansMdPath) || null
      : null;

    const raEnabled = Boolean(ctx.meta?.ra?.enabled);
    const harnesses = Array.isArray(ctx.meta?.ra?.harnesses) && ctx.meta.ra.harnesses.length
      ? ctx.meta.ra.harnesses
      : ["agy"];
    const defaultHarness = matchedThread?.active_harness || "agy";

    const threadOpts = regThreads
      .map((t) => {
        const prefix = t.group ? `[${t.group}] ` : "";
        const hBadge = t.active_harness ? ` [${t.active_harness}]` : "";
        const selected = matchedThread && t.conversation_id === matchedThread.conversation_id ? "selected" : "";
        return `<option value="${esc(t.conversation_id)}" ${selected}>${esc(prefix + t.name + hBadge)} · ${esc(t.conversation_id.slice(0, 8))}</option>`;
      })
      .join("");
    const harnessOpts = harnesses
      .map((h) => `<option value="${esc(h)}" ${h === defaultHarness ? "selected" : ""}>${esc(h)}</option>`)
      .join("");
    const convOpts = (convData.items || [])
      .map((c) => `<option value="${esc(c.id)}">${esc(c.id.slice(0, 8))} · ${esc(c.status)} · ${esc(c.title || "(untitled)")}</option>`)
      .join("");
    const bpDefault = Array.from(state.breakpoints).sort((a, b) => a - b).join(", ");

    ctx.openModal("启动 Run", `
      <form id="launch-run-form" class="stack">
        <div class="alert alert-ok mono">计划：${esc(saved.path)}</div>
        ${regThreads.length ? `
        <label class="field-label">
          快速选择已登记项目（自动填充目标项目路径、Harness 与 conversation_id）
          <select id="launch-thread-select" class="select">
            <option value="">-- 选择已登记项目线程 --</option>
            ${threadOpts}
          </select>
        </label>
        ` : ""}
        <label class="field-label">
          目标项目路径（WSL2 目录，例如 /tmp/ffa-demo-project）
          <input id="launch-project" class="input mono" type="text" required value="${esc(matchedThread?.cwd || "")}" placeholder="/home/lrk/..." />
        </label>
        ${raEnabled ? `
        <div class="row">
          <label class="field-label" style="flex:1;">
            执行 Harness
            <select id="launch-harness" class="select">${harnessOpts}</select>
          </label>
          <label id="launch-effort-wrap" class="field-label effort-wrap hidden" style="flex:1;">
            推理强度 (Effort)
            <select id="launch-effort" class="select"></select>
          </label>
        </div>
        <div id="launch-switch-hint" class="alert alert-warn hidden" style="font-size:12px;"></div>
        ` : ""}
        <label id="launch-conv-select-wrap" class="field-label ${defaultHarness !== "agy" ? "hidden" : ""}">
          选择已有 agy 会话（优先接力讨论上下文）
          <select id="launch-conv-select" class="select">
            <option value="">-- 从列表选择或下方手动输入 --</option>
            ${convOpts}
          </select>
        </label>
        <label class="field-label">
          conversation_id
          <input id="launch-conv-id" class="input mono" type="text" required value="${esc(matchedThread?.conversation_id || "")}" placeholder="输入或从上方选择 conversation_id" />
        </label>
        <div class="row">
          <label class="field-label" style="flex:1;">
            断点 unit id（逗号分隔）
            <input id="launch-breakpoints" class="input mono" type="text" value="${esc(bpDefault)}" placeholder="例如 1, 3" />
          </label>
          <label class="field-label" style="flex:1;">
            自定义 run_id（可选）
            <input id="launch-run-id" class="input mono" type="text" placeholder="留空自动生成" />
          </label>
        </div>
        <div class="row">
          <label class="field-label" style="flex:1;">
            执行模式 (--mode)
            <select id="launch-mode" class="select">
              <option value="">默认配置 (${esc(ctx.meta?.agy?.mode || "auto")})</option>
              <option value="auto">auto</option>
              <option value="accept-edits">accept-edits</option>
              <option value="plan">plan</option>
            </select>
          </label>
          <label class="field-label" style="flex:1;">
            模型 (--model)
            <select id="launch-model" class="select">
              <option value="">默认配置</option>
            </select>
          </label>
        </div>
        <label class="row" style="font-size:13px;">
          <input id="launch-skip-perms" type="checkbox" ${ctx.meta?.agy?.dangerously_skip_permissions ? "checked" : ""} />
          <span>跳过工具权限确认（--dangerously-skip-permissions，谨慎开启）</span>
        </label>
        <div class="row" style="justify-content:flex-end;">
          <button class="btn btn-primary" type="submit">确认启动</button>
        </div>
      </form>
    `);

    const threadSel = document.getElementById("launch-thread-select");
    const projInp = document.getElementById("launch-project");
    const harnessSel = document.getElementById("launch-harness");
    const effortWrap = document.getElementById("launch-effort-wrap");
    const effortSel = document.getElementById("launch-effort");
    const switchHintEl = document.getElementById("launch-switch-hint");
    const convSelectWrap = document.getElementById("launch-conv-select-wrap");
    const sel = document.getElementById("launch-conv-select");
    const inp = document.getElementById("launch-conv-id");
    const modelSel = document.getElementById("launch-model");

    const findCurrentThread = () => {
      if (threadSel && threadSel.value) {
        const hit = regThreads.find((t) => t.conversation_id === threadSel.value);
        if (hit) return hit;
      }
      const cid = inp.value.trim();
      return regThreads.find((t) => allThreadSessionIds(t).has(cid)) || null;
    };

    const refreshLaunchHarnessUi = async () => {
      const h = harnessSel ? harnessSel.value : "agy";
      const curTh = findCurrentThread();
      if (convSelectWrap) {
        convSelectWrap.classList.toggle("hidden", h !== "agy");
      }
      if (switchHintEl) {
        if (curTh && curTh.active_harness && h !== curTh.active_harness) {
          switchHintEl.textContent = `启动前将自动把线程 ${curTh.name} 从 ${curTh.active_harness} 切到 ${h} 并同步历史上下文。`;
          switchHintEl.classList.remove("hidden");
        } else {
          switchHintEl.textContent = "";
          switchHintEl.classList.add("hidden");
        }
      }
      await syncModelEffortSelects({
        harness: h,
        modelSelect: modelSel,
        effortSelect: effortSel,
        effortWrap,
        defaultLabel: "默认配置",
      });
    };

    if (threadSel) {
      threadSel.onchange = () => {
        const picked = regThreads.find((t) => t.conversation_id === threadSel.value);
        if (picked) {
          projInp.value = picked.cwd || "";
          inp.value = picked.conversation_id || "";
          if (harnessSel && picked.active_harness) {
            harnessSel.value = picked.active_harness;
          }
          refreshLaunchHarnessUi().catch(() => {});
        }
      };
    }
    if (harnessSel) {
      harnessSel.onchange = () => {
        const curTh = findCurrentThread();
        const h = harnessSel.value;
        const boundSid = curTh?.bindings?.[h]?.session_id;
        if (boundSid) {
          inp.value = boundSid;
        } else if (curTh?.conversation_id) {
          inp.value = curTh.conversation_id;
        }
        refreshLaunchHarnessUi().catch(() => {});
      };
    }
    sel.onchange = () => {
      if (sel.value) inp.value = sel.value;
    };
    refreshLaunchHarnessUi().catch(() => {});

    document.getElementById("launch-run-form").onsubmit = async (e) => {
      e.preventDefault();
      const bpRaw = document.getElementById("launch-breakpoints").value.trim();
      const pauseAfter = bpRaw
        ? bpRaw.split(",").map((s) => Number(s.trim())).filter((n) => Number.isInteger(n))
        : [];
      const chosenHarness = harnessSel ? harnessSel.value : "agy";
      const { model: chosenModel, effort: chosenEffort } = readModelEffortSelection(modelSel, effortSel, effortWrap);
      const payload = {
        ...(saved.source_kind === "builtin" ? { plan_name: saved.name } : { plan_path: saved.path }),
        project_root: projInp.value.trim(),
        conversation_id: inp.value.trim(),
        pause_after: pauseAfter,
        run_id: document.getElementById("launch-run-id").value.trim() || null,
        harness: chosenHarness,
        effort: chosenEffort,
        overrides: {
          mode: document.getElementById("launch-mode").value || null,
          model: chosenModel,
          dangerously_skip_permissions: document.getElementById("launch-skip-perms").checked,
        },
      };
      try {
        const res = await apiFetch("/api/runs/start", { method: "POST", body: payload });
        ctx.closeModal();
        ctx.toast(`已启动 Run (${res.harness || chosenHarness})：${res.run_id}`, "ok");
        ctx.openRunInMonitor(res.run_id);
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };
  }

  async function openImportMdModal(presetPath = null) {
    if (typeof presetPath === "string" && presetPath.trim()) {
      state.linkedPlansMdPath = presetPath.trim();
    }
    const regThreads = (await fetchRegisteredThreads()).filter((t) => Boolean(t.plans_md));
    const currentMd = state.linkedPlansMdPath || (regThreads[0]?.plans_md || "");
    const threadOpts = regThreads
      .map((t) => {
        const prefix = t.group ? `[${t.group}] ` : "";
        const selected = t.plans_md === currentMd ? "selected" : "";
        return `<option value="${esc(t.plans_md)}" ${selected}>${esc(prefix + t.name)}</option>`;
      })
      .join("");

    ctx.openModal("从 PLANS.md 导入计划", `
      <form id="import-md-form" class="stack">
        ${regThreads.length ? `
        <label class="field-label">
          快速选择已登记项目（自动填入 PLANS.md）
          <select id="import-thread-select" class="select">
            <option value="">-- 选择已登记项目 --</option>
            ${threadOpts}
          </select>
        </label>
        ` : ""}
        <label class="field-label">
          PLANS.md 绝对路径（例如 /path/to/project/PLANS.md）
          <input id="import-md-path" class="input mono" type="text" required value="${esc(currentMd)}" placeholder="/path/to/project/PLANS.md" />
        </label>
        <label class="field-label">
          阶段标题（单阶段或仅一个进行中阶段可留空）
          <input id="import-md-phase" class="input" type="text" value="${esc(state.linkedPhase || "")}" placeholder="留空自动选择" />
        </label>
        <div class="row" style="justify-content:flex-end;">
          <button class="btn btn-primary" type="submit">导入并编译为 8 键计划</button>
        </div>
      </form>
    `);
    const impSel = document.getElementById("import-thread-select");
    const impPath = document.getElementById("import-md-path");
    if (impSel) {
      impSel.onchange = () => {
        if (impSel.value) impPath.value = impSel.value;
      };
    }
    document.getElementById("import-md-form").onsubmit = async (e) => {
      e.preventDefault();
      const plansMdPath = impPath.value.trim();
      const phase = document.getElementById("import-md-phase").value.trim() || null;
      try {
        const res = await apiFetch("/api/plans/import-md", {
          method: "POST",
          body: { plans_md_path: plansMdPath, phase },
        });
        const parts = plansMdPath.split("/").filter(Boolean);
        const parentName = parts.length >= 2 ? parts[parts.length - 2] : "plan";
        const matched = state.projectPlans.find((p) => p.plans_md === res.plans_md_path) || null;
        state.emptyProjectContext = null;
        state.activeSource = { kind: "new", name: `${matched?.name || parentName}.json`, path: null };
        state.linkedPlansMdPath = res.plans_md_path;
        state.linkedPhase = res.phase;
        state.linkedProjectName = matched?.name || parentName;
        state.linkedConvId = matched?.conversation_id || null;
        state.linkedBaseSha256 = res.sha256 || null;
        state.dirty = false;
        state.syncState = "synced";
        state.lastSyncedAt = new Date().toTimeString().slice(0, 8);
        state.syncMessage = `已与 PLANS.md 同步 (${state.lastSyncedAt})`;
        state.conflictDiff = "";
        state.conflictDiskSha256 = null;
        state.plan = res.raw;
        state.breakpoints = new Set(res.suggested_breakpoints || []);
        state.selectedIdx = 0;
        syncRawText();
        await validateCurrent();
        render();
        ctx.closeModal();
        ctx.toast(`已导入阶段「${res.phase}」（${res.unit_count} 单元）`, "ok");
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };
  }

  async function openSyncReviewMdModal() {
    if (state.editorTab === "raw") {
      try {
        state.plan = JSON.parse(state.rawText);
      } catch (err) {
        ctx.toast(`Raw JSON 语法错误：${err.message}`, "err");
        return;
      }
    }
    const [regThreads, convData] = await Promise.all([
      fetchRegisteredThreads(),
      apiFetch("/api/agy/conversations").catch(() => ({ items: [] })),
    ]);

    const defaultMd = state.linkedPlansMdPath || (regThreads.find((t) => Boolean(t.plans_md))?.plans_md || "");
    const matchedThread = regThreads.find((t) => t.plans_md === defaultMd) || null;
    const defaultProj = matchedThread?.cwd || (defaultMd.includes("/") ? defaultMd.slice(0, defaultMd.lastIndexOf("/")) : "");

    const raEnabled = Boolean(ctx.meta?.ra?.enabled);
    const harnesses = Array.isArray(ctx.meta?.ra?.harnesses) && ctx.meta.ra.harnesses.length
      ? ctx.meta.ra.harnesses
      : ["agy"];
    const defaultReviewHarness = matchedThread?.active_harness || "agy";

    const planThreads = regThreads.filter((t) => Boolean(t.plans_md));
    const threadOpts = planThreads
      .map((t) => {
        const prefix = t.group ? `[${t.group}] ` : "";
        const hBadge = t.active_harness ? ` [${t.active_harness}]` : "";
        const selected = matchedThread && t.conversation_id === matchedThread.conversation_id ? "selected" : "";
        return `<option value="${esc(t.conversation_id)}" ${selected}>${esc(prefix + t.name + hBadge)} · ${esc(t.conversation_id.slice(0, 8))}</option>`;
      })
      .join("");
    const harnessOpts = harnesses
      .map((h) => `<option value="${esc(h)}" ${h === defaultReviewHarness ? "selected" : ""}>${esc(h)}</option>`)
      .join("");
    const convOpts = (convData.items || [])
      .map((c) => `<option value="${esc(c.id)}">${esc(c.id.slice(0, 8))} · ${esc(c.status)} · ${esc(c.title || "(untitled)")}</option>`)
      .join("");

    ctx.openModal("同步 / 评审 PLANS.md", `
      <div class="stack">
        ${planThreads.length ? `
        <label class="field-label">
          快速选择已登记项目（自动填充 PLANS.md / 工作目录 / Harness / conversation_id）
          <select id="sync-thread-select" class="select">
            <option value="">-- 选择已登记项目线程 --</option>
            ${threadOpts}
          </select>
        </label>
        ` : ""}
        <label class="field-label">
          目标 PLANS.md 绝对路径
          <input id="sync-md-path" class="input mono" type="text" required value="${esc(defaultMd)}" />
        </label>
        <div class="row">
          <label class="field-label" style="flex:1;">
            阶段标题（可选）
            <input id="sync-md-phase" class="input" type="text" value="${esc(state.linkedPhase || "")}" placeholder="留空自动选择" />
          </label>
          <label class="field-label" style="flex:1;">
            项目工作目录（评审时使用）
            <input id="sync-md-project" class="input mono" type="text" value="${esc(defaultProj)}" placeholder="默认取 PLANS.md 所在目录" />
          </label>
        </div>
        ${raEnabled ? `
        <div class="row">
          <label class="field-label" style="flex:1;">
            评审 Harness（只读 plan 模式）
            <select id="sync-harness" class="select">${harnessOpts}</select>
          </label>
          <label class="field-label" style="flex:1;">
            评审模型
            <select id="sync-model" class="select"><option value="">默认配置</option></select>
          </label>
          <label id="sync-effort-wrap" class="field-label effort-wrap hidden" style="flex:1;">
            推理强度
            <select id="sync-effort" class="select"></select>
          </label>
        </div>
        ` : ""}
        <label id="sync-conv-select-wrap" class="field-label ${defaultReviewHarness !== "agy" ? "hidden" : ""}">
          项目线程 agy 会话（仅点击「发给项目线程评审」且使用 agy 时可选）
          <select id="sync-conv-select" class="select">
            <option value="">-- 从列表选择或下方手动输入 --</option>
            ${convOpts}
          </select>
        </label>
        <input id="sync-conv-id" class="input mono" type="text" value="${esc(matchedThread?.conversation_id || "")}" placeholder="conversation_id（可选）" />
        <div class="row" style="justify-content:flex-end; flex-wrap:wrap; gap:8px;">
          <button id="btn-md-diff" class="btn" type="button">预览 Diff</button>
          <button id="btn-md-review" class="btn" type="button">发给项目线程评审 (只读)</button>
          <button id="btn-md-write" class="btn btn-primary" type="button">回写 PLANS.md</button>
        </div>
        <div id="sync-md-status" class="muted" style="font-size:12px;"></div>
        <pre id="sync-md-output" class="code-block" style="max-height:280px; overflow:auto; display:none;"></pre>
        <div id="sync-copy-row" class="row" style="justify-content:flex-end; display:none;">
          <button id="btn-copy-sync-prompt" class="btn btn-sm" type="button">复制重读同步提示词</button>
        </div>
      </div>
    `);

    const threadSel = document.getElementById("sync-thread-select");
    const pathEl = document.getElementById("sync-md-path");
    const phaseEl = document.getElementById("sync-md-phase");
    const projEl = document.getElementById("sync-md-project");
    const syncHarnessSel = document.getElementById("sync-harness");
    const syncModelSel = document.getElementById("sync-model");
    const syncEffortWrap = document.getElementById("sync-effort-wrap");
    const syncEffortSel = document.getElementById("sync-effort");
    const syncConvWrap = document.getElementById("sync-conv-select-wrap");
    const selEl = document.getElementById("sync-conv-select");
    const convEl = document.getElementById("sync-conv-id");
    const statusEl = document.getElementById("sync-md-status");
    const outEl = document.getElementById("sync-md-output");
    const copyRow = document.getElementById("sync-copy-row");
    let lastSyncPrompt = "";

    const refreshReviewHarnessUi = async () => {
      const h = syncHarnessSel ? syncHarnessSel.value : "agy";
      if (syncConvWrap) syncConvWrap.classList.toggle("hidden", h !== "agy");
      if (syncModelSel) {
        await syncModelEffortSelects({
          harness: h,
          modelSelect: syncModelSel,
          effortSelect: syncEffortSel,
          effortWrap: syncEffortWrap,
          defaultLabel: "默认配置",
        });
      }
    };

    if (threadSel) {
      threadSel.onchange = () => {
        const picked = regThreads.find((t) => t.conversation_id === threadSel.value);
        if (picked) {
          pathEl.value = picked.plans_md || "";
          projEl.value = picked.cwd || "";
          convEl.value = picked.conversation_id || "";
          if (syncHarnessSel && picked.active_harness) {
            syncHarnessSel.value = picked.active_harness;
          }
          refreshReviewHarnessUi().catch(() => {});
        }
      };
    }
    if (syncHarnessSel) {
      syncHarnessSel.onchange = () => {
        const cid = convEl.value.trim();
        const curTh = regThreads.find((t) => allThreadSessionIds(t).has(cid));
        const h = syncHarnessSel.value;
        const boundSid = curTh?.bindings?.[h]?.session_id;
        if (boundSid) convEl.value = boundSid;
        refreshReviewHarnessUi().catch(() => {});
      };
    }
    selEl.onchange = () => {
      if (selEl.value) convEl.value = selEl.value;
    };
    refreshReviewHarnessUi().catch(() => {});
    pathEl.onchange = () => {
      const p = pathEl.value.trim();
      if (p.includes("/") && !projEl.value.trim()) {
        projEl.value = p.slice(0, p.lastIndexOf("/"));
      }
    };

    const showOutput = (statusText, bodyText, syncPrompt = "") => {
      statusEl.textContent = statusText;
      outEl.style.display = bodyText ? "block" : "none";
      outEl.textContent = bodyText || "";
      lastSyncPrompt = syncPrompt;
      copyRow.style.display = syncPrompt ? "flex" : "none";
    };

    document.getElementById("btn-copy-sync-prompt").onclick = async () => {
      if (!lastSyncPrompt) return;
      await navigator.clipboard.writeText(lastSyncPrompt);
      ctx.toast("已复制同步提示词", "ok");
    };

    document.getElementById("btn-md-diff").onclick = async () => {
      try {
        const res = await apiFetch("/api/plans/sync-md", {
          method: "POST",
          body: {
            plans_md_path: pathEl.value.trim(),
            phase: phaseEl.value.trim() || null,
            raw: state.plan,
            dry_run: true,
          },
        });
        showOutput(
          `[预览] 阶段「${res.phase}」· ${res.changed ? "存在差异" : "无文本差异"}`,
          res.diff || "（与目标 PLANS.md 完全一致）"
        );
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };

    document.getElementById("btn-md-write").onclick = async () => {
      try {
        const res = await apiFetch("/api/plans/sync-md", {
          method: "POST",
          body: {
            plans_md_path: pathEl.value.trim(),
            phase: phaseEl.value.trim() || null,
            raw: state.plan,
            dry_run: false,
          },
        });
        state.linkedPlansMdPath = res.plans_md_path;
        state.linkedPhase = res.phase;
        state.linkedBaseSha256 = res.new_sha256 || state.linkedBaseSha256;
        state.dirty = false;
        state.syncState = "synced";
        state.lastSyncedAt = new Date().toTimeString().slice(0, 8);
        state.syncMessage = `已自动同步至 PLANS.md (${state.lastSyncedAt})`;
        state.conflictDiff = "";
        render();
        showOutput(
          `已回写 ${res.plans_md_path}（阶段「${res.phase}」，${res.changed ? "已更新" : "内容无变化"}）`,
          (res.diff ? res.diff + "\n\n" : "") + "=== 同步提示词 ===\n" + res.sync_prompt,
          res.sync_prompt
        );
        ctx.toast("已回写 PLANS.md", "ok");
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };

    document.getElementById("btn-md-review").onclick = async () => {
      const convId = convEl.value.trim();
      if (!convId) {
        ctx.toast("请先选择或填写 conversation_id", "err");
        return;
      }
      const btn = document.getElementById("btn-md-review");
      btn.disabled = true;
      statusEl.textContent = "正在发送只读评审请求给项目线程，请稍候...";
      const { model: reviewModel, effort: reviewEffort } = readModelEffortSelection(syncModelSel, syncEffortSel, syncEffortWrap);
      try {
        const res = await apiFetch("/api/plans/review-md", {
          method: "POST",
          body: {
            plans_md_path: pathEl.value.trim(),
            phase: phaseEl.value.trim() || null,
            raw: state.plan,
            conversation_id: convId,
            project_root: projEl.value.trim() || null,
            harness: syncHarnessSel ? syncHarnessSel.value : null,
            model: reviewModel,
            effort: reviewEffort,
            send: true,
          },
        });
        showOutput(
          `评审完成 (${res.harness || "agy"}, outcome=${res.outcome})`,
          res.response_text || res.error || "(无输出)"
        );
      } catch (err) {
        statusEl.textContent = "";
        ctx.toast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    };
  }

  function renderValidationBar() {
    const bar = container.querySelector("#studio-validation");
    if (!bar) return;
    if (state.validation.valid) {
      bar.className = "alert alert-ok";
      bar.textContent = `8 键计划校验通过（共 ${state.plan.units.length} 个单元）`;
    } else {
      bar.className = "alert alert-err";
      bar.textContent = `校验未通过：${state.validation.error || "未知错误"}`;
    }
  }

  function renderDetailPane() {
    const detail = container.querySelector("#studio-detail");
    if (!detail) return;
    if (state.editorTab === "raw") {
      detail.innerHTML = `
        <div class="stack">
          <textarea id="raw-json-area" class="textarea mono" style="min-height:420px;">${esc(state.rawText)}</textarea>
          <div class="row">
            <button id="btn-apply-raw" class="btn btn-primary" type="button">应用 Raw JSON 到卡片</button>
            <button id="btn-format-raw" class="btn" type="button">格式化</button>
          </div>
        </div>
      `;
      detail.querySelector("#btn-apply-raw").onclick = async () => {
        try {
          const parsed = JSON.parse(detail.querySelector("#raw-json-area").value);
          if (!parsed || !Array.isArray(parsed.units)) throw new Error("顶层必须包含 units 数组");
          state.plan = parsed;
          state.selectedIdx = Math.min(state.selectedIdx, Math.max(0, state.plan.units.length - 1));
          await handlePlanMutated({ rerender: "all" });
          ctx.toast("已同步到可视化卡片", "ok");
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
      detail.querySelector("#btn-format-raw").onclick = () => {
        try {
          const parsed = JSON.parse(detail.querySelector("#raw-json-area").value);
          state.rawText = JSON.stringify(parsed, null, 2);
          detail.querySelector("#raw-json-area").value = state.rawText;
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
      return;
    }

    const u = state.plan.units[state.selectedIdx];
    if (!u) {
      detail.innerHTML = `<p class="muted">请先在左侧选择或添加一个单元。</p>`;
      return;
    }
    const isPrompt = u.prompt !== null && u.prompt !== undefined;
    const tplTag = !isPrompt ? detectCommitPlaceholder(u.script) : null;
    const tplOpts = state.templates.map((t) => `<option value="${esc(t.name)}">${esc(t.name)}</option>`).join("");

    detail.innerHTML = `
      <div class="stack">
        <div class="row">
          <label class="field-label" style="width:100px;">
            id (整数)
            <input id="f-id" class="input mono" type="number" value="${esc(u.id)}" />
          </label>
          <label class="field-label" style="flex:1;">
            caption（简短说明）
            <input id="f-caption" class="input" type="text" value="${esc(u.caption || "")}" />
          </label>
        </div>
        <div class="row">
          <label class="field-label" style="flex:1;">
            scope（如 feat(calc)）
            <input id="f-scope" class="input mono" type="text" placeholder="null" value="${esc(u.scope || "")}" />
          </label>
          <label class="field-label" style="flex:1;">
            source_branch
            <input id="f-source" class="input mono" type="text" placeholder="null" value="${esc(u.source_branch || "")}" />
          </label>
          <label class="field-label" style="flex:1;">
            target_branch
            <input id="f-target" class="input mono" type="text" placeholder="null" value="${esc(u.target_branch || "")}" />
          </label>
        </div>

        <div class="row" style="justify-content:space-between;">
          <div class="row">
            <span class="muted">执行方式（严格二选一）：</span>
            <label class="row"><input type="radio" name="u-kind" value="prompt" ${isPrompt ? "checked" : ""} /> prompt (Agent)</label>
            <label class="row"><input type="radio" name="u-kind" value="script" ${!isPrompt ? "checked" : ""} /> script (bash)</label>
          </div>
          ${isPrompt ? `
          <div class="row">
            <select id="tpl-select" class="select" style="width:auto;">
              <option value="">插入提交模板...</option>
              ${tplOpts}
            </select>
            <button id="btn-insert-tpl" class="btn btn-sm" type="button">插入</button>
          </div>` : ""}
        </div>
        ${tplTag ? `<div class="alert alert-ok" style="font-size:12px;">执行时自动渲染 <code>${esc(tplTag)}</code> 并附带 scope/分支/note 发送给当前 Agent 直接提交（仅需草拟时在 note 写明「仅草拟不执行」）。</div>` : ""}

        <label class="field-label">
          ${isPrompt ? "prompt（发送给 Agent 的完整文本，绝不注入追踪标记）" : "script（完整 Bash 命令行）"}
          <textarea id="f-body" class="textarea">${esc(isPrompt ? (u.prompt || "") : (u.script || ""))}</textarea>
        </label>

        <label class="field-label">
          note（补充备注，留空存为 null）
          <input id="f-note" class="input" type="text" placeholder="null" value="${esc(u.note || "")}" />
        </label>
      </div>
    `;

    const commitField = async () => {
      await handlePlanMutated({ rerender: "cards" });
    };

    detail.querySelector("#f-id").onchange = async (e) => {
      const oldId = u.id;
      const n = Number(e.target.value);
      u.id = Number.isInteger(n) ? n : oldId;
      if (state.breakpoints.has(oldId)) {
        state.breakpoints.delete(oldId);
        state.breakpoints.add(u.id);
      }
      await commitField();
    };
    detail.querySelector("#f-caption").oninput = async (e) => {
      u.caption = e.target.value;
      await commitField();
    };
    detail.querySelector("#f-scope").oninput = async (e) => {
      u.scope = e.target.value.trim() ? e.target.value : null;
      await commitField();
    };
    detail.querySelector("#f-source").oninput = async (e) => {
      u.source_branch = e.target.value.trim() ? e.target.value : null;
      await commitField();
    };
    detail.querySelector("#f-target").oninput = async (e) => {
      u.target_branch = e.target.value.trim() ? e.target.value : null;
      await commitField();
    };
    detail.querySelector("#f-note").oninput = async (e) => {
      u.note = e.target.value.trim() ? e.target.value : null;
      await commitField();
    };
    detail.querySelector("#f-body").oninput = async (e) => {
      if (isPrompt) u.prompt = e.target.value;
      else u.script = e.target.value;
      await commitField();
    };
    detail.querySelectorAll('input[name="u-kind"]').forEach((r) => {
      r.onchange = async () => {
        if (r.value === "prompt") {
          u.prompt = u.script || "请说明任务...";
          u.script = null;
        } else {
          u.script = u.prompt || "echo ok";
          u.prompt = null;
        }
        await handlePlanMutated({ rerender: "all" });
      };
    });
    const insBtn = detail.querySelector("#btn-insert-tpl");
    if (insBtn) {
      insBtn.onclick = async () => {
        const name = detail.querySelector("#tpl-select").value;
        if (!name) return;
        try {
          const res = await apiFetch(`/api/templates/${encodeURIComponent(name)}/render`);
          u.prompt = res.text;
          detail.querySelector("#f-body").value = res.text;
          await commitField();
          ctx.toast(`已插入模板：${name}`, "ok");
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
    }
  }

  function renderCardsOnly() {
    const listEl = container.querySelector("#studio-cards");
    if (!listEl) return;
    const activeRun = getLinkedActiveRun();
    const runningUnitId = activeRun && activeRun.unit_id != null ? Number(activeRun.unit_id) : null;
    state.lastRenderedRunningUnitId = runningUnitId;

    listEl.innerHTML = state.plan.units
      .map((u, idx) => {
        const isPrompt = u.prompt !== null && u.prompt !== undefined;
        const tplTag = !isPrompt ? detectCommitPlaceholder(u.script) : null;
        const bp = state.breakpoints.has(u.id);
        const isUnitRunning = runningUnitId !== null && Number(u.id) === runningUnitId;
        const typeBadge = isPrompt
          ? `<span class="badge badge-prompt">prompt</span>`
          : tplTag
            ? `<span class="badge badge-tpl">模板→Agent · ${esc(tplTag)}</span>`
            : `<span class="badge badge-script">script</span>`;
        return `
          <div class="unit-card ${idx === state.selectedIdx ? "active" : ""} ${isUnitRunning ? "unit-running" : ""}" draggable="true" data-idx="${idx}">
            <div class="row" style="justify-content:space-between;">
              <div class="row">
                <span class="mono">#${esc(u.id)}</span>
                ${typeBadge}
                ${isUnitRunning ? `<span class="badge badge-running"><span class="status-dot busy" style="margin-right:4px;"></span>执行中</span>` : ""}
                ${u.scope ? `<span class="badge badge-pending">${esc(u.scope)}</span>` : ""}
              </div>
              <label class="row" style="font-size:12px;" data-stop="1">
                <input type="checkbox" class="bp-toggle" data-uid="${esc(u.id)}" ${bp ? "checked" : ""} /> 断点
              </label>
            </div>
            <div style="margin-top:6px; font-weight:500;">${esc(u.caption || "(未命名)")}</div>
            <div class="row" style="margin-top:8px; justify-content:flex-end;">
              <button class="btn btn-sm btn-move" data-dir="-1" data-idx="${idx}" ${idx === 0 ? "disabled" : ""} type="button">↑</button>
              <button class="btn btn-sm btn-move" data-dir="1" data-idx="${idx}" ${idx === state.plan.units.length - 1 ? "disabled" : ""} type="button">↓</button>
              <button class="btn btn-sm btn-dup" data-idx="${idx}" type="button">复制</button>
              <button class="btn btn-sm btn-del" data-idx="${idx}" ${state.plan.units.length <= 1 ? "disabled" : ""} type="button">删除</button>
            </div>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll(".unit-card").forEach((card) => {
      const idx = Number(card.dataset.idx);
      card.onclick = (e) => {
        if (e.target.closest("[data-stop]") || e.target.closest("button")) return;
        state.selectedIdx = idx;
        renderCardsOnly();
        renderDetailPane();
      };
      card.ondragstart = () => { state.dragIdx = idx; };
      card.ondragover = (e) => {
        e.preventDefault();
        card.classList.add("drag-over");
      };
      card.ondragleave = () => card.classList.remove("drag-over");
      card.ondrop = async (e) => {
        e.preventDefault();
        card.classList.remove("drag-over");
        if (state.dragIdx === null || state.dragIdx === idx) return;
        const [moved] = state.plan.units.splice(state.dragIdx, 1);
        state.plan.units.splice(idx, 0, moved);
        state.selectedIdx = idx;
        state.dragIdx = null;
        await handlePlanMutated({ rerender: "all" });
      };
    });

    listEl.querySelectorAll(".bp-toggle").forEach((cb) => {
      cb.onchange = (e) => {
        const uid = Number(e.target.dataset.uid);
        if (e.target.checked) state.breakpoints.add(uid);
        else state.breakpoints.delete(uid);
      };
    });
    listEl.querySelectorAll(".btn-move").forEach((b) => {
      b.onclick = async () => {
        const idx = Number(b.dataset.idx);
        const target = idx + Number(b.dataset.dir);
        if (target < 0 || target >= state.plan.units.length) return;
        const tmp = state.plan.units[idx];
        state.plan.units[idx] = state.plan.units[target];
        state.plan.units[target] = tmp;
        state.selectedIdx = target;
        await handlePlanMutated({ rerender: "all" });
      };
    });
    listEl.querySelectorAll(".btn-dup").forEach((b) => {
      b.onclick = async () => {
        const idx = Number(b.dataset.idx);
        const maxId = Math.max(0, ...state.plan.units.map((x) => Number(x.id) || 0));
        const clone = { ...state.plan.units[idx], id: maxId + 1 };
        state.plan.units.splice(idx + 1, 0, clone);
        state.selectedIdx = idx + 1;
        await handlePlanMutated({ rerender: "all" });
      };
    });
    listEl.querySelectorAll(".btn-del").forEach((b) => {
      b.onclick = async () => {
        if (state.plan.units.length <= 1) return;
        const idx = Number(b.dataset.idx);
        const removed = state.plan.units.splice(idx, 1)[0];
        state.breakpoints.delete(removed.id);
        state.selectedIdx = Math.min(state.selectedIdx, state.plan.units.length - 1);
        await handlePlanMutated({ rerender: "all" });
      };
    });
  }

  function render() {
    const ep = state.emptyProjectContext;
    const epStatus = ep?.status || {};
    const centerBody = ep
      ? `
        <div class="empty-plan-box stack">
          <div>
            <h3>${esc(ep.name)} · ${epStatus.state === "error" ? "PLANS.md 格式异常" : epStatus.state === "missing" ? "缺少 PLANS.md" : "暂无激活阶段"}</h3>
            <p class="muted mono" style="margin-top:4px; word-break:break-all;">${esc(ep.plans_md)}</p>
          </div>
          ${epStatus.error ? `<div class="alert alert-err">${esc(epStatus.error)}</div>` : `<div class="muted">当前项目 PLANS.md 尚无 <code>## 阶段：...</code> 与 <code>#### Unit</code> 执行单元。你可以到「对话工作台」让项目线程按 <code>plan-authoring</code> 规范生成计划，系统每 3 秒自动检测并在就绪后刷新展示。</div>`}
          <div class="row" style="flex-wrap:wrap; gap:8px;">
            ${ep.conversation_id ? `<button id="btn-empty-go-chat" class="btn btn-primary" type="button">去对话工作台起草 / 修复</button>` : ""}
            <button id="btn-empty-recheck" class="btn" type="button">重新检测</button>
          </div>
        </div>
      `
      : `
        <div id="studio-running-banner" class="studio-running-banner hidden"></div>
        <div id="studio-sync-bar" class="sync-bar hidden"></div>
        <div id="studio-conflict-banner" class="conflict-banner hidden"></div>
        <div id="studio-validation"></div>
        <div id="studio-cards" class="stack"></div>
      `;

    container.innerHTML = `
      <div class="grid-3">
        <div class="panel">
          <div class="panel-header">
            <h2>项目与计划</h2>
            <div class="row">
              <button id="btn-new-plan" class="btn btn-sm" type="button">+ 新建</button>
              <button id="btn-open-path" class="btn btn-sm" type="button">打开路径</button>
              <button id="btn-import-md" class="btn btn-sm" type="button">导入 MD</button>
            </div>
          </div>
          <div class="panel-body stack">
            <div id="studio-projects-heading" class="section-divider-label">项目 PLANS.md（自动双向同步）</div>
            <div id="studio-project-list" class="stack"></div>
            <div class="section-divider-label" style="margin-top:8px;">内置 JSON 计划 (runtime/plans/)</div>
            <div id="studio-builtin-list" class="stack"></div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <div style="min-width:0;">
              <h2>步骤卡片列表</h2>
              <p id="studio-source-path" class="muted mono">${esc(state.activeSource.path || "未保存的新建计划")}</p>
              ${state.linkedPlansMdPath ? `<p class="muted mono" style="font-size:11px; word-break:break-all;">关联 PLANS.md: ${esc(state.linkedPlansMdPath)}${state.linkedPhase ? ` (${esc(state.linkedPhase)})` : ""}</p>` : ""}
            </div>
            <button id="btn-add-unit" class="btn btn-sm btn-primary" type="button" ${ep ? "disabled" : ""}>+ 添加单元</button>
          </div>
          <div class="panel-body stack">
            ${centerBody}
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <div class="row">
              <button id="sub-form" class="btn btn-sm ${state.editorTab === "form" ? "btn-primary" : ""}" type="button">单元详情</button>
              <button id="sub-raw" class="btn btn-sm ${state.editorTab === "raw" ? "btn-primary" : ""}" type="button">Raw JSON</button>
            </div>
            <div class="row">
              <button id="btn-save-curr" class="btn btn-sm" type="button">保存</button>
              <button id="btn-save-builtin" class="btn btn-sm" type="button">另存内置</button>
              <button id="btn-save-path" class="btn btn-sm" type="button">另存路径</button>
              <button id="btn-sync-md" class="btn btn-sm" type="button">同步 / 评审 PLANS.md</button>
              <button id="btn-launch-run" class="btn btn-sm btn-success" type="button" ${ep ? "disabled" : ""}>以此计划启动 Run</button>
            </div>
          </div>
          <div id="studio-detail" class="panel-body"></div>
        </div>
      </div>
    `;

    renderProjectListOnly();
    renderBuiltinListOnly();

    if (ep) {
      const goChatBtn = container.querySelector("#btn-empty-go-chat");
      if (goChatBtn) {
        goChatBtn.onclick = () => ctx.openConversationInChat(ep.conversation_id);
      }
      container.querySelector("#btn-empty-recheck").onclick = async () => {
        await loadProjectPlans({ quiet: true });
        await openProjectPlan(ep.plans_md);
      };
      container.querySelector("#studio-detail").innerHTML = `<p class="muted">等待项目 PLANS.md 就绪后在此编辑执行单元。</p>`;
    } else {
      renderRunningBanner();
      renderSyncStatus();
      renderConflictBanner();
      renderValidationBar();
      renderCardsOnly();
      renderDetailPane();
    }

    container.querySelector("#btn-new-plan").onclick = async () => {
      clearProjectLink();
      state.activeSource = { kind: "new", name: "new-plan.json", path: null };
      state.plan = emptyPlan();
      state.breakpoints = new Set();
      state.selectedIdx = 0;
      syncRawText();
      await validateCurrent();
      render();
    };
    container.querySelector("#btn-open-path").onclick = () => openPathModal("open");
    container.querySelector("#btn-import-md").onclick = () => openImportMdModal();
    container.querySelector("#btn-add-unit").onclick = async () => {
      const maxId = Math.max(0, ...state.plan.units.map((x) => Number(x.id) || 0));
      state.plan.units.push(createDefaultUnit(maxId + 1));
      state.selectedIdx = state.plan.units.length - 1;
      await handlePlanMutated({ rerender: "all" });
    };
    container.querySelector("#sub-form").onclick = () => {
      state.editorTab = "form";
      render();
    };
    container.querySelector("#sub-raw").onclick = () => {
      syncRawText();
      state.editorTab = "raw";
      render();
    };
    container.querySelector("#btn-save-curr").onclick = async () => {
      try {
        if (state.activeSource.kind === "builtin") await saveToTarget({ name: state.activeSource.name });
        else if (state.activeSource.kind === "path" && state.activeSource.path) await saveToTarget({ path: state.activeSource.path });
        else openSaveBuiltinModal();
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    };
    container.querySelector("#btn-save-builtin").onclick = openSaveBuiltinModal;
    container.querySelector("#btn-save-path").onclick = () => openPathModal("save");
    container.querySelector("#btn-sync-md").onclick = openSyncReviewMdModal;
    container.querySelector("#btn-launch-run").onclick = openLaunchModal;
  }

  function onGlobalKeyDown(e) {
    if (!state.isVisible) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      if (state.linkedPlansMdPath && !state.emptyProjectContext) {
        cancelPendingAutoSync();
        performAutoSync({ immediate: true });
      } else if (state.activeSource.kind === "builtin") {
        saveToTarget({ name: state.activeSource.name }).catch((err) => ctx.toast(err.message, "err"));
      } else if (state.activeSource.kind === "path" && state.activeSource.path) {
        saveToTarget({ path: state.activeSource.path }).catch((err) => ctx.toast(err.message, "err"));
      } else {
        openSaveBuiltinModal();
      }
    }
  }

  window.addEventListener("keydown", onGlobalKeyDown);

  return {
    async init() {
      syncRawText();
      await Promise.all([
        loadBuiltinList({ quiet: true }),
        loadProjectPlans({ quiet: true }),
        loadActiveExecutionState(),
        loadTemplates(),
      ]);
      const saved = readStudioSelection();
      let restored = false;
      if (saved) {
        try {
          if (saved.kind === "project_md" && saved.plansMdPath && state.projectPlans.some((p) => p.plans_md === saved.plansMdPath)) {
            await openProjectPlan(saved.plansMdPath, { silent: true });
            restored = true;
          } else if (saved.kind === "builtin" && saved.name && state.plans.some((p) => p.name === saved.name)) {
            await openBuiltin(saved.name);
            restored = true;
          }
        } catch {
          restored = false;
        }
      }
      if (!restored) {
        await validateCurrent();
        render();
      }
    },
    async refresh() {
      await Promise.all([
        loadBuiltinList({ quiet: true }),
        loadProjectPlans({ quiet: true }),
        loadActiveExecutionState(),
      ]);
      render();
    },
    onActivate() {
      state.isVisible = true;
      pollProjectPlans().catch(() => {});
      startPolling();
    },
    onDeactivate() {
      state.isVisible = false;
      stopPolling();
    },
    openImportMd(plansMdPath) {
      openImportMdModal(plansMdPath);
    },
    openProjectPlan,
  };
}
