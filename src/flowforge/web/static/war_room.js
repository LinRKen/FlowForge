import { apiFetch, esc, harnessBadgeHtml, harnessIconHtml } from "./api.js";

const ROOM_STATUS_LABELS = {
  idle: { text: "空闲", cls: "badge-unknown" },
  running: { text: "协作中", cls: "badge-running" },
  waiting_user: { text: "待人类决策", cls: "badge-paused" },
  paused: { text: "已暂停", cls: "badge-paused" },
  completed: { text: "本轮完成", cls: "badge-done" },
  archived: { text: "已归档", cls: "badge-unknown" },
  failed: { text: "异常", cls: "badge-failed" },
};

const TASK_STATUS_META = {
  pending: { text: "待启动", cls: "badge-unknown" },
  in_progress: { text: "进行中", cls: "badge-running" },
  waiting_user: { text: "待决策", cls: "badge-paused" },
  blocked: { text: "阻塞打回", cls: "badge-failed" },
  done: { text: "已完成", cls: "badge-done" },
  failed: { text: "失败", cls: "badge-failed" },
};

function roomMemberRoleKind(room, member, explicitRole = "") {
  if (explicitRole === "lead" || member === room?.lead) return "lead";
  const coLeads = Array.isArray(room?.co_leads) ? room.co_leads : [];
  if (explicitRole === "co_lead" || coLeads.includes(member)) return "co_lead";
  return "owner";
}

function roomMemberRoleClass(roleKind) {
  if (roleKind === "lead") return "is-lead";
  if (roleKind === "co_lead") return "is-co-lead";
  return "is-owner";
}

function roomMemberRoleLabel(roleKind) {
  if (roleKind === "lead") return "主责 Lead";
  if (roleKind === "co_lead") return "协作 Lead";
  return "Owner";
}

export function roomStatusBadgeHtml(status) {
  const m = ROOM_STATUS_LABELS[status] || { text: status || "空闲", cls: "badge-unknown" };
  return `<span class="badge ${m.cls}">${esc(m.text)}</span>`;
}

export function renderRoomHeaderHtml(room, spec, toggleBtnHtml, monitorPillHtml = "") {
  const r = room || {};
  const stMeta = ROOM_STATUS_LABELS[r.status] || ROOM_STATUS_LABELS.idle;
  const activeMembers = Array.isArray(r.active_members) ? r.active_members : [];
  const activeText = activeMembers.length ? ` · ${activeMembers.length} 活跃` : "";
  const activeTitle = activeMembers.length ? `活跃成员：${activeMembers.join(", ")}` : stMeta.text;
  const isArchived = r.status === "archived";
  const isRunning = r.status === "running" || activeMembers.length > 0;
  const isPaused = r.status === "paused";
  const roomTitle = r.title || r.room_id || "作战群";
  const roomTitleTip = r.room_id && r.title ? `${r.title} (${r.room_id})` : roomTitle;

  return `
    <div class="room-header-main">
      ${toggleBtnHtml}
      <h2 class="room-header-title" title="${esc(roomTitleTip)}">${esc(roomTitle)}</h2>
      ${r.group ? `<span class="badge badge-unknown">${esc(r.group)}</span>` : ""}
      <span class="badge ${stMeta.cls} room-status-pill" title="${esc(activeTitle)}">${esc(stMeta.text)}${esc(activeText)}</span>
      <span class="badge badge-unknown mono" title="自动路由跳数预算">${esc(String(r.auto_hops_used || 0))}/${esc(String(r.max_auto_hops || 16))} 跳</span>
    </div>
    <div class="room-header-actions">
      <label class="ag-perm-chip" title="V1 默认严格星型；开启后允许 Owner 间点对点只读澄清 (最多 2 跳)">
        <input id="wb-room-clarify-toggle" type="checkbox" ${r.allow_peer_clarify ? "checked" : ""} ${isArchived ? "disabled" : ""} />
        <span>允许点对点澄清</span>
      </label>
      ${r.group ? `<button id="wb-room-bb-btn" class="btn btn-sm btn-ghost" type="button">黑板</button>` : ""}
      ${monitorPillHtml}
      <button id="wb-room-settings-btn" class="btn btn-sm btn-ghost" type="button" ${isArchived ? "disabled" : ""}>群设置</button>
      <button id="wb-room-spec-btn" class="btn btn-sm btn-ghost" type="button" ${isArchived ? "disabled" : ""}>编辑 Spec</button>
      ${!isArchived && isRunning ? `<button id="wb-room-pause-btn" class="btn btn-sm btn-warn" type="button">暂停</button>` : ""}
      ${!isArchived && isPaused ? `<button id="wb-room-resume-btn" class="btn btn-sm btn-primary" type="button">恢复</button>` : ""}
      ${!isArchived ? `<button id="wb-room-sync-btn" class="btn btn-sm" type="button" ${isRunning ? "disabled" : ""} title="将阶段结论精炼写回主线台账，作战群保持开启可继续讨论">同步回主线</button>` : ""}
      ${!isArchived ? `<button id="wb-room-archive-btn" class="btn btn-sm btn-ghost" type="button" ${isRunning ? "disabled" : ""} title="将结论 Squash Merge 回主线并归档（归档后作战群变为只读）">归档</button>` : `<span class="badge badge-done">只读归档</span>`}
      <button id="wb-room-delete-btn" class="btn btn-sm btn-ghost" type="button" ${isRunning ? "disabled" : ""} title="删除作战群及其隔离分支会话（不影响主线台账）">删除</button>
    </div>
  `;
}

export function bindRoomHeaderEvents(hdr, actions) {
  hdr.querySelector("#wb-toggle-sidebar")?.addEventListener("click", actions.onToggleSidebar);
  const clarifyEl = hdr.querySelector("#wb-room-clarify-toggle");
  if (clarifyEl) {
    clarifyEl.onchange = () => actions.onToggleClarify(Boolean(clarifyEl.checked));
  }
  hdr.querySelector("#wb-room-bb-btn")?.addEventListener("click", actions.onOpenBlackboard);
  hdr.querySelector("#wb-room-monitors-btn")?.addEventListener("click", actions.onOpenMonitors);
  hdr.querySelector("#wb-room-settings-btn")?.addEventListener("click", actions.onOpenSettings);
  hdr.querySelector("#wb-room-spec-btn")?.addEventListener("click", actions.onOpenSpec);
  hdr.querySelector("#wb-room-pause-btn")?.addEventListener("click", actions.onPause);
  hdr.querySelector("#wb-room-resume-btn")?.addEventListener("click", actions.onResume);
  hdr.querySelector("#wb-room-sync-btn")?.addEventListener("click", actions.onSync);
  hdr.querySelector("#wb-room-archive-btn")?.addEventListener("click", actions.onArchive);
  hdr.querySelector("#wb-room-delete-btn")?.addEventListener("click", actions.onDelete);
}

export function renderRoomSpecBarHtml(room, spec, collapsed) {
  const r = room || {};
  const s = spec || {};
  const tasks = Array.isArray(s.tasks) ? s.tasks : [];
  const constraints = Array.isArray(s.constraints) ? s.constraints : [];
  const doneCnt = tasks.filter((t) => t.status === "done").length;

  const taskCards = tasks.length
    ? `<div class="room-task-grid">
        ${tasks.map((t) => {
          const st = TASK_STATUS_META[t.status] || TASK_STATUS_META.pending;
          const deps = Array.isArray(t.depends_on) && t.depends_on.length ? `依赖: ${t.depends_on.join(", ")}` : "";
          const prods = Array.isArray(t.artifacts_produced) && t.artifacts_produced.length
            ? t.artifacts_produced.map((a) => `<code class="mono">${esc(a)}</code>`).join(" ")
            : (Array.isArray(t.artifacts_expected) && t.artifacts_expected.length
              ? `<span class="muted">预期: ${esc(t.artifacts_expected.join(", "))}</span>`
              : "");
          return `
            <div class="room-task-card status-${esc(t.status || "pending")}">
              <div class="row" style="justify-content:space-between; gap:6px;">
                <span class="mono" style="font-weight:600; font-size:12px;">[${esc(t.id)}] ${esc(t.title || "")}</span>
                <span class="badge ${st.cls}">${esc(st.text)}</span>
              </div>
              <div class="muted" style="font-size:11.5px; margin-top:4px;">
                <span>Owner: <b>${esc(t.owner || "-")}</b></span>
                ${deps ? ` · <span>${esc(deps)}</span>` : ""}
              </div>
              ${prods ? `<div class="room-task-artifacts">${prods}</div>` : ""}
              ${t.blocker ? `<div class="room-task-blocker">${esc(t.blocker)}</div>` : ""}
            </div>
          `;
        }).join("")}
      </div>`
    : `<div class="muted" style="font-size:12px;">暂无结构化子任务，可在输入框向 Lead 下达目标自动拆解，或点击右上角「编辑 Spec」。</div>`;

  return `
    <div class="room-spec-bar">
      <div class="room-spec-head">
        <div class="row" style="gap:8px; min-width:0; flex:1;">
          <button id="wb-room-spec-toggle" class="btn btn-sm btn-ghost" type="button">${collapsed ? "▸" : "▾"} Spec & 产物 (${doneCnt}/${tasks.length})</button>
          <span class="muted" style="font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;" title="${esc(s.goal || "")}">${esc(s.goal || "未设置明确目标")}</span>
        </div>
        <div class="row" style="gap:4px;">
          ${(r.members || []).map((m) => {
            const rk = roomMemberRoleKind(r, m);
            return `<span class="room-name-block ${roomMemberRoleClass(rk)}" title="${roomMemberRoleLabel(rk)}">${esc(m)}</span>`;
          }).join("")}
        </div>
      </div>
      ${collapsed ? "" : `
        <div class="room-spec-body">
          ${constraints.length ? `<div class="muted" style="font-size:12px; margin-bottom:6px;">约束：${constraints.map((c) => esc(c)).join("；")}</div>` : ""}
          ${taskCards}
        </div>
      `}
    </div>
  `;
}

const SYS_KIND_LABELS = {
  completed: "本轮收敛",
  checkpoint_synced: "阶段同步",
  archived: "已归档",
  room_created: "建群",
  paused: "已暂停",
  resumed: "已恢复",
  member_stopped: "已停止",
  branch_rollover: "会话滚动",
  watchdog_alert: "巡检告警",
  watchdog_done: "实验完赛",
  spec_updated: "Spec 更新",
  room_settings_updated: "设置更新",
  task_dag_triggered: "DAG 触发",
  fact_mismatch_blocked: "事实冲突打回",
  cross_room_conflict: "跨群写冲突",
  verify_limit_reached: "对账上限",
  circuit_breaker: "跳数熔断",
  question_gate: "等待决策",
  question_answered: "已决策",
  question_skipped: "已取消",
};

function sysKindStyle(kind) {
  if (kind === "fact_mismatch_blocked" || kind === "cross_room_conflict" || kind === "verify_limit_reached" || kind === "circuit_breaker" || kind === "member_stopped" || kind === "watchdog_alert" || kind === "error") return "warn";
  if (kind === "task_dag_triggered" || kind === "completed" || kind === "checkpoint_synced" || kind === "archived" || kind === "watchdog_done") return "ok";
  if (kind === "question_gate" || kind === "question_answered") return "gate";
  return "info";
}

function stripFfaQuestionsFallback(rawText) {
  return String(rawText ?? "")
    .replace(/(`{3,})(?:ffa-question|ffa_question|ffa-options)[ \t]*\r?\n[\s\S]*?\1/gi, "")
    .trim();
}

export function renderRoomTimelineHtml(room, spec, timeline, liveMembers, renderMarkdownFn, questionHelpers = null, options = null) {
  const events = Array.isArray(timeline) ? timeline : [];
  const omitLive = Boolean(options?.omitLive);
  const visibleLimit = Number(options?.visibleLimit || 0);
  const parts = [];

  if (events.length === 0) {
    parts.push(`<div class="muted" style="padding:28px 0; text-align:center;">作战群已就绪：直接发送指令将默认路由给 Lead（<code>${esc(room?.lead || "")}</code>），或输入 <code>@成员名</code> 点名唤醒。</div>`);
  }

  const extractQ = questionHelpers?.extractFfaQuestions
    || ((rawText) => ({ cleanedText: stripFfaQuestionsFallback(rawText), questionSets: [] }));
  const parseQBlock = questionHelpers?.parseFfaQuestionBlock || null;
  const renderQCard = questionHelpers?.renderQuestionCardHtml || null;

  const agentParsed = new Map();
  for (let i = 0; i < events.length; i += 1) {
    const ev = events[i];
    if (!ev || ev.type !== "agent") continue;
    const parsed = extractQ(ev.content || "");
    const qSets = Array.isArray(parsed?.questionSets) ? [...parsed.questionSets] : [];
    if (qSets.length === 0 && Array.isArray(ev.questions) && ev.questions.length > 0 && parseQBlock) {
      const fb = parseQBlock(JSON.stringify(ev.questions));
      if (fb && Array.isArray(fb.questions) && fb.questions.length > 0) {
        qSets.push(fb);
      }
    }
    agentParsed.set(i, {
      cleanedText: String(parsed?.cleanedText ?? "").trim(),
      questionSets: qSets,
    });
  }

  const answeredMap = new Map();
  const hiddenSysIndices = new Set();
  for (let i = 0; i < events.length; i += 1) {
    const info = agentParsed.get(i);
    if (!info || info.questionSets.length === 0) continue;
    for (let j = i + 1; j < events.length; j += 1) {
      if (agentParsed.get(j)?.questionSets?.length > 0) break;
      const cand = events[j];
      if (cand?.type === "system" && cand.kind === "question_answered" && !hiddenSysIndices.has(j)) {
        const rawAns = typeof cand.answer === "string" && cand.answer.trim()
          ? cand.answer.trim()
          : String(cand.content || "").replace(/^人类已确认决策，回传给\s*`[^`]+`[：:]\s*\r?\n?/, "").trim();
        answeredMap.set(i, rawAns);
        hiddenSysIndices.add(j);
        break;
      }
    }
  }

  const userAvatarSvg = `<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>`;

  const startIdx = visibleLimit > 0 && events.length > visibleLimit ? events.length - visibleLimit : 0;
  if (startIdx > 0) {
    parts.push(`
      <div class="ag-load-older-bar">
        <button class="btn btn-sm ag-load-older-btn" data-load-older="room" type="button">显示更早消息（还有 ${startIdx} 条，点击加载 +40 条）</button>
        <button class="btn btn-sm btn-ghost ag-load-all-btn" data-load-all="room" type="button">全部展开 (${events.length})</button>
      </div>
    `);
  }

  for (let idx = startIdx; idx < events.length; idx += 1) {
    const ev = events[idx];
    if (!ev) continue;

    if (ev.type === "user") {
      const targetNote = Array.isArray(ev.targets) && ev.targets.length
        ? `<span class="badge badge-unknown">路由 → ${ev.targets.map((t) => esc(t)).join(", ")}</span>`
        : "";
      const timeMatch = typeof ev.ts === "string" ? ev.ts.match(/T(\d{2}:\d{2}:\d{2})/) : null;
      const timeHtml = timeMatch ? `<span class="muted mono" style="font-size:11px;">${esc(timeMatch[1])}</span>` : "";
      const rawImgs = Array.isArray(ev.images) ? ev.images.filter((p) => typeof p === "string" && p.trim()) : [];
      const thumbsHtml = rawImgs.length
        ? `<div class="ag-user-attachments">${rawImgs
            .map((p) => {
              const name = p.split("/").pop() || "image";
              const url = `/api/media?path=${encodeURIComponent(p)}`;
              return `<img class="msg-thumb chat-zoomable" src="${esc(url)}" alt="${esc(name)}" data-path="${esc(p)}" title="点击放大查看" loading="lazy" />`;
            })
            .join("")}</div>`
        : "";
      const bodyTxt = String(ev.content || "");
      const msgBubbleHtml = bodyTxt
        ? `<div class="ag-user-msg room-user-msg"><pre class="msg-user-pre">${esc(bodyTxt)}</pre></div>`
        : "";
      parts.push(`
        <div class="room-chat-row is-user ag-user-row">
          <div class="room-chat-col is-user">
            ${thumbsHtml}
            ${msgBubbleHtml}
            <div class="ag-user-actions room-user-actions">
              ${targetNote}
              ${timeHtml}
              <button class="ag-footer-btn copy-user-btn" type="button" title="复制消息">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                <span>复制</span>
              </button>
            </div>
          </div>
          <div class="room-avatar is-user" title="我">${userAvatarSvg}</div>
        </div>
      `);
      continue;
    }

    if (ev.type === "system") {
      if (ev.kind === "question_gate" || hiddenSysIndices.has(idx)) {
        continue;
      }
      const cls = sysKindStyle(ev.kind);
      const kindLabel = SYS_KIND_LABELS[ev.kind] || ev.kind || "system";
      parts.push(`
        <div class="room-sys-row">
          <div class="room-sys-banner room-sys-${cls}">
            <span class="room-sys-tag mono">${esc(kindLabel)}</span>
            <span>${esc(ev.content || "")}</span>
          </div>
        </div>
      `);
      continue;
    }

    if (ev.type === "agent") {
      const roleKind = roomMemberRoleKind(room, ev.sender, ev.role);
      const dispatches = Array.isArray(ev.dispatches) ? ev.dispatches : [];
      const dispHtml = dispatches.length
        ? `<div class="room-dispatch-list">
            ${dispatches.map((d) => {
              const toText = (d.to || []).join(", ");
              const blkText = d.blocker ? ` · 阻塞: ${d.blocker}` : "";
              const roTag = d.read_only ? " (只读)" : "";
              const intentLabel =
                d.intent === "complete"
                  ? "本轮收敛"
                  : d.intent === "verify"
                    ? "挑刺复核"
                    : d.intent === "challenge"
                      ? "反证质疑"
                      : d.intent;
              const pillCls =
                d.intent === "verify"
                  ? "room-dispatch-pill room-dispatch-pill-verify"
                  : d.intent === "challenge"
                    ? "room-dispatch-pill room-dispatch-pill-challenge"
                    : "room-dispatch-pill";
              const evAnchors = Array.isArray(d.evidence) ? d.evidence.filter((x) => String(x || "").trim()) : [];
              const evTag = evAnchors.length ? ` · 证据×${evAnchors.length}` : "";
              const evTitle = evAnchors.length ? ` title="${esc(evAnchors.join("\n"))}"` : "";
              return `<span class="${pillCls}"${evTitle}>
                <b class="mono">${esc(intentLabel)}</b>${d.task_id ? ` [${esc(d.task_id)}]` : ""}${esc(roTag)}${toText ? ` → ${esc(toText)}` : ""}${esc(blkText)}${esc(evTag)}
              </span>`;
            }).join("")}
          </div>`
        : "";
      const parsedInfo = agentParsed.get(idx) || { cleanedText: String(ev.content || "").trim(), questionSets: [] };
      const bodyText = parsedInfo.cleanedText;
      const agentModeBadge =
        ev.intent === "verify"
          ? `<span class="badge badge-verify">交叉复核</span>`
          : ev.intent === "challenge"
            ? `<span class="badge badge-challenge">反证质疑</span>`
            : ev.read_only
              ? `<span class="badge badge-paused">只读调研</span>`
              : "";
      const effHarness = String(ev.harness || "agy");
      const avatarInner = harnessIconHtml(effHarness, { size: 20 }) || `<span class="mono" style="font-size:11px; font-weight:700;">${esc(effHarness.slice(0, 2).toUpperCase())}</span>`;
      const bubbleContent = (bodyText || ev.error || dispHtml)
        ? `<div class="room-chat-bubble">
            ${bodyText ? `<div class="ag-assistant-msg md-content">${renderMarkdownFn(bodyText)}</div>` : ""}
            ${ev.error ? `<div class="alert alert-err" style="margin-top:6px;">${esc(ev.error)}</div>` : ""}
            ${dispHtml}
          </div>`
        : "";
      const qCardsHtml = (parsedInfo.questionSets.length > 0 && answeredMap.has(idx) && renderQCard)
        ? parsedInfo.questionSets
            .map((qSet, cIdx) =>
              renderQCard(qSet, {
                turnIdx: idx,
                cardIdx: cIdx,
                isInteractive: false,
                isAnswered: true,
                answerText: answeredMap.get(idx) || "",
                allowRechoose: false,
              })
            )
            .join("")
        : "";
      const timeMatch = typeof ev.ts === "string" ? ev.ts.match(/T(\d{2}:\d{2}:\d{2})/) : null;
      const metaRight = [
        ev.duration_seconds != null ? `${Number(ev.duration_seconds).toFixed(1)}s` : "",
        timeMatch ? timeMatch[1] : "",
      ].filter(Boolean).join(" · ");

      parts.push(`
        <div class="room-chat-row is-agent">
          <div class="room-avatar" title="${esc(ev.sender || "")} · ${esc(effHarness)}">${avatarInner}</div>
          <div class="room-chat-col is-agent">
            <div class="room-chat-meta">
              <div class="room-chat-meta-left">
                <span class="room-name-block ${roomMemberRoleClass(roleKind)}" title="${roomMemberRoleLabel(roleKind)}">${esc(ev.sender || "")}</span>
                ${ev.trigger_sender && ev.trigger_sender !== "user" ? `<span class="badge badge-unknown" title="触发来源">← ${esc(ev.trigger_sender)}</span>` : ""}
                ${ev.model ? `<span class="badge badge-unknown mono" title="实际路由模型">${esc(ev.model)}${ev.effort ? ` (${esc(ev.effort)})` : ""}</span>` : ""}
                ${ev.task_id ? `<span class="badge badge-unknown mono">${esc(ev.task_id)}</span>` : ""}
                ${agentModeBadge}
                ${ev.auto_hop ? `<span class="muted" style="font-size:11px;">自动接力</span>` : ""}
              </div>
              ${metaRight ? `<span class="muted mono" style="font-size:11px;">${esc(metaRight)}</span>` : ""}
            </div>
            ${bubbleContent}
            ${qCardsHtml}
          </div>
        </div>
      `);
    }
  }

  const liveHtml = !omitLive ? renderRoomLiveMembersHtml(room, liveMembers, renderMarkdownFn) : "";
  return `<div class="room-chat-stream">${parts.join("")}</div>${liveHtml}`;
}

export function renderRoomLiveMembersHtml(room, liveMembers, renderMarkdownFn) {
  if (!(liveMembers instanceof Map) || liveMembers.size === 0) return "";
  const parts = [];
  const fmtElapsed = (ms) => {
    const s = Math.max(0, Math.floor((Date.now() - (ms || Date.now())) / 1000));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    return `${m}m ${s % 60}s`;
  };
  const resolveLivePhase = (live) => {
    const rawPhase = String(live?.phase || "");
    if (rawPhase === "finalizing") return "finalizing";
    const hasActivity = Boolean(
      (Array.isArray(live?.steps) && live.steps.length > 0)
      || live?.focus
      || live?.text
      || (
        live?.statusText
        && !String(live.statusText).startsWith("正在唤醒")
        && !String(live.statusText).startsWith("分支已就绪")
      )
    );
    if (live?.pid != null || hasActivity || rawPhase === "running") return "running";
    return rawPhase || "waking";
  };
  const commChips = [];
  for (const [member, live] of liveMembers.entries()) {
    const senderLabel = live.sender === "user" ? "用户" : (live.sender || "系统");
    const effPhase = resolveLivePhase(live);
    const isWaking = effPhase === "waking" || effPhase === "starting";
    const procText = live.pid != null
      ? `PID ${live.pid} · ${live.harness || "cli"}`
      : (effPhase === "running"
        ? `执行中 · ${live.harness || "cli"}`
        : (effPhase === "finalizing" ? "收尾中..." : "唤醒中..."));
    const tipParts = [
      `${senderLabel} → ${member}`,
      live.task_id ? `任务: ${live.task_id}` : "",
      live.harness ? `引擎: ${live.harness}` : "",
      live.model ? `模型: ${live.model}` : "",
      live.session_id ? `会话: ${live.session_id}` : "",
      live.statusText || "",
    ].filter(Boolean);
    commChips.push(`
      <span class="room-live-comm-chip" title="${esc(tipParts.join("\n"))}">
        <span class="room-live-comm-dot ${isWaking ? "is-waking" : "is-running"}"></span>
        <span><b>${esc(senderLabel)}</b> → <b>${esc(member)}</b>${live.task_id ? ` <span class="mono">[${esc(live.task_id)}]</span>` : ""}</span>
        <span class="muted mono">${esc(procText)}</span>
        <button class="room-stop-member-btn" data-stop-member="${esc(member)}" type="button" title="仅停止 ${esc(member)} 当前进程，不暂停作战群">停止</button>
      </span>
    `);
  }
  parts.push(`
    <div class="room-live-comms-bar">
      <span class="room-live-comms-head">活跃进程与通信 (${liveMembers.size})</span>
      <div class="room-live-comms-list">${commChips.join("")}</div>
    </div>
  `);
  for (const [member, live] of liveMembers.entries()) {
    const roleKind = roomMemberRoleKind(room, member, live.role);
    const effHarness = String(live.harness || "agy");
    const avatarInner = effHarness
      ? (harnessIconHtml(effHarness, { size: 20 }) || `<span class="mono" style="font-size:11px; font-weight:700;">${esc(effHarness.slice(0, 2).toUpperCase())}</span>`)
      : `<span class="mono" style="font-size:11px; font-weight:700;">···</span>`;
    const senderLabel = live.sender === "user" ? "用户" : (live.sender || "");
    const effPhase = resolveLivePhase(live);
    const procBadgeHtml = live.pid != null
      ? `<span class="badge badge-pid mono" title="进程 PID / 会话 ${esc(live.session_id || "")}">PID ${esc(String(live.pid))}</span>`
      : ((effPhase === "waking" || effPhase === "starting")
        ? `<span class="badge badge-paused">唤醒中</span>`
        : "");
    const steps = Array.isArray(live.steps) ? live.steps.slice(-6) : [];
    const stepsHtml = steps.length
      ? `<div class="room-dispatch-list" style="margin-bottom:6px;">
          ${steps.map((st) => `<span class="room-dispatch-pill mono" title="${esc(st.preview || st.label || "")}">${st.state === "DONE" ? "✓" : "⋯"} ${esc(st.label || "step")}</span>`).join("")}
        </div>`
      : "";
    const headLine = live.focus
      ? `<div><strong style="font-size:12px;">${esc(live.focus)}</strong></div>`
      : "";
    const statusHtml = live.statusText
      ? `<div class="muted" style="font-size:12px;">${esc(live.statusText)}</div>`
      : (!headLine && !live.text ? `<div class="muted" style="font-size:12px;">正在唤醒独立分支会话...</div>` : "");
    const textHtml = live.text
      ? `<div class="ag-assistant-msg md-content" style="margin-top:6px;">${renderMarkdownFn(live.text)}</div>`
      : "";
    parts.push(`
      <div class="room-chat-row is-agent is-live">
        <div class="room-avatar is-live" title="${esc(member)}${effHarness ? ` · ${esc(effHarness)}` : ""}">
          ${avatarInner}
          <span class="room-avatar-dot"></span>
        </div>
        <div class="room-chat-col is-agent">
          <div class="room-chat-meta">
            <div class="room-chat-meta-left">
              <span class="room-name-block ${roomMemberRoleClass(roleKind)}" title="${roomMemberRoleLabel(roleKind)}">${esc(member)}</span>
              ${senderLabel ? `<span class="badge badge-unknown" title="通信来源">← ${esc(senderLabel)}</span>` : ""}
              ${live.task_id ? `<span class="badge badge-unknown mono">${esc(live.task_id)}</span>` : ""}
              ${procBadgeHtml}
              ${live.model ? `<span class="badge badge-unknown mono" title="实际路由模型">${esc(live.model)}${live.effort ? ` (${esc(live.effort)})` : ""}</span>` : ""}
              ${live.intent === "verify" ? `<span class="badge badge-verify">交叉复核</span>` : (live.intent === "challenge" ? `<span class="badge badge-challenge">反证质疑</span>` : (live.read_only_clarify ? `<span class="badge badge-paused">只读澄清</span>` : (live.read_only ? `<span class="badge badge-paused">只读调研</span>` : "")))}
            </div>
            <div class="row" style="gap:6px; flex-shrink:0;">
              <span class="muted mono" style="font-size:11.5px;">已用 <span class="room-live-elapsed" data-member="${esc(member)}">${esc(fmtElapsed(live.startedAtMs))}</span> · 执行中</span>
              <button class="room-stop-member-btn" data-stop-member="${esc(member)}" type="button" title="仅停止 ${esc(member)} 当前进程，不暂停作战群">停止</button>
            </div>
          </div>
          <div class="room-chat-bubble is-live">
            ${headLine}
            ${statusHtml}
            ${stepsHtml}
            ${textHtml}
          </div>
        </div>
      </div>
    `);
  }
  return `<div class="room-chat-stream room-live-stream">${parts.join("")}</div>`;
}

function createModalBackdrop(innerHtml) {
  const backdrop = document.createElement("div");
  backdrop.className = "room-modal-backdrop";
  backdrop.innerHTML = `<div class="room-modal" role="dialog" aria-modal="true">${innerHtml}</div>`;
  const close = () => backdrop.remove();
  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) close();
  });
  document.body.appendChild(backdrop);
  return { backdrop, close };
}

function renderRoomConfigFormFields({
  threads,
  title = "",
  group = "",
  lead = "",
  coLeadSet = new Set(),
  checkedSet = new Set(),
  allowPeerClarify = false,
  maxAutoHops = 16,
  includeGoal = false,
}) {
  const raList = (threads || []).filter((t) => t.registered && t.registry !== "chat");
  const groups = Array.from(new Set([group, ...raList.map((t) => t.group)].filter(Boolean)));
  const byName = new Map(raList.map((t) => [t.name, t]));
  const extraNames = Array.from(new Set([...coLeadSet, ...checkedSet])).filter((m) => m && !byName.has(m));
  const sortedLeadsFirst = [
    ...raList.filter((t) => t.thread_type === "lead"),
    ...raList.filter((t) => t.thread_type !== "lead"),
    ...extraNames.map((name) => ({ name, group: "", thread_type: "project" })),
  ];
  const groupTag = (t) => (t.group ? t.group : (t.thread_type === "lead" ? "全局" : (t.thread_type || "全局")));
  return `
    <label class="stack" style="gap:4px;">
      <span class="muted" style="font-size:12px;">作战群名称</span>
      <input name="title" class="input" type="text" value="${esc(title)}" placeholder="如：CL 统一共享门户集成" required />
    </label>
    <div class="row" style="gap:8px;">
      <label class="stack" style="gap:4px; flex:1;">
        <span class="muted" style="font-size:12px;">关联项目黑板</span>
        <select name="group" class="input">
          ${groups.map((g) => `<option value="${esc(g)}" ${g === group ? "selected" : ""}>${esc(g)}</option>`).join("")}
          <option value="" ${!group ? "selected" : ""}>不限群组（跨项目）</option>
        </select>
      </label>
      <label class="stack" style="gap:4px; flex:1;">
        <span class="muted" style="font-size:12px;">主责 Lead（默认首接与收口）</span>
        <select name="lead" class="input">
          ${sortedLeadsFirst.map((t) => `<option value="${esc(t.name)}" ${t.name === lead ? "selected" : ""}>${esc(t.name)} [${esc(groupTag(t))}]</option>`).join("")}
        </select>
      </label>
    </div>
    <div class="stack" style="gap:4px;">
      <span class="muted" style="font-size:12px;">协作 Lead（Co-Lead，可多选；平级协商、可派只读调研）</span>
      <div class="room-member-checks" data-role-group="co_leads">
        ${sortedLeadsFirst.map((t) => `
          <label class="ag-perm-chip">
            <input type="checkbox" name="co_leads" value="${esc(t.name)}" ${coLeadSet.has(t.name) && t.name !== lead ? "checked" : ""} ${t.name === lead ? "disabled" : ""} />
            <span>${esc(t.name)}</span>
            <span class="muted" style="font-size:10.5px;">${esc(groupTag(t))}</span>
          </label>
        `).join("")}
      </div>
    </div>
    <div class="stack" style="gap:4px;">
      <span class="muted" style="font-size:12px;">参与 Owner 成员（支持跨项目勾选；自动 Fork 独立分支账本）</span>
      <div class="room-member-checks" data-role-group="members">
        ${sortedLeadsFirst.map((t) => `
          <label class="ag-perm-chip">
            <input type="checkbox" name="members" value="${esc(t.name)}" ${checkedSet.has(t.name) && t.name !== lead && !coLeadSet.has(t.name) ? "checked" : ""} ${t.name === lead || coLeadSet.has(t.name) ? "disabled" : ""} />
            <span>${esc(t.name)}</span>
            <span class="muted" style="font-size:10.5px;">${esc(groupTag(t))}</span>
          </label>
        `).join("")}
      </div>
    </div>
    ${includeGoal ? `
      <label class="stack" style="gap:4px;">
        <span class="muted" style="font-size:12px;">初始 Spec 目标（可选）</span>
        <textarea name="goal" class="input" rows="3" placeholder="说明本次协作目标、边界约束或验收标准..."></textarea>
      </label>
    ` : ""}
    <div class="row" style="justify-content:space-between; gap:8px;">
      <label class="ag-perm-chip">
        <input type="checkbox" name="allow_peer_clarify" ${allowPeerClarify ? "checked" : ""} />
        <span>允许 Owner 间只读澄清 (最多 2 跳)</span>
      </label>
      <label class="row" style="gap:4px; font-size:12px;">
        <span class="muted">最大自动跳数</span>
        <input name="max_auto_hops" class="input mono" type="number" min="1" max="50" value="${esc(String(maxAutoHops || 16))}" style="width:72px;" />
      </label>
    </div>
  `;
}

function bindRoomConfigRoleSync(form) {
  if (!form) return;
  const sync = () => {
    const leadVal = String(form.querySelector("select[name='lead']")?.value || "");
    const coChecks = Array.from(form.querySelectorAll("input[name='co_leads']"));
    const memChecks = Array.from(form.querySelectorAll("input[name='members']"));
    const coSelected = new Set();
    for (const cb of coChecks) {
      if (cb.value === leadVal) {
        cb.checked = false;
        cb.disabled = true;
      } else {
        cb.disabled = false;
        if (cb.checked) coSelected.add(cb.value);
      }
    }
    for (const cb of memChecks) {
      if (cb.value === leadVal || coSelected.has(cb.value)) {
        cb.checked = false;
        cb.disabled = true;
      } else {
        cb.disabled = false;
      }
    }
  };
  form.querySelector("select[name='lead']")?.addEventListener("change", sync);
  form.querySelectorAll("input[name='co_leads']").forEach((cb) => cb.addEventListener("change", sync));
  sync();
}

export function openCreateRoomModal({ threads, getHarnessPrefs, onCreated, toast }) {
  const raList = (threads || []).filter((t) => t.registered && t.registry !== "chat");
  const groups = Array.from(new Set(raList.map((t) => t.group).filter(Boolean)));
  const defaultGroup = groups[0] || "";
  const defaultLeads = raList.filter((t) => t.thread_type === "lead" && (!defaultGroup || t.group === defaultGroup || !t.group));
  const defaultLead = (defaultLeads[0] || raList[0] || {}).name || "";
  const defaultChecked = new Set(
    raList
      .filter((t) => t.group === defaultGroup && t.name !== defaultLead && t.thread_type !== "admin" && t.thread_type !== "lead")
      .map((t) => t.name)
  );

  const { backdrop, close } = createModalBackdrop(`
    <div class="room-modal-head">
      <h3>新建作战群 (War Room)</h3>
      <button class="icon-btn room-modal-close" type="button">✕</button>
    </div>
    <form id="wb-create-room-form" class="stack" style="gap:10px;">
      ${renderRoomConfigFormFields({
        threads,
        group: defaultGroup,
        lead: defaultLead,
        coLeadSet: new Set(),
        checkedSet: defaultChecked,
        allowPeerClarify: false,
        maxAutoHops: 16,
        includeGoal: true,
      })}
      <div class="row" style="justify-content:flex-end; gap:8px; margin-top:4px;">
        <button class="btn btn-ghost room-modal-close" type="button">取消</button>
        <button class="btn btn-primary" type="submit">创建作战群</button>
      </div>
    </form>
  `);

  backdrop.querySelectorAll(".room-modal-close").forEach((b) => { b.onclick = close; });
  const form = backdrop.querySelector("#wb-create-room-form");
  bindRoomConfigRoleSync(form);
  form.onsubmit = async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const submitBtn = form.querySelector("button[type='submit']");
    submitBtn.disabled = true;
    try {
      const created = await apiFetch("/api/rooms", {
        method: "POST",
        body: {
          title: String(fd.get("title") || "").trim(),
          group: String(fd.get("group") || "").trim(),
          lead: String(fd.get("lead") || "").trim() || null,
          co_leads: fd.getAll("co_leads").map(String),
          members: fd.getAll("members").map(String),
          goal: String(fd.get("goal") || "").trim(),
          allow_peer_clarify: Boolean(fd.get("allow_peer_clarify")),
          max_auto_hops: Number(fd.get("max_auto_hops") || 16),
          ...(typeof getHarnessPrefs === "function" ? getHarnessPrefs() : {}),
        },
      });
      close();
      if (onCreated) await onCreated(created.room);
    } catch (err) {
      toast(err.message, "err");
      submitBtn.disabled = false;
    }
  };
}

export function openRoomSettingsModal({ room, threads, onSaved, toast }) {
  const r = room || {};
  const coLeadSet = new Set(Array.isArray(r.co_leads) ? r.co_leads : []);
  const checkedSet = new Set((r.members || []).filter((m) => m !== r.lead && !coLeadSet.has(m)));
  const { backdrop, close } = createModalBackdrop(`
    <div class="room-modal-head">
      <h3>群设置 · ${esc(r.title || r.room_id || "")}</h3>
      <button class="icon-btn room-modal-close" type="button">✕</button>
    </div>
    <form id="wb-room-settings-form" class="stack" style="gap:10px;">
      ${renderRoomConfigFormFields({
        threads,
        title: r.title || "",
        group: r.group || "",
        lead: r.lead || "",
        coLeadSet,
        checkedSet,
        allowPeerClarify: Boolean(r.allow_peer_clarify),
        maxAutoHops: Number(r.max_auto_hops || 16),
        includeGoal: false,
      })}
      <div class="muted" style="font-size:11.5px;">提示：新增成员会自动 Fork 其主线台账为隔离分支；移出成员保留原分支文件，运行中的成员需先等待完成或暂停后才可移出。</div>
      <div class="row" style="justify-content:flex-end; gap:8px; margin-top:4px;">
        <button class="btn btn-ghost room-modal-close" type="button">取消</button>
        <button class="btn btn-primary" type="submit">保存设置</button>
      </div>
    </form>
  `);

  backdrop.querySelectorAll(".room-modal-close").forEach((b) => { b.onclick = close; });
  const form = backdrop.querySelector("#wb-room-settings-form");
  bindRoomConfigRoleSync(form);
  form.onsubmit = async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const submitBtn = form.querySelector("button[type='submit']");
    submitBtn.disabled = true;
    try {
      const res = await apiFetch(`/api/rooms/${encodeURIComponent(r.room_id)}`, {
        method: "PATCH",
        body: {
          title: String(fd.get("title") || "").trim(),
          group: String(fd.get("group") || "").trim(),
          lead: String(fd.get("lead") || "").trim(),
          co_leads: fd.getAll("co_leads").map(String),
          members: fd.getAll("members").map(String),
          allow_peer_clarify: Boolean(fd.get("allow_peer_clarify")),
          max_auto_hops: Number(fd.get("max_auto_hops") || 16),
          ...(typeof getHarnessPrefs === "function" ? getHarnessPrefs() : {}),
        },
      });
      close();
      toast("作战群设置已更新", "ok");
      if (onSaved) await onSaved(res.room);
    } catch (err) {
      toast(err.message, "err");
      submitBtn.disabled = false;
    }
  };
}

export async function openBlackboardModal({ group, toast }) {
  const { backdrop, close } = createModalBackdrop(`
    <div class="room-modal-head">
      <h3>${esc(group)} 项目群黑板 (BLACKBOARD.json)</h3>
      <div class="row" style="gap:6px;">
        <button id="wb-bb-refresh" class="btn btn-sm" type="button">刷新黑板</button>
        <button class="icon-btn room-modal-close" type="button">✕</button>
      </div>
    </div>
    <div id="wb-bb-body" class="stack" style="gap:10px; max-height:70vh; overflow:auto;">
      <div class="muted">正在加载...</div>
    </div>
  `);
  backdrop.querySelectorAll(".room-modal-close").forEach((b) => { b.onclick = close; });

  const renderData = (res) => {
    const body = backdrop.querySelector("#wb-bb-body");
    const data = res?.data;
    if (!data) {
      body.innerHTML = `<div class="alert alert-err">${esc(res?.error || "黑板数据为空")}</div>`;
      return;
    }
    const projs = Array.isArray(data.projects) ? data.projects : [];
    const notes = Array.isArray(data.shared_notes) ? data.shared_notes : [];
    body.innerHTML = `
      <div class="muted mono" style="font-size:11.5px;">${data.title ? `${esc(data.title)} · ` : ""}文件：${esc(res.path || "")} · 生成时间：${esc(data.generated_at || "")}</div>
      ${data.infra_summary ? `<div class="room-sys-banner room-sys-info">${esc(data.infra_summary)}</div>` : ""}
      ${notes.length ? `<div class="room-sys-banner room-sys-info" style="display:block;">${notes.map((n) => `<div>• ${esc(n)}</div>`).join("")}</div>` : ""}
      <div class="room-task-grid">
        ${projs.map((p) => {
          const st = (p.state && typeof p.state === "object") ? p.state : {};
          const ac = (p.agent_card && typeof p.agent_card === "object") ? p.agent_card : {};
          const roleText = p.role || ac.role || p.status || "-";
          const activeTask = st.active_task || p.milestone || "-";
          const nextStep = st.next_step || p.next || "-";
          const runningRes = st.running_resources || "";
          const exportsText = ac.exports || (Array.isArray(p.interfaces) && p.interfaces.length ? p.interfaces.join(" | ") : "");
          const blockers = Array.isArray(st.blockers) ? st.blockers : [];
          return `
            <div class="room-task-card">
              <div class="row" style="justify-content:space-between; gap:6px;">
                <strong>${esc(p.name || "")}</strong>
                <span class="badge badge-unknown">${esc(roleText)}</span>
              </div>
              ${st.updated_at ? `<div class="muted mono" style="font-size:11px; margin-top:2px;">更新：${esc(st.updated_at)}</div>` : ""}
              <div style="font-size:12px; margin-top:6px;"><span class="muted">当前任务：</span>${esc(activeTask)}</div>
              <div style="font-size:12px; margin-top:4px;"><span class="muted">下一步：</span>${esc(nextStep)}</div>
              ${runningRes ? `<div class="muted mono" style="font-size:11px; margin-top:4px;">运行资源：${esc(runningRes)}</div>` : ""}
              ${exportsText ? `<div class="muted mono" style="font-size:11px; margin-top:4px;">对外接口：${esc(exportsText)}</div>` : ""}
              ${blockers.length ? `<details style="margin-top:6px;"><summary class="muted" style="font-size:11.5px; cursor:pointer;">待确认 / 阻塞 (${blockers.length})</summary><ul style="margin:4px 0 0 16px; padding:0; font-size:11.5px;">${blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></details>` : ""}
            </div>
          `;
        }).join("")}
      </div>
    `;
  };

  try {
    const res = await apiFetch(`/api/groups/${encodeURIComponent(group)}/blackboard`);
    renderData(res);
  } catch (err) {
    backdrop.querySelector("#wb-bb-body").innerHTML = `<div class="alert alert-err">${esc(err.message)}</div>`;
  }

  backdrop.querySelector("#wb-bb-refresh").onclick = async () => {
    const btn = backdrop.querySelector("#wb-bb-refresh");
    btn.disabled = true;
    try {
      const res = await apiFetch(`/api/groups/${encodeURIComponent(group)}/blackboard/refresh`, { method: "POST", body: {} });
      renderData(res);
      toast(`${group} 黑板已刷新`, "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  };
}

export function openSpecEditorModal({ room, spec, getHarnessPrefs, onSaved, toast }) {
  const s = spec || {};
  const { backdrop, close } = createModalBackdrop(`
    <div class="room-modal-head">
      <h3>编辑 Spec & 任务单 · ${esc(room.title || room.room_id)}</h3>
      <button class="icon-btn room-modal-close" type="button">✕</button>
    </div>
    <form id="wb-spec-form" class="stack" style="gap:10px;">
      <label class="stack" style="gap:4px;">
        <span class="muted" style="font-size:12px;">目标 (Goal)</span>
        <textarea name="goal" class="input" rows="2">${esc(s.goal || "")}</textarea>
      </label>
      <label class="stack" style="gap:4px;">
        <span class="muted" style="font-size:12px;">约束（每行一条）</span>
        <textarea name="constraints" class="input" rows="3">${esc((s.constraints || []).join("\n"))}</textarea>
      </label>
      <label class="stack" style="gap:4px;">
        <span class="muted" style="font-size:12px;">结构化任务单 DAG（JSON 数组）</span>
        <textarea name="tasks" class="input mono" rows="8">${esc(JSON.stringify(s.tasks || [], null, 2))}</textarea>
      </label>
      <div class="row" style="justify-content:flex-end; gap:8px;">
        <button class="btn btn-ghost room-modal-close" type="button">取消</button>
        <button id="wb-spec-save" class="btn" type="submit">保存 Spec</button>
        <button id="wb-spec-save-trigger" class="btn btn-primary" type="button">保存并触发就绪 DAG</button>
      </div>
    </form>
  `);
  backdrop.querySelectorAll(".room-modal-close").forEach((b) => { b.onclick = close; });
  const form = backdrop.querySelector("#wb-spec-form");

  const submitSpec = async (autoTrigger) => {
    const fd = new FormData(form);
    let parsedTasks;
    try {
      parsedTasks = JSON.parse(String(fd.get("tasks") || "[]"));
      if (!Array.isArray(parsedTasks)) throw new Error("tasks 必须是 JSON 数组");
    } catch (err) {
      toast(`tasks JSON 解析失败：${err.message}`, "err");
      return;
    }
    const constraints = String(fd.get("constraints") || "").split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
    try {
      const res = await apiFetch(`/api/rooms/${encodeURIComponent(room.room_id)}/spec`, {
        method: "PATCH",
        body: {
          goal: String(fd.get("goal") || "").trim(),
          constraints,
          tasks: parsedTasks,
          auto_trigger: autoTrigger,
          ...(typeof getHarnessPrefs === "function" ? getHarnessPrefs() : {}),
        },
      });
      close();
      if (onSaved) await onSaved(res.spec);
      toast("Spec 已更新", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  };

  form.onsubmit = (e) => {
    e.preventDefault();
    submitSpec(false);
  };
  backdrop.querySelector("#wb-spec-save-trigger").onclick = () => submitSpec(true);
}

export async function openSyncRoomModal({ room, onSynced, toast }) {
  return openArchiveRoomModal({ room, mode: "sync", onSynced, toast });
}

export async function openArchiveRoomModal({ room, mode = "archive", onArchived, onSynced, toast }) {
  const isSync = mode === "sync";
  const modalTitle = isSync ? "阶段性同步回主线（保持群开启）" : "归档并 Squash Merge 回主线";
  const loadingText = isSync ? "正在生成阶段同步摘要预览..." : "正在生成归档摘要预览...";
  const { backdrop, close } = createModalBackdrop(`
    <div class="room-modal-head">
      <h3>${modalTitle} · ${esc(room.title || room.room_id)}</h3>
      <button class="icon-btn room-modal-close" type="button">✕</button>
    </div>
    <div id="wb-arch-body" class="stack" style="gap:10px;">
      <div class="muted">${loadingText}</div>
    </div>
  `);
  backdrop.querySelectorAll(".room-modal-close").forEach((b) => { b.onclick = close; });

  try {
    const preview = await apiFetch(
      `/api/rooms/${encodeURIComponent(room.room_id)}/archive-preview?mode=${isSync ? "sync" : "archive"}`
    );
    const members = Array.isArray(preview.members) ? preview.members : [];
    const hintText = isSync
      ? "阶段同步会把摘要追加到选中主线线程台账并刷新黑板，同时保持作战群开启（不会转为只读），可随时继续讨论或布置新任务。"
      : "归档会把最终总结 Squash Merge 写回主线台账并刷新黑板，同时将当前作战群设为只读历史（仅在专题彻底结束时使用）。";
    const titleLabel = isSync ? "阶段同步标题" : "归档标题";
    const summaryLabel = isSync ? "阶段同步摘要正文（可编辑）" : "Squash Merge 摘要正文（可编辑）";
    const submitLabel = isSync ? "确认同步回主线（保持群开启）" : "确认归档并锁定群";
    const body = backdrop.querySelector("#wb-arch-body");
    body.innerHTML = `
      <form id="wb-arch-form" class="stack" style="gap:10px;">
        <div class="muted" style="font-size:12px;">${hintText}</div>
        <label class="stack" style="gap:4px;">
          <span class="muted" style="font-size:12px;">${titleLabel}</span>
          <input name="title" class="input" type="text" value="${esc(preview.suggested_title || "")}" required />
        </label>
        <div class="stack" style="gap:4px;">
          <span class="muted" style="font-size:12px;">写回以下主线线程 Canonical Ledger（不污染其原生细节，仅追加精炼摘要）</span>
          <div class="room-member-checks">
            ${members.map((m) => `
              <label class="ag-perm-chip">
                <input type="checkbox" name="targets" value="${esc(m)}" checked />
                <span>${esc(m)}</span>
              </label>
            `).join("")}
          </div>
        </div>
        <label class="stack" style="gap:4px;">
          <span class="muted" style="font-size:12px;">${summaryLabel}</span>
          <textarea name="summary" class="input mono" rows="10" required>${esc(preview.suggested_summary || "")}</textarea>
        </label>
        <div class="row" style="justify-content:flex-end; gap:8px;">
          <button class="btn btn-ghost room-modal-close" type="button">取消</button>
          <button class="btn btn-primary" type="submit">${submitLabel}</button>
        </div>
      </form>
    `;
    backdrop.querySelectorAll(".room-modal-close").forEach((b) => { b.onclick = close; });
    const form = body.querySelector("#wb-arch-form");
    form.onsubmit = async (e) => {
      e.preventDefault();
      const fd = new FormData(form);
      const btn = form.querySelector("button[type='submit']");
      btn.disabled = true;
      try {
        const endpoint = isSync ? "sync" : "archive";
        const res = await apiFetch(`/api/rooms/${encodeURIComponent(room.room_id)}/${endpoint}`, {
          method: "POST",
          body: {
            title: String(fd.get("title") || "").trim(),
            targets: fd.getAll("targets").map(String),
            summary: String(fd.get("summary") || "").trim(),
          },
        });
        close();
        toast(isSync ? "阶段结论已同步回主线，作战群保持开启" : "作战群已归档，摘要已写回主线台账", "ok");
        if (isSync && onSynced) await onSynced(res);
        else if (!isSync && onArchived) await onArchived(res);
      } catch (err) {
        toast(err.message, "err");
        btn.disabled = false;
      }
    };
  } catch (err) {
    backdrop.querySelector("#wb-arch-body").innerHTML = `<div class="alert alert-err">${esc(err.message)}</div>`;
  }
}
