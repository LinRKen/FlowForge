/**
 * Stage 4 Classic Git Graph View (with pluggable mode toggle & arbitrary 2-commit diff viewer)
 */
import { apiFetch, esc } from "./api.js?v=78";

const LANE_COLORS = [
  "#2563eb",
  "#16a34a",
  "#ea580c",
  "#9333ea",
  "#0891b2",
  "#db2777",
  "#ca8a04",
  "#4f46e5",
];

function laneColor(idx) {
  return LANE_COLORS[Math.abs(Number(idx || 0)) % LANE_COLORS.length];
}

function renderDiffHtml(patchText) {
  if (!patchText) return `<div class="muted" style="padding:12px;">无文件改动差异</div>`;
  const lines = patchText.split("\n");
  return `<pre class="gg-diff-pre">${lines
    .map((ln) => {
      let cls = "gg-diff-ctx";
      if (ln.startsWith("+++") || ln.startsWith("---") || ln.startsWith("diff --git")) cls = "gg-diff-hdr";
      else if (ln.startsWith("@@")) cls = "gg-diff-hunk";
      else if (ln.startsWith("+")) cls = "gg-diff-add";
      else if (ln.startsWith("-")) cls = "gg-diff-del";
      return `<span class="gg-diff-ln ${cls}">${esc(ln)}</span>`;
    })
    .join("\n")}</pre>`;
}

export function createGitGraphView(container, ctx) {
  const state = {
    projects: [],
    selectedProjectId: "",
    customRepo: "",
    mode: "classic", // Default classic mode (always retained alongside switchable modes)
    graph: null,
    selectedFrom: null,
    selectedTo: null,
    diffData: null,
    loading: false,
    diffLoading: false,
  };

  function repoQueryParams() {
    const params = new URLSearchParams();
    if (state.selectedProjectId) params.set("project_id", state.selectedProjectId);
    else if (state.customRepo.trim()) params.set("repo", state.customRepo.trim());
    params.set("mode", state.mode);
    return params;
  }

  async function loadProjects() {
    const res = await apiFetch("/api/build/projects").catch(() => ({ items: [] }));
    state.projects = Array.isArray(res?.items) ? res.items : [];
  }

  async function loadGraph() {
    state.loading = true;
    render();
    try {
      const qs = repoQueryParams().toString();
      state.graph = await apiFetch(`/api/git/graph?${qs}`);
      if (state.graph?.commits?.length && !state.selectedTo) {
        state.selectedTo = state.graph.commits[0].hash;
      }
    } catch (err) {
      ctx.toast(`Git Graph 加载失败：${err.message}`, "err");
      state.graph = null;
    } finally {
      state.loading = false;
      render();
    }
  }

  async function loadDiff() {
    if (!state.selectedTo) {
      state.diffData = null;
      render();
      return;
    }
    state.diffLoading = true;
    render();
    try {
      const params = repoQueryParams();
      params.delete("mode");
      params.set("to", state.selectedTo);
      if (state.selectedFrom && state.selectedFrom !== state.selectedTo) {
        params.set("from", state.selectedFrom);
      }
      state.diffData = await apiFetch(`/api/git/diff?${params.toString()}`);
    } catch (err) {
      ctx.toast(`Diff 加载失败：${err.message}`, "err");
      state.diffData = null;
    } finally {
      state.diffLoading = false;
      render();
    }
  }

  function renderSvgGraph(graph) {
    const commits = Array.isArray(graph?.commits) ? graph.commits : [];
    if (!commits.length) return `<div class="muted" style="padding:18px;">暂无提交记录</div>`;

    const rowH = 34;
    const laneW = 16;
    const padX = 14;
    const maxLanes = Math.max(1, Number(graph.max_lanes || 1));
    const svgW = padX * 2 + maxLanes * laneW;
    const svgH = commits.length * rowH;

    const indexByHash = new Map();
    commits.forEach((c, i) => indexByHash.set(c.hash, i));

    const edgePaths = [];
    commits.forEach((c, rowIdx) => {
      const x1 = padX + c.lane * laneW;
      const y1 = rowIdx * rowH + rowH / 2;
      for (const edge of c.edges || []) {
        const targetIdx = indexByHash.get(edge.target);
        const x2 = padX + Number(edge.to_lane || 0) * laneW;
        const y2 = targetIdx != null ? targetIdx * rowH + rowH / 2 : svgH;
        const color = laneColor(edge.kind === "merge" ? edge.to_lane : edge.from_lane);
        if (x1 === x2) {
          edgePaths.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${color}" stroke-width="2" />`);
        } else {
          const midY = y1 + rowH * 0.55;
          edgePaths.push(
            `<path d="M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}" fill="none" stroke="${color}" stroke-width="2" />`
          );
        }
      }
    });

    const nodes = commits
      .map((c, rowIdx) => {
        const cx = padX + c.lane * laneW;
        const cy = rowIdx * rowH + rowH / 2;
        const color = laneColor(c.color_idx);
        const isSel = c.hash === state.selectedTo || c.hash === state.selectedFrom;
        return `<circle cx="${cx}" cy="${cy}" r="${isSel ? 5.5 : 4}" fill="${color}" stroke="var(--surface)" stroke-width="1.8" />`;
      })
      .join("");

    const rowsHtml = commits
      .map((c) => {
        const isTo = c.hash === state.selectedTo;
        const isFrom = c.hash === state.selectedFrom;
        const refsHtml = (c.refs || [])
          .map((r) => `<span class="gg-ref gg-ref-${esc(r.kind)}">${esc(r.name)}</span>`)
          .join("");
        const pinLabel = isFrom ? `<span class="badge badge-running">Base (A)</span>` : (isTo ? `<span class="badge badge-ok">Target (B)</span>` : "");
        return `
          <div class="gg-commit-row ${isTo ? "is-to" : ""} ${isFrom ? "is-from" : ""}" data-sha="${esc(c.hash)}" style="height:${rowH}px;">
            <span class="gg-sha mono">${esc(c.short_hash)}</span>
            ${pinLabel}
            ${refsHtml}
            <span class="gg-subject" title="${esc(c.subject)}">${esc(c.subject)}</span>
            <span class="gg-author muted">${esc(c.author)}</span>
            <span class="gg-date muted mono">${esc((c.date || "").slice(0, 10))}</span>
          </div>
        `;
      })
      .join("");

    return `
      <div class="gg-canvas-wrap">
        <svg class="gg-svg" width="${svgW}" height="${svgH}" viewBox="0 0 ${svgW} ${svgH}" aria-hidden="true">
          ${edgePaths.join("")}
          ${nodes}
        </svg>
        <div class="gg-rows">${rowsHtml}</div>
      </div>
    `;
  }

  function render() {
    const g = state.graph;
    const projOpts = [
      `<option value="">当前 FlowForge 仓库</option>`,
      ...state.projects
        .filter((p) => p.local_repo)
        .map((p) => `<option value="${esc(p.project_id)}" ${state.selectedProjectId === p.project_id ? "selected" : ""}>${esc(p.group)} / ${esc(p.name)}</option>`),
    ].join("");

    const modesHtml = (g?.available_modes || [
      { id: "classic", label: "经典模式" },
      { id: "pinned_main", label: "主干左置" },
    ])
      .map(
        (m) => `
          <button type="button" class="btn btn-sm ${state.mode === m.id ? "btn-primary" : "btn-ghost"} gg-mode-btn" data-mode="${esc(m.id)}" title="${esc(m.description || "")}">
            ${esc(m.label)}
          </button>
        `
      )
      .join("");

    const backupsHtml = Array.isArray(g?.pre_merge_refs) && g.pre_merge_refs.length
      ? `<div class="gg-backups-bar">
          <span class="muted" style="font-size:12px;">一键撤销合并备份：</span>
          ${g.pre_merge_refs
            .map(
              (b) => `<button type="button" class="btn btn-xs btn-ghost gg-undo-btn mono" data-ref="${esc(b.ref)}">↩ ${esc(b.ref.replace("refs/flowforge/pre-merge/", ""))} (${esc(b.short_hash)})</button>`
            )
            .join("")}
        </div>`
      : "";

    const diffTitle = state.selectedFrom && state.selectedTo && state.selectedFrom !== state.selectedTo
      ? `跨提交 Diff: ${state.selectedFrom.slice(0, 8)} .. ${state.selectedTo.slice(0, 8)}`
      : state.selectedTo
        ? `单提交详情: ${state.selectedTo.slice(0, 8)}`
        : "点击任意提交查看 Diff（Shift+点击第二个提交可跨提交对比）";

    container.innerHTML = `
      <div class="gg-shell">
        <div class="gg-toolbar">
          <div class="row" style="gap:8px; flex-wrap:wrap; align-items:center;">
            <select id="gg-project-select" class="input" style="width:auto;">${projOpts}</select>
            <input id="gg-custom-repo" class="input mono" type="text" style="width:240px;" placeholder="或输入任意本地 Git 仓库路径..." value="${esc(state.customRepo)}" />
            <button id="gg-refresh-btn" class="btn btn-sm" type="button">刷新</button>
            <div class="row" style="gap:4px;">${modesHtml}</div>
          </div>
          <div class="row" style="gap:8px; align-items:center;">
            ${g ? `<span class="badge">分支: ${esc(g.current_branch)}</span>` : ""}
            ${g ? `<span class="badge ${g.dirty_count > 0 ? "badge-interrupted" : ""}">变更: ${g.dirty_count}</span>` : ""}
            ${g && g.worktrees?.length > 1 ? `<span class="badge">Worktrees: ${g.worktrees.length}</span>` : ""}
            <button id="gg-clear-diff" class="btn btn-sm btn-ghost" type="button">清除双点选</button>
          </div>
        </div>
        ${backupsHtml}
        <div class="gg-split">
          <div class="gg-graph-pane">
            <div class="gg-pane-hint muted">点击提交查看单次改动；<strong>Shift + 点击</strong> 另一提交即可任意跨提交对比 Diff</div>
            ${state.loading ? `<div class="muted" style="padding:18px;">正在加载 Git Graph...</div>` : renderSvgGraph(g)}
          </div>
          <div class="gg-diff-pane">
            <div class="gg-diff-header">
              <strong class="mono" style="font-size:12.5px;">${esc(diffTitle)}</strong>
              ${state.diffData?.files?.length ? `<span class="badge">${state.diffData.files.length} 个文件</span>` : ""}
            </div>
            ${state.diffLoading
              ? `<div class="muted" style="padding:14px;">正在计算 Diff...</div>`
              : state.diffData
                ? `<div class="gg-diff-stat mono">${esc(state.diffData.stat || "")}</div>${renderDiffHtml(state.diffData.patch)}`
                : `<div class="muted" style="padding:16px;">在左侧选择提交节点即可查看差异。</div>`}
          </div>
        </div>
      </div>
    `;

    container.querySelector("#gg-project-select")?.addEventListener("change", (e) => {
      state.selectedProjectId = e.target.value;
      state.selectedFrom = null;
      state.selectedTo = null;
      state.diffData = null;
      loadGraph().then(() => loadDiff());
    });
    const repoInp = container.querySelector("#gg-custom-repo");
    if (repoInp) {
      repoInp.onchange = (e) => {
        state.customRepo = e.target.value;
        state.selectedProjectId = "";
        state.selectedFrom = null;
        state.selectedTo = null;
        loadGraph().then(() => loadDiff());
      };
    }
    container.querySelector("#gg-refresh-btn")?.addEventListener("click", () => loadGraph().then(() => loadDiff()));
    container.querySelector("#gg-clear-diff")?.addEventListener("click", () => {
      state.selectedFrom = null;
      loadDiff();
    });
    container.querySelectorAll(".gg-mode-btn").forEach((btn) => {
      btn.onclick = () => {
        state.mode = btn.dataset.mode || "classic";
        loadGraph();
      };
    });
    container.querySelectorAll(".gg-commit-row").forEach((row) => {
      row.onclick = (e) => {
        const sha = row.dataset.sha;
        if (!sha) return;
        if (e.shiftKey && state.selectedTo && state.selectedTo !== sha) {
          state.selectedFrom = state.selectedTo;
          state.selectedTo = sha;
        } else {
          state.selectedFrom = null;
          state.selectedTo = sha;
        }
        loadDiff();
      };
    });
    container.querySelectorAll(".gg-undo-btn").forEach((btn) => {
      btn.onclick = async () => {
        const ref = btn.dataset.ref;
        if (!ref || !window.confirm(`确认将主分支恢复到合并前备份 ${ref}？`)) return;
        try {
          await apiFetch("/api/git/action", {
            method: "POST",
            body: {
              project_id: state.selectedProjectId || undefined,
              repo: state.customRepo || undefined,
              action: "undo_merge",
              backup_ref: ref,
            },
          });
          ctx.toast(`已恢复到 ${ref}`, "ok");
          await loadGraph();
          await loadDiff();
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
    });
  }

  return {
    async init() {
      await loadProjects();
    },
    async onActivate() {
      await loadProjects();
      await loadGraph();
      await loadDiff();
    },
    onDeactivate() {},
  };
}
