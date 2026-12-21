/**
 * Stage 4 Build Projects, Sandbox Tiers (S0-S4), Worktrees (B2-B5) & Managed BG Processes (S2) View
 */
import { apiFetch, esc } from "./api.js?v=78";

function sandboxBadgeHtml(tier) {
  const t = String(tier || "workspace").toLowerCase();
  if (t === "host") {
    return `<span class="badge badge-sandbox-host" title="无沙盒限制（直接宿主机权限）">⚠ Host 无沙盒</span>`;
  }
  if (t === "strict") {
    return `<span class="badge badge-sandbox-strict" title="隐藏敏感凭证与 /mnt/c">🔒 Strict 沙盒</span>`;
  }
  return `<span class="badge badge-sandbox-ws" title="单层 bwrap：全盘只读，仅工作区与当前引擎状态可写">🛡 Workspace 沙盒</span>`;
}

export function createBuildView(container, ctx) {
  const state = {
    projects: [],
    selectedId: null,
    detail: null,
    presets: [],
    bwrapAvailable: false,
    bgProcesses: [],
  };

  async function refresh() {
    const [wfRes, listRes, bgRes] = await Promise.all([
      apiFetch("/api/build/workflows").catch(() => ({ presets: [], bwrap_available: false })),
      apiFetch("/api/build/projects").catch(() => ({ items: [] })),
      apiFetch("/api/bg-processes").catch(() => ({ items: [] })),
    ]);
    state.presets = Array.isArray(wfRes?.presets) ? wfRes.presets : [];
    state.bwrapAvailable = Boolean(wfRes?.bwrap_available);
    state.projects = Array.isArray(listRes?.items) ? listRes.items : [];
    state.bgProcesses = Array.isArray(bgRes?.items) ? bgRes.items : [];
    if (state.selectedId && !state.projects.some((p) => p.project_id === state.selectedId)) {
      state.selectedId = null;
      state.detail = null;
    }
    if (!state.selectedId && state.projects.length > 0) {
      state.selectedId = state.projects[0].project_id;
    }
    if (state.selectedId) {
      state.detail = await apiFetch(`/api/build/projects/${encodeURIComponent(state.selectedId)}`).catch(() => null);
    }
    render();
  }

  function openBootstrapModal() {
    const wfOpts = (state.presets.length ? state.presets : [{ id: "github-flow", label: "GitHub Flow" }])
      .map((p) => `<option value="${esc(p.id)}">${esc(p.label)}</option>`)
      .join("");
    ctx.openModal(
      "0-Token 快速接入 Build 项目",
      `<div class="stack" style="gap:10px;">
        <p class="muted" style="font-size:12.5px; margin:0;">确定性扫描本地/远端仓库并生成 <code class="mono">project.json</code> 与 Vault 骨架，消耗 <strong>0 LLM Token</strong>。</p>
        <div class="row" style="gap:8px;">
          <input id="bf-name" class="input" placeholder="项目名称（如 FlowForge）" style="flex:1;" />
          <input id="bf-group" class="input" placeholder="分组（如 CL / default）" value="default" style="width:140px;" />
        </div>
        <input id="bf-local-repo" class="input mono" placeholder="本地 Git 仓库绝对路径（可选）" />
        <div class="row" style="gap:8px;">
          <input id="bf-remote-host" class="input mono" placeholder="远端 SSH 主机（如 955，可选）" style="width:180px;" />
          <input id="bf-remote-cwd" class="input mono" placeholder="远端项目目录（可选）" style="flex:1;" />
        </div>
        <div class="row" style="gap:8px;">
          <select id="bf-workflow" class="input" style="flex:1;">${wfOpts}</select>
          <select id="bf-sandbox" class="input" style="width:170px;">
            <option value="workspace">Workspace 沙盒（默认）</option>
            <option value="strict">Strict 严格沙盒</option>
            <option value="host">Host 无沙盒</option>
          </select>
        </div>
        <div class="row" style="justify-content:flex-end; gap:8px;">
          <button id="bf-cancel" class="btn btn-sm btn-ghost" type="button">取消</button>
          <button id="bf-submit" class="btn btn-sm btn-primary" type="button">立即接入</button>
        </div>
      </div>`
    );
    document.getElementById("bf-cancel")?.addEventListener("click", ctx.closeModal);
    document.getElementById("bf-submit")?.addEventListener("click", async () => {
      const name = document.getElementById("bf-name")?.value.trim();
      if (!name) {
        ctx.toast("请输入项目名称", "err");
        return;
      }
      try {
        const res = await apiFetch("/api/build/projects/bootstrap", {
          method: "POST",
          body: {
            name,
            group: document.getElementById("bf-group")?.value.trim() || "default",
            local_repo: document.getElementById("bf-local-repo")?.value.trim() || null,
            remote_host: document.getElementById("bf-remote-host")?.value.trim() || null,
            remote_cwd: document.getElementById("bf-remote-cwd")?.value.trim() || null,
            git_workflow: document.getElementById("bf-workflow")?.value || "github-flow",
            sandbox_tier: document.getElementById("bf-sandbox")?.value || "workspace",
          },
        });
        state.selectedId = res.project?.project_id || null;
        ctx.closeModal();
        ctx.toast(`项目 ${name} 接入完成（消耗 0 token）`, "ok");
        await refresh();
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    });
  }

  function render() {
    const proj = state.detail?.project || null;
    const wts = Array.isArray(state.detail?.worktrees) ? state.detail.worktrees : [];
    const activeWts = wts.filter((w) => w.status === "active");

    const listHtml = state.projects.length
      ? state.projects
          .map(
            (p) => `
            <button type="button" class="build-proj-item ${p.project_id === state.selectedId ? "active" : ""}" data-pid="${esc(p.project_id)}">
              <div class="row" style="justify-content:space-between; width:100%;">
                <strong>${esc(p.name)}</strong>
                <span class="badge">${esc(p.mode)}</span>
              </div>
              <div class="row" style="gap:6px; margin-top:4px; flex-wrap:wrap;">
                <span class="muted" style="font-size:11px;">${esc(p.group)}</span>
                ${sandboxBadgeHtml(p.sandbox_tier)}
              </div>
            </button>
          `
          )
          .join("")
      : `<div class="muted" style="padding:16px; font-size:12.5px;">暂无 Build 项目，点击「0-Token 接入项目」快速创建。</div>`;

    const detailHtml = proj
      ? `
        <div class="stack" style="gap:14px;">
          <div class="build-card">
            <div class="row" style="justify-content:space-between; flex-wrap:wrap; gap:8px;">
              <div>
                <h2 style="margin:0;">${esc(proj.name)}</h2>
                <div class="muted mono" style="font-size:11.5px; margin-top:2px;">${esc(proj.local_repo || proj.remote_cwd || proj.vault_dir)}</div>
              </div>
              <div class="row" style="gap:8px; align-items:center;">
                ${sandboxBadgeHtml(proj.sandbox_tier)}
                <button id="bd-main-thread" class="btn btn-sm" type="button">打开项目主线</button>
                <button id="bd-open-term" class="btn btn-sm" type="button">打开终端</button>
                <button id="bd-open-git" class="btn btn-sm btn-primary" type="button">打开 Git Graph</button>
              </div>
            </div>
            ${proj.git_workflow === "git-flow" ? `<label style="display:block;margin-top:10px;">批准检查（每行一条）
              <textarea id="bd-approved-checks" class="input mono" rows="4" style="width:100%;">${esc((proj.verify_commands || []).join("\n"))}</textarea>
              </label><button id="bd-save-checks" type="button" class="btn btn-sm">保存检查目录</button>` : ""}
            <div class="build-kv-row" style="margin-top:12px;">
              <label>沙盒等级
                <select id="bd-sandbox-sel" class="input" style="width:auto;">
                  <option value="workspace" ${proj.sandbox_tier === "workspace" ? "selected" : ""}>workspace (默认)</option>
                  <option value="strict" ${proj.sandbox_tier === "strict" ? "selected" : ""}>strict (隐藏凭证)</option>
                  <option value="host" ${proj.sandbox_tier === "host" ? "selected" : ""}>host (无沙盒)</option>
                </select>
              </label>
              <label>Push 策略
                <select id="bd-push-sel" class="input" style="width:auto;">
                  <option value="feature_auto" ${proj.push_policy === "feature_auto" ? "selected" : ""}>feature_auto (特性自动 / main 需确认)</option>
                  <option value="main_auto" ${proj.push_policy === "main_auto" ? "selected" : ""}>main_auto (含 main 自动推)</option>
                </select>
              </label>
              <label>Git 工作流
                <span class="badge">${esc(proj.git_workflow)}</span>
              </label>
            </div>
          </div>

          <div class="build-card">
            <div class="row" style="justify-content:space-between; align-items:center; margin-bottom:8px;">
              <h3 style="margin:0;">隔离 Worktree 并行分支（${activeWts.length} / ${proj.max_worktrees}）</h3>
              <button id="bd-new-wt" class="btn btn-sm btn-primary" type="button">+ 新建开发任务</button>
            </div>
            ${wts.length
              ? wts
                  .map(
                    (w) => `
                  <div class="build-wt-row">
                    <div>
                      <strong class="mono">${esc(w.branch)}</strong>
                      <span class="badge">${esc(w.status)}</span>
                      <div class="muted mono" style="font-size:11px;">${esc(w.path)}</div>
                    </div>
                    <div class="row" style="gap:6px;">
                      ${w.thread || (w.status === "active" && w.exists) ? `<button class="btn btn-xs bd-wt-thread" data-wt="${esc(w.id)}" type="button">打开任务对话</button>` : ""}
                      ${proj.git_workflow === "git-flow" && w.status === "active" ? (proj.verify_commands || []).map((cmd, index) => `
                        <label class="muted"><input type="checkbox" data-check="${index}" /> ${esc(cmd)}</label>`).join("") : ""}
                      ${w.status === "active"
                        ? `<button class="btn btn-xs btn-primary bd-wt-merge" data-wt="${esc(w.id)}" type="button">验收并合并</button>
                           <button class="btn btn-xs btn-ghost bd-wt-discard" data-wt="${esc(w.id)}" type="button">丢弃</button>`
                        : w.push_error && proj.git_workflow === "git-flow"
                          ? `<button class="btn btn-xs bd-wt-merge" data-wt="${esc(w.id)}" data-retry="true" type="button">重试推送</button>`
                        : w.backup_ref && proj.git_workflow !== "git-flow"
                          ? `<button class="btn btn-xs btn-ghost bd-wt-undo" data-ref="${esc(w.backup_ref)}" type="button">↩ 一键撤销合并</button>`
                          : ""}
                    </div>
                  </div>
                `
                  )
                  .join("")
              : `<div class="muted" style="font-size:12.5px;">暂无 Worktree 记录</div>`}
          </div>

          <div class="build-card">
            <div class="row" style="justify-content:space-between; align-items:center; margin-bottom:8px;">
              <h3 style="margin:0;">托管后台服务（S2 沙盒外长驻进程）</h3>
              <span class="muted" style="font-size:11.5px;">bwrap 可用: ${state.bwrapAvailable ? "✓ 是" : "✗ 否"}</span>
            </div>
            ${state.bgProcesses.length
              ? state.bgProcesses
                  .map(
                    (p) => `
                  <div class="build-wt-row">
                    <div>
                      <strong>${esc(p.name)}</strong> <span class="badge">${esc(p.status)}</span>
                      <span class="mono muted" style="font-size:11px;">pid=${esc(p.pid)} · ${esc(p.command)}</span>
                    </div>
                    ${p.alive ? `<button class="btn btn-xs btn-ghost bd-bg-stop" data-bg="${esc(p.id)}" type="button">停止</button>` : ""}
                  </div>
                `
                  )
                  .join("")
              : `<div class="muted" style="font-size:12.5px;">当前无运行中的托管后台服务</div>`}
          </div>
        </div>
      `
      : `<div class="muted" style="padding:24px;">请从左侧选择或新建一个 Build 项目。</div>`;

    container.innerHTML = `
      <div class="build-shell">
        <aside class="build-sidebar">
          <div class="row" style="justify-content:space-between; align-items:center; margin-bottom:10px;">
            <strong>Build 项目</strong>
            <button id="bd-bootstrap-btn" class="btn btn-xs btn-primary" type="button">+ 0-Token 接入</button>
          </div>
          <div class="stack" style="gap:6px;">${listHtml}</div>
        </aside>
        <section class="build-main">${detailHtml}</section>
      </div>
    `;

    container.querySelector("#bd-bootstrap-btn")?.addEventListener("click", openBootstrapModal);
    container.querySelectorAll(".build-proj-item").forEach((btn) => {
      btn.onclick = async () => {
        state.selectedId = btn.dataset.pid;
        await refresh();
      };
    });
    if (proj) {
      container.querySelector("#bd-open-term")?.addEventListener("click", () => {
        ctx.openTerminalDrawer?.({ cwd: proj.local_repo || proj.vault_dir, remoteHost: proj.remote_host || "" });
      });
      container.querySelector("#bd-open-git")?.addEventListener("click", () => {
        ctx.switchView?.("git");
      });
      const patchField = async (patch) => {
        await apiFetch(`/api/build/projects/${encodeURIComponent(proj.project_id)}`, {
          method: "PATCH",
          body: patch,
        });
        ctx.toast("Build 项目设置已更新", "ok");
        await refresh();
      };
      container.querySelector("#bd-sandbox-sel")?.addEventListener("change", (e) => patchField({ sandbox_tier: e.target.value }).catch((err) => ctx.toast(err.message, "err")));
      container.querySelector("#bd-push-sel")?.addEventListener("change", (e) => patchField({ push_policy: e.target.value }).catch((err) => ctx.toast(err.message, "err")));

      container.querySelector("#bd-save-checks")?.addEventListener("click", () => {
        const verify_commands = container.querySelector("#bd-approved-checks").value.split("\n").map((cmd) => cmd.trim()).filter(Boolean);
        patchField({ verify_commands }).catch((err) => ctx.toast(err.message, "err"));
      });

      const projectUrl = `/api/build/projects/${encodeURIComponent(proj.project_id)}`;
      const openThread = (url) => async () => {
        try {
          const { thread } = await apiFetch(url, { method: "POST" });
          await ctx.openConversationInChat(thread.conversation_id);
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
      container.querySelector("#bd-main-thread").onclick = openThread(`${projectUrl}/thread`);
      container.querySelectorAll(".bd-wt-thread").forEach((btn) => {
        btn.onclick = openThread(`${projectUrl}/worktrees/${encodeURIComponent(btn.dataset.wt)}/thread`);
      });

      container.querySelector("#bd-new-wt")?.addEventListener("click", async (ev) => {
        const task = window.prompt("输入开发任务名称：");
        if (!task || !task.trim()) return;
        ev.currentTarget.disabled = true;
        try {
          const { thread } = await apiFetch(`${projectUrl}/worktrees`, {
            method: "POST",
            body: { task: task.trim() },
          });
          await ctx.openConversationInChat(thread.conversation_id);
        } catch (err) {
          ctx.toast(err.message, "err");
          await refresh();
        }
      });

      container.querySelectorAll(".bd-wt-merge").forEach((btn) => {
        btn.onclick = async () => {
          const wtId = btn.dataset.wt;
          const selected_checks = Array.from(btn.closest(".build-wt-row").querySelectorAll("input[data-check]:checked"))
            .map((check) => proj.verify_commands[Number(check.dataset.check)]);
          if (proj.git_workflow === "git-flow" && !btn.dataset.retry && !selected_checks.length) {
            ctx.toast("请选择至少一项批准检查", "warn");
            return;
          }
          btn.disabled = true;
          try {
            const res = await apiFetch(`/api/build/projects/${encodeURIComponent(proj.project_id)}/worktrees/${encodeURIComponent(wtId)}/merge`, {
              method: "POST",
              body: { run_verify: true, selected_checks },
            });
            if (res.push?.ok === false) ctx.toast("本地已合并；远端推送失败：" + res.push.error, "warn");
            else ctx.toast(res.ok ? `已通过验收并合并 (${res.merged_sha?.slice(0, 8)})` : "验收门禁未通过", res.ok ? "ok" : "warn");
            if (res.thread_warning) ctx.toast(res.thread_warning, "warn");
            await refresh();
          } catch (err) {
            ctx.toast(err.message, "err");
            await refresh();
          }
        };
      });

      container.querySelectorAll(".bd-wt-discard").forEach((btn) => {
        btn.onclick = async () => {
          const wtId = btn.dataset.wt;
          if (!window.confirm(`确认丢弃 Worktree ${wtId}？`)) return;
          try {
            const res = await apiFetch(`/api/build/projects/${encodeURIComponent(proj.project_id)}/worktrees/${encodeURIComponent(wtId)}/discard`, {
              method: "POST",
              body: {},
            });
            ctx.toast(res.monitor_warning || `已丢弃 ${wtId}`, res.monitor_warning ? "warn" : "ok");
            await refresh();
          } catch (err) {
            ctx.toast(err.message, "err");
          }
        };
      });

      container.querySelectorAll(".bd-wt-undo").forEach((btn) => {
        btn.onclick = async () => {
          const ref = btn.dataset.ref;
          if (!ref || !window.confirm(`确认恢复到合并前备份 ${ref}？`)) return;
          try {
            await apiFetch(`/api/build/projects/${encodeURIComponent(proj.project_id)}/worktrees/undo-merge`, {
              method: "POST",
              body: { backup_ref: ref },
            });
            ctx.toast("已一键撤销合并", "ok");
            await refresh();
          } catch (err) {
            ctx.toast(err.message, "err");
          }
        };
      });

      container.querySelectorAll(".bd-bg-stop").forEach((btn) => {
        btn.onclick = async () => {
          const bgId = btn.dataset.bg;
          try {
            await apiFetch(`/api/bg-processes/${encodeURIComponent(bgId)}/stop`, { method: "POST", body: {} });
            ctx.toast("已停止后台服务", "ok");
            await refresh();
          } catch (err) {
            ctx.toast(err.message, "err");
          }
        };
      });
    }
  }

  return {
    async init() {},
    async selectProject(projectId) {
      state.selectedId = projectId;
      await refresh();
    },
    async onActivate() {
      await refresh();
    },
    onDeactivate() {},
  };
}
