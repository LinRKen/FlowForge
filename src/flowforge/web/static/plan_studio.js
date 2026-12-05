import { apiFetch, esc } from "./api.js";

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

async function fetchRegisteredThreads() {
  const data = await apiFetch("/api/threads").catch(() => ({ threads: [] }));
  return Array.isArray(data.threads) ? data.threads : [];
}

export function createPlanStudio(container, ctx) {
  const state = {
    plans: [],
    templates: [],
    activeSource: { kind: "new", name: "new-plan.json", path: null },
    linkedPlansMdPath: null,
    linkedPhase: null,
    plan: emptyPlan(),
    breakpoints: new Set(),
    selectedIdx: 0,
    editorTab: "form", // "form" | "raw"
    rawText: "",
    validation: { valid: true, error: null },
    dragIdx: null,
  };

  async function validateCurrent() {
    try {
      const res = await apiFetch("/api/plans/validate", {
        method: "POST",
        body: { raw: state.plan },
      });
      state.validation = res;
    } catch (err) {
      state.validation = { valid: false, error: err.message };
    }
    renderValidationBar();
  }

  function syncRawText() {
    state.rawText = JSON.stringify(state.plan, null, 2);
  }

  async function loadBuiltinList() {
    const data = await apiFetch("/api/plans");
    state.plans = data.items || [];
    render();
  }

  async function loadTemplates() {
    const data = await apiFetch("/api/templates");
    state.templates = data.items || [];
  }

  async function openBuiltin(name) {
    const res = await apiFetch(`/api/plans/load?name=${encodeURIComponent(name)}`);
    state.activeSource = { kind: "builtin", name: res.name, path: res.path };
    state.plan = res.raw && Array.isArray(res.raw.units) ? res.raw : emptyPlan();
    state.breakpoints = new Set();
    state.selectedIdx = 0;
    syncRawText();
    await validateCurrent();
    render();
  }

  async function openExternalPath(absPath) {
    const res = await apiFetch(`/api/plans/load?path=${encodeURIComponent(absPath)}`);
    state.activeSource = { kind: "path", name: res.name, path: res.path };
    state.plan = res.raw && Array.isArray(res.raw.units) ? res.raw : emptyPlan();
    state.breakpoints = new Set();
    state.selectedIdx = 0;
    syncRawText();
    await validateCurrent();
    render();
    ctx.toast(`已加载：${res.path}`, "ok");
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

    const [regThreads, convData, modelData] = await Promise.all([
      fetchRegisteredThreads(),
      apiFetch("/api/agy/conversations").catch(() => ({ items: [] })),
      apiFetch("/api/agy/models").catch(() => ({ items: [] })),
    ]);

    const matchedThread = state.linkedPlansMdPath
      ? regThreads.find((t) => t.plans_md === state.linkedPlansMdPath) || null
      : null;

    const threadOpts = regThreads
      .map((t) => {
        const prefix = t.group ? `[${t.group}] ` : "";
        const selected = matchedThread && t.conversation_id === matchedThread.conversation_id ? "selected" : "";
        return `<option value="${esc(t.conversation_id)}" ${selected}>${esc(prefix + t.name)} · ${esc(t.conversation_id.slice(0, 8))}</option>`;
      })
      .join("");
    const convOpts = (convData.items || [])
      .map((c) => `<option value="${esc(c.id)}">${esc(c.id.slice(0, 8))} · ${esc(c.status)} · ${esc(c.title || "(untitled)")}</option>`)
      .join("");
    const modelOpts = (modelData.items || [])
      .map((m) => `<option value="${esc(m.slug)}">${esc(m.label)} (${esc(m.slug)})</option>`)
      .join("");
    const bpDefault = Array.from(state.breakpoints).sort((a, b) => a - b).join(", ");

    ctx.openModal("启动 Run", `
      <form id="launch-run-form" class="stack">
        <div class="alert alert-ok mono">计划：${esc(saved.path)}</div>
        ${regThreads.length ? `
        <label class="field-label">
          快速选择已登记项目（自动填充目标项目路径与 conversation_id）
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
        <label class="field-label">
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
              <option value="">默认配置 (${esc(ctx.meta?.agy?.mode || "agy default")})</option>
              <option value="auto">auto</option>
              <option value="accept-edits">accept-edits</option>
              <option value="plan">plan</option>
            </select>
          </label>
          <label class="field-label" style="flex:1;">
            模型 (--model)
            <select id="launch-model" class="select">
              <option value="">默认配置 (${esc(ctx.meta?.agy?.model || "agy default")})</option>
              ${modelOpts}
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
    const sel = document.getElementById("launch-conv-select");
    const inp = document.getElementById("launch-conv-id");
    if (threadSel) {
      threadSel.onchange = () => {
        const picked = regThreads.find((t) => t.conversation_id === threadSel.value);
        if (picked) {
          projInp.value = picked.cwd || "";
          inp.value = picked.conversation_id || "";
        }
      };
    }
    sel.onchange = () => {
      if (sel.value) inp.value = sel.value;
    };

    document.getElementById("launch-run-form").onsubmit = async (e) => {
      e.preventDefault();
      const bpRaw = document.getElementById("launch-breakpoints").value.trim();
      const pauseAfter = bpRaw
        ? bpRaw.split(",").map((s) => Number(s.trim())).filter((n) => Number.isInteger(n))
        : [];
      const payload = {
        ...(saved.source_kind === "builtin" ? { plan_name: saved.name } : { plan_path: saved.path }),
        project_root: projInp.value.trim(),
        conversation_id: inp.value.trim(),
        pause_after: pauseAfter,
        run_id: document.getElementById("launch-run-id").value.trim() || null,
        overrides: {
          mode: document.getElementById("launch-mode").value || null,
          model: document.getElementById("launch-model").value || null,
          dangerously_skip_permissions: document.getElementById("launch-skip-perms").checked,
        },
      };
      try {
        const res = await apiFetch("/api/runs/start", { method: "POST", body: payload });
        ctx.closeModal();
        ctx.toast(`已启动 Run：${res.run_id}`, "ok");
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
    const currentMd = state.linkedPlansMdPath || "/home/lrk/remote-agy/templates/project/PLANS.md";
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
          PLANS.md 绝对路径（例如 /home/lrk/remote-agy/projects/.../PLANS.md）
          <input id="import-md-path" class="input mono" type="text" required value="${esc(currentMd)}" />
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
        state.activeSource = { kind: "new", name: `${parentName}.json`, path: null };
        state.linkedPlansMdPath = res.plans_md_path;
        state.linkedPhase = res.phase;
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

    const defaultMd = state.linkedPlansMdPath || "/home/lrk/remote-agy/projects/CL/Qwen3VL-LoRA-FT/PLANS.md";
    const matchedThread = regThreads.find((t) => t.plans_md === defaultMd) || null;
    const defaultProj = matchedThread?.cwd || (defaultMd.includes("/") ? defaultMd.slice(0, defaultMd.lastIndexOf("/")) : "");

    const planThreads = regThreads.filter((t) => Boolean(t.plans_md));
    const threadOpts = planThreads
      .map((t) => {
        const prefix = t.group ? `[${t.group}] ` : "";
        const selected = matchedThread && t.conversation_id === matchedThread.conversation_id ? "selected" : "";
        return `<option value="${esc(t.conversation_id)}" ${selected}>${esc(prefix + t.name)} · ${esc(t.conversation_id.slice(0, 8))}</option>`;
      })
      .join("");
    const convOpts = (convData.items || [])
      .map((c) => `<option value="${esc(c.id)}">${esc(c.id.slice(0, 8))} · ${esc(c.status)} · ${esc(c.title || "(untitled)")}</option>`)
      .join("");

    ctx.openModal("同步 / 评审 PLANS.md", `
      <div class="stack">
        ${planThreads.length ? `
        <label class="field-label">
          快速选择已登记项目（自动填充 PLANS.md / 工作目录 / conversation_id）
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
        <label class="field-label">
          项目线程 agy 会话（仅点击「发给项目线程评审」时需要）
          <select id="sync-conv-select" class="select">
            <option value="">-- 从列表选择或下方手动输入 --</option>
            ${convOpts}
          </select>
        </label>
        <input id="sync-conv-id" class="input mono" type="text" value="${esc(matchedThread?.conversation_id || "")}" placeholder="conversation_id（可选）" />
        <div class="row" style="justify-content:flex-end; flex-wrap:wrap; gap:8px;">
          <button id="btn-md-diff" class="btn" type="button">预览 Diff</button>
          <button id="btn-md-review" class="btn" type="button">发给项目线程评审</button>
          <button id="btn-md-write" class="btn btn-primary" type="button">回写 PLANS.md</button>
        </div>
        <div id="sync-md-status" class="muted" style="font-size:12px;"></div>
        <pre id="sync-md-output" class="mono" style="max-height:280px; overflow:auto; padding:10px; border-radius:8px; background:rgba(0,0,0,0.25); white-space:pre-wrap; display:none;"></pre>
        <div id="sync-copy-row" class="row" style="justify-content:flex-end; display:none;">
          <button id="btn-copy-sync-prompt" class="btn btn-sm" type="button">复制重读同步提示词</button>
        </div>
      </div>
    `);

    const threadSel = document.getElementById("sync-thread-select");
    const pathEl = document.getElementById("sync-md-path");
    const phaseEl = document.getElementById("sync-md-phase");
    const projEl = document.getElementById("sync-md-project");
    const selEl = document.getElementById("sync-conv-select");
    const convEl = document.getElementById("sync-conv-id");
    const statusEl = document.getElementById("sync-md-status");
    const outEl = document.getElementById("sync-md-output");
    const copyRow = document.getElementById("sync-copy-row");
    let lastSyncPrompt = "";

    if (threadSel) {
      threadSel.onchange = () => {
        const picked = regThreads.find((t) => t.conversation_id === threadSel.value);
        if (picked) {
          pathEl.value = picked.plans_md || "";
          projEl.value = picked.cwd || "";
          convEl.value = picked.conversation_id || "";
        }
      };
    }
    selEl.onchange = () => {
      if (selEl.value) convEl.value = selEl.value;
    };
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
      try {
        const res = await apiFetch("/api/plans/review-md", {
          method: "POST",
          body: {
            plans_md_path: pathEl.value.trim(),
            phase: phaseEl.value.trim() || null,
            raw: state.plan,
            conversation_id: convId,
            project_root: projEl.value.trim() || null,
            send: true,
          },
        });
        showOutput(
          `评审完成（outcome=${res.outcome}）`,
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
          syncRawText();
          await validateCurrent();
          render();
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
            <label class="row"><input type="radio" name="u-kind" value="prompt" ${isPrompt ? "checked" : ""} /> prompt (agy)</label>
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

        <label class="field-label">
          ${isPrompt ? "prompt（发送给 agy 的完整文本，绝不注入追踪标记）" : "script（完整 Bash 命令行）"}
          <textarea id="f-body" class="textarea">${esc(isPrompt ? (u.prompt || "") : (u.script || ""))}</textarea>
        </label>

        <label class="field-label">
          note（补充备注，留空存为 null）
          <input id="f-note" class="input" type="text" placeholder="null" value="${esc(u.note || "")}" />
        </label>
      </div>
    `;

    const commitField = async () => {
      syncRawText();
      await validateCurrent();
      renderCardsOnly();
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
        syncRawText();
        await validateCurrent();
        render();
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
    listEl.innerHTML = state.plan.units
      .map((u, idx) => {
        const isPrompt = u.prompt !== null && u.prompt !== undefined;
        const bp = state.breakpoints.has(u.id);
        return `
          <div class="unit-card ${idx === state.selectedIdx ? "active" : ""}" draggable="true" data-idx="${idx}">
            <div class="row" style="justify-content:space-between;">
              <div class="row">
                <span class="mono">#${esc(u.id)}</span>
                <span class="badge ${isPrompt ? "badge-prompt" : "badge-script"}">${isPrompt ? "prompt" : "script"}</span>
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
        syncRawText();
        await validateCurrent();
        render();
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
        syncRawText();
        await validateCurrent();
        render();
      };
    });
    listEl.querySelectorAll(".btn-dup").forEach((b) => {
      b.onclick = async () => {
        const idx = Number(b.dataset.idx);
        const maxId = Math.max(0, ...state.plan.units.map((x) => Number(x.id) || 0));
        const clone = { ...state.plan.units[idx], id: maxId + 1 };
        state.plan.units.splice(idx + 1, 0, clone);
        state.selectedIdx = idx + 1;
        syncRawText();
        await validateCurrent();
        render();
      };
    });
    listEl.querySelectorAll(".btn-del").forEach((b) => {
      b.onclick = async () => {
        if (state.plan.units.length <= 1) return;
        const idx = Number(b.dataset.idx);
        const removed = state.plan.units.splice(idx, 1)[0];
        state.breakpoints.delete(removed.id);
        state.selectedIdx = Math.min(state.selectedIdx, state.plan.units.length - 1);
        syncRawText();
        await validateCurrent();
        render();
      };
    });
  }

  function render() {
    const planItems = state.plans
      .map((p) => `
        <div class="list-item ${state.activeSource.kind === "builtin" && state.activeSource.name === p.name ? "active" : ""}" data-name="${esc(p.name)}">
          <div>
            <div class="mono" style="font-size:13px;">${esc(p.name)}</div>
            <div class="muted">${p.unit_count} 单元 · ${p.valid ? "合法" : "格式异常"}</div>
          </div>
          <button class="btn btn-sm btn-ghost del-plan" data-name="${esc(p.name)}" type="button">删</button>
        </div>
      `)
      .join("") || `<p class="muted">runtime/plans/ 暂无计划文件</p>`;

    container.innerHTML = `
      <div class="grid-3">
        <div class="panel">
          <div class="panel-header">
            <h2>计划文件</h2>
            <div class="row">
              <button id="btn-new-plan" class="btn btn-sm" type="button">+ 新建</button>
              <button id="btn-open-path" class="btn btn-sm" type="button">打开路径</button>
              <button id="btn-import-md" class="btn btn-sm" type="button">导入 PLANS.md</button>
            </div>
          </div>
          <div class="panel-body stack">${planItems}</div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <div>
              <h2>步骤卡片列表</h2>
              <p class="muted mono">${esc(state.activeSource.path || "未保存的新建计划")}</p>
              ${state.linkedPlansMdPath ? `<p class="muted mono" style="font-size:11px;">关联 PLANS.md: ${esc(state.linkedPlansMdPath)}${state.linkedPhase ? ` (${esc(state.linkedPhase)})` : ""}</p>` : ""}
            </div>
            <button id="btn-add-unit" class="btn btn-sm btn-primary" type="button">+ 添加单元</button>
          </div>
          <div class="panel-body stack">
            <div id="studio-validation"></div>
            <div id="studio-cards" class="stack"></div>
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
              <button id="btn-launch-run" class="btn btn-sm btn-success" type="button">以此计划启动 Run</button>
            </div>
          </div>
          <div id="studio-detail" class="panel-body"></div>
        </div>
      </div>
    `;

    renderValidationBar();
    renderCardsOnly();
    renderDetailPane();

    container.querySelectorAll(".list-item[data-name]").forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest(".del-plan")) return;
        openBuiltin(el.dataset.name).catch((err) => ctx.toast(err.message, "err"));
      };
    });
    container.querySelectorAll(".del-plan").forEach((btn) => {
      btn.onclick = async () => {
        try {
          await apiFetch(`/api/plans/${encodeURIComponent(btn.dataset.name)}`, { method: "DELETE" });
          await loadBuiltinList();
          ctx.toast(`已删除 ${btn.dataset.name}`, "ok");
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
    });

    container.querySelector("#btn-new-plan").onclick = async () => {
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
      syncRawText();
      await validateCurrent();
      render();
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

  return {
    async init() {
      syncRawText();
      await Promise.all([loadBuiltinList(), loadTemplates()]);
      await validateCurrent();
      render();
    },
    refresh: loadBuiltinList,
    openImportMd(plansMdPath) {
      openImportMdModal(plansMdPath);
    },
  };
}
