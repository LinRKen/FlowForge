import { apiFetch, connectConversationStream, esc } from "./api.js";

const IMAGE_EXT_RE = /\.(png|jpe?g|gif|webp|bmp)(?:$|[?#])/i;

function resolveImageSrc(rawUrl) {
  const decoded = String(rawUrl || "").replace(/&amp;/g, "&").trim();
  if (!decoded) return null;
  if (decoded.startsWith("/api/media?")) return decoded;
  if (/^https?:\/\/[^\s]+$/i.test(decoded)) return decoded;
  if (decoded.startsWith("file:///")) {
    try {
      const localPath = decodeURIComponent(decoded.slice("file://".length));
      if (localPath.startsWith("/") && IMAGE_EXT_RE.test(localPath)) {
        return `/api/media?path=${encodeURIComponent(localPath)}`;
      }
    } catch {
      return null;
    }
    return null;
  }
  if (decoded.startsWith("/") && IMAGE_EXT_RE.test(decoded)) {
    return `/api/media?path=${encodeURIComponent(decoded)}`;
  }
  return null;
}

function parseUserAttachments(rawText) {
  const src = String(rawText ?? "");
  const marker = "[用户附图，请使用 read_file 查看]";
  const idx = src.indexOf(marker);
  if (idx === -1) {
    return { cleanText: src, images: [] };
  }
  const before = src.slice(0, idx).replace(/\s+$/, "");
  const tail = src.slice(idx + marker.length);
  const lines = tail.split(/\r?\n/);
  const images = [];
  const remainingLines = [];
  let collecting = true;
  for (const line of lines) {
    const trimmed = line.trim();
    if (collecting && !trimmed) continue;
    const m = trimmed.match(/^-\s+(\/\S+)$/);
    if (collecting && m && IMAGE_EXT_RE.test(m[1])) {
      const p = m[1];
      images.push({
        path: p,
        url: `/api/media?path=${encodeURIComponent(p)}`,
        name: p.split("/").pop() || "image",
      });
    } else {
      collecting = false;
      remainingLines.push(line);
    }
  }
  const after = remainingLines.join("\n").trim();
  const cleanText = [before, after].filter(Boolean).join("\n\n");
  return { cleanText, images };
}

function renderUserBubbleHtml(rawText) {
  const { cleanText, images } = parseUserAttachments(rawText);
  if (!cleanText && images.length === 0) return "";
  const textHtml = cleanText ? `<pre class="msg-user-pre">${esc(cleanText)}</pre>` : "";
  const thumbsHtml = images.length
    ? `<div class="msg-img-grid">${images
        .map(
          (img) =>
            `<img class="msg-thumb chat-zoomable" src="${esc(img.url)}" alt="${esc(img.name)}" data-path="${esc(img.path)}" title="点击放大查看" loading="lazy" />`
        )
        .join("")}</div>`
    : "";
  return `<div class="msg-bubble msg-user">${textHtml}${thumbsHtml}</div>`;
}

function renderInlineMarkdown(escapedLine) {
  let out = escapedLine;
  const inlineCodes = [];
  const imgs = [];
  out = out.replace(/`([^`\n]+)`/g, (_m, code) => {
    const idx = inlineCodes.length;
    inlineCodes.push(`<code>${code}</code>`);
    return `\u0000IC${idx}\u0000`;
  });
  out = out.replace(/!\[([^\]]*)\]\(([^\s)]+)\)/g, (full, alt, src) => {
    const resolved = resolveImageSrc(src);
    if (!resolved) return full;
    const idx = imgs.length;
    imgs.push(
      `<img class="md-img chat-zoomable" src="${esc(resolved)}" alt="${alt}" data-path="${src}" title="点击放大查看" loading="lazy" />`
    );
    return `\u0000IM${idx}\u0000`;
  });
  out = out.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  out = out.replace(/\u0000IM(\d+)\u0000/g, (_m, i) => imgs[Number(i)] || "");
  out = out.replace(/\u0000IC(\d+)\u0000/g, (_m, i) => inlineCodes[Number(i)] || "");
  return out;
}

function isTableDivider(line) {
  const s = line.trim();
  if (!s.startsWith("|")) return false;
  const cells = s.replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
  return cells.length > 0 && cells.every((c) => /^:?-{2,}:?$/.test(c));
}

function splitTableRow(line) {
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split("|")
    .map((c) => renderInlineMarkdown(c.trim()));
}

export function renderMarkdown(rawText) {
  const src = String(rawText ?? "").replace(/\r\n/g, "\n");
  if (!src.trim()) return "";

  const codeBlocks = [];
  const withTokens = src.replace(/```([A-Za-z0-9_+-]*)\n([\s\S]*?)```/g, (_m, lang, body) => {
    const idx = codeBlocks.length;
    const safeLang = esc(lang || "text");
    const safeBody = esc(body.replace(/\n$/, ""));
    codeBlocks.push(
      `<div class="md-code-wrap"><div class="md-code-head"><span class="mono">${safeLang}</span><button class="btn btn-sm btn-ghost copy-code-btn" type="button">复制</button></div><pre class="code-block"><code>${safeBody}</code></pre></div>`
    );
    return `\n\u0000CB${idx}\u0000\n`;
  });

  const lines = esc(withTokens).split("\n");
  const html = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    const cbMatch = trimmed.match(/^\u0000CB(\d+)\u0000$/);
    if (cbMatch) {
      html.push(codeBlocks[Number(cbMatch[1])] || "");
      i += 1;
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,4})\s+(.*)$/);
    if (hMatch) {
      const level = Math.min(4, hMatch[1].length);
      html.push(`<h${level}>${renderInlineMarkdown(hMatch[2])}</h${level}>`);
      i += 1;
      continue;
    }

    if (/^-{3,}$/.test(trimmed)) {
      html.push("<hr />");
      i += 1;
      continue;
    }

    if (trimmed.startsWith("|") && i + 1 < lines.length && isTableDivider(lines[i + 1])) {
      const headers = splitTableRow(lines[i]);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      const thHtml = headers.map((h) => `<th>${h}</th>`).join("");
      const trHtml = rows
        .map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`)
        .join("");
      html.push(`<div class="md-table-wrap"><table><thead><tr>${thHtml}</tr></thead><tbody>${trHtml}</tbody></table></div>`);
      continue;
    }

    if (trimmed.startsWith("&gt;")) {
      const quoteLines = [];
      while (i < lines.length && lines[i].trim().startsWith("&gt;")) {
        quoteLines.push(renderInlineMarkdown(lines[i].trim().replace(/^&gt;\s?/, "")));
        i += 1;
      }
      html.push(`<blockquote>${quoteLines.join("<br />")}</blockquote>`);
      continue;
    }

    if (/^[-*]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
        items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^[-*]\s+/, ""))}</li>`);
        i += 1;
      }
      html.push(`<ul>${items.join("")}</ul>`);
      continue;
    }

    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
        i += 1;
      }
      html.push(`<ol>${items.join("")}</ol>`);
      continue;
    }

    const para = [];
    while (i < lines.length) {
      const cur = lines[i].trim();
      if (
        !cur ||
        /^\u0000CB\d+\u0000$/.test(cur) ||
        /^#{1,4}\s+/.test(cur) ||
        /^-{3,}$/.test(cur) ||
        cur.startsWith("&gt;") ||
        /^[-*]\s+/.test(cur) ||
        /^\d+\.\s+/.test(cur) ||
        (cur.startsWith("|") && i + 1 < lines.length && isTableDivider(lines[i + 1]))
      ) {
        break;
      }
      para.push(renderInlineMarkdown(lines[i]));
      i += 1;
    }
    if (para.length) {
      html.push(`<p>${para.join("<br />")}</p>`);
    }
  }

  return html.join("");
}

function formatTime(isoStr) {
  if (!isoStr) return "";
  const m = String(isoStr).match(/(\d{2}:\d{2}:\d{2})/);
  return m ? m[1] : String(isoStr);
}

function harnessBadgeHtml(harness) {
  const h = String(harness || "agy").toLowerCase();
  const safeCls = h.replace(/[^a-z0-9_-]/g, "");
  return `<span class="badge badge-harness badge-harness-${safeCls}">${esc(h)}</span>`;
}

function sourceBadgeHtml(source) {
  if (source === "tui") return '<span class="badge badge-tui">原生 TUI</span>';
  if (source === "flowforge") return '<span class="badge badge-flowforge">FFa</span>';
  if (source === "workbench") return '<span class="badge badge-flowforge">工作台</span>';
  if (["agy", "codex", "claude", "claude_code", "kimi", "deepseek", "deepseek-cc", "deepseek-codex"].includes(String(source || "").toLowerCase())) {
    return harnessBadgeHtml(source);
  }
  return `<span class="badge badge-unknown">${esc(source || "未知")}</span>`;
}

function categoryLabel(category) {
  if (category === "workbench") return '<span class="badge badge-script">工作台</span>';
  if (category === "skill") return '<span class="badge badge-tui">技能</span>';
  return '<span class="badge badge-prompt">AGY</span>';
}

function noArgWorkbenchCmd(cmd) {
  return cmd === "/help" || cmd === "/reload" || cmd === "/compact" || cmd === "/plan-import" || cmd === "/tui";
}

export function createChatWorkbench(container, ctx) {
  const MODEL_PREF_KEY = "ffa_model_by_harness_v1";
  const EFFORT_PREF_KEY = "ffa_effort_by_harness_v1";

  function readPrefMap(key) {
    try {
      const raw = localStorage.getItem(key);
      const obj = raw ? JSON.parse(raw) : {};
      return obj && typeof obj === "object" ? obj : {};
    } catch {
      return {};
    }
  }

  function writePref(key, harness, value) {
    try {
      const m = readPrefMap(key);
      m[harness] = value;
      localStorage.setItem(key, JSON.stringify(m));
    } catch {
      // ignore storage errors
    }
  }

  const state = {
    isVisible: true,
    registry: { path: null, exists: false, updated_at: null, threads: [], available_harnesses: ["agy"], ra_enabled: false, error: null },
    adhocThreads: [],
    filterText: "",
    selectedThreadName: null,
    selectedConvId: null,
    turns: [],
    localNotices: [],
    projectPlanSnapshots: new Map(),
    slashCommands: [],
    models: [],
    modelsByHarness: {},
    supportedEfforts: [],
    runtime: { active: false },
    liveTurn: null, // { id, kind, source, prompt, text, tools: [], statusText }
    streamClose: null,
    replayDone: false,
    activeSnapshotId: null,
    pollTimer: null,
    mode: ctx.meta?.agy?.mode || "",
    model: ctx.meta?.agy?.model || "",
    effort: "",
    dangerouslySkipPermissions: Boolean(ctx.meta?.agy?.dangerously_skip_permissions),
    switching: false,
    draft: "",
    pendingAttachments: [],
    uploadingImages: false,
    paletteOpen: false,
    paletteIndex: 0,
    paletteItems: [],
  };

  function allThreads() {
    const byId = new Map();
    for (const item of state.registry.threads || []) {
      byId.set(item.conversation_id, item);
    }
    for (const extra of state.adhocThreads) {
      if (!byId.has(extra.conversation_id)) {
        byId.set(extra.conversation_id, extra);
      }
    }
    return Array.from(byId.values());
  }

  function currentThread() {
    const list = allThreads();
    if (state.selectedThreadName) {
      const byName = list.find((t) => t.name === state.selectedThreadName);
      if (byName) return byName;
    }
    if (!state.selectedConvId) return null;
    return list.find((t) => t.conversation_id === state.selectedConvId) || null;
  }

  function activeHarness() {
    return currentThread()?.active_harness || "agy";
  }

  function availableHarnesses() {
    const list = state.registry.available_harnesses || ctx.meta?.ra?.harnesses || ["agy"];
    return Array.isArray(list) && list.length > 0 ? list : ["agy"];
  }

  function effectiveRuntime() {
    const t = currentThread();
    if (t && t.runtime && state.runtime && state.runtime.conversation_id === t.conversation_id) {
      return state.runtime;
    }
    return (t && t.runtime) || state.runtime || { active: false };
  }

  function closeStream() {
    if (state.streamClose) {
      state.streamClose();
      state.streamClose = null;
    }
  }

  function isNearBottom(el) {
    if (!el) return true;
    return el.scrollHeight - el.scrollTop - el.clientHeight < 120;
  }

  function scrollToBottom(force = false) {
    const tl = container.querySelector("#chat-timeline");
    if (!tl) return;
    if (force || isNearBottom(tl)) {
      tl.scrollTop = tl.scrollHeight;
    }
  }

  async function loadModels(harnessOverride = null) {
    const h = harnessOverride || activeHarness();
    const res = await apiFetch(`/api/harnesses/models?harness=${encodeURIComponent(h)}`).catch(async () => {
      if (h === "agy") {
        return apiFetch("/api/agy/models").catch(() => ({ items: [] }));
      }
      return { items: [], supported_efforts: [] };
    });
    state.modelsByHarness[h] = res;
    if (h === activeHarness() || !currentThread()) {
      state.models = res.items || [];
      state.supportedEfforts = Array.isArray(res.supported_efforts) ? res.supported_efforts : [];
      const savedModelMap = readPrefMap(MODEL_PREF_KEY);
      if (Object.prototype.hasOwnProperty.call(savedModelMap, h)) {
        state.model = savedModelMap[h] || "";
      } else {
        state.model = res.default_model || (h === "agy" ? (ctx.meta?.agy?.model || "") : "");
      }
      const savedEffMap = readPrefMap(EFFORT_PREF_KEY);
      state.effort = Object.prototype.hasOwnProperty.call(savedEffMap, h) ? (savedEffMap[h] || "") : "";
      renderComposerControls();
    }
  }

  async function loadThreads({ autoSelect = false } = {}) {
    const data = await apiFetch("/api/threads");
    state.registry = data;
    const activeMap = data.active_conversations || {};
    for (const extra of state.adhocThreads) {
      extra.runtime = activeMap[extra.conversation_id] || { active: false, conversation_id: extra.conversation_id };
    }
    const list = allThreads();
    if (autoSelect && !state.selectedConvId && list.length > 0) {
      await selectConversation(list[0].conversation_id);
      return;
    }
    const cur = currentThread();
    if (cur) {
      if (cur.conversation_id && cur.conversation_id !== state.selectedConvId) {
        // Thread switched externally (e.g. via CLI ra-thread switch); follow seamlessly
        state.selectedConvId = cur.conversation_id;
        loadModels(cur.active_harness || "agy").catch(() => {});
        loadTurnsAndSlash(cur.conversation_id).catch(() => {});
        bindStream(cur.conversation_id);
      }
      if (cur.runtime) {
        state.runtime = cur.runtime;
      }
    }
    renderSidebar();
    renderHeader();
    renderComposerControls();
  }

  async function switchThreadHarness(targetHarness, { eager = false } = {}) {
    const t = currentThread();
    if (!t || !t.registered) {
      ctx.toast("仅已登记的项目或 admin 线程支持切换 Harness。", "err");
      return;
    }
    if (effectiveRuntime().active) {
      ctx.toast("当前线程正在执行中，请等待完成或先停止后再切换。", "err");
      return;
    }
    if (targetHarness === (t.active_harness || "agy")) return;

    state.switching = true;
    renderHeader();
    renderComposerControls();
    try {
      const res = await apiFetch(`/api/threads/${encodeURIComponent(t.name)}/switch`, {
        method: "POST",
        body: { target: targetHarness, eager },
      });
      const updated = res.thread;
      state.selectedThreadName = updated.name;
      state.selectedConvId = updated.conversation_id;
      const threads = state.registry.threads || [];
      const idx = threads.findIndex((x) => x.name === updated.name);
      if (idx >= 0) {
        threads[idx] = updated;
      }
      await loadModels(updated.active_harness || targetHarness);
      await loadTurnsAndSlash(updated.conversation_id);
      bindStream(updated.conversation_id);
      renderSidebar();
      renderHeader();
      renderComposerControls();
      if ((updated.active_harness || targetHarness) === "agy" && updated.pending_delta_from_seq != null) {
        addNotice(
          "已切回 agy（默认惰性同步）",
          "下一条消息发送时将自动前置带入跨平台增量历史，无需额外同步开销。",
          "info"
        );
      }
      ctx.toast(`${updated.name} 已热切换至 ${updated.active_harness}`, "ok");
    } finally {
      state.switching = false;
      renderHeader();
      renderComposerControls();
    }
  }

  async function checkCurrentThreadPlansMd({ notifyOnChange = false } = {}) {
    const t = currentThread();
    if (!t || !t.plans_md) return;
    const convAtStart = state.selectedConvId;
    const data = await apiFetch("/api/plans/projects").catch(() => null);
    if (!data || !Array.isArray(data.items) || state.selectedConvId !== convAtStart) return;
    const item = data.items.find((x) => x.plans_md === t.plans_md);
    if (!item || !item.status) return;

    const prev = state.projectPlanSnapshots.get(t.plans_md) || null;
    state.projectPlanSnapshots.set(t.plans_md, item.status);
    renderHeader();

    if (notifyOnChange && prev && prev.sha256 && item.status.sha256 && prev.sha256 !== item.status.sha256) {
      if (item.status.state === "ready") {
        addNotice(
          "检测到 PLANS.md 已更新（可自动同步至计划编排）",
          `<div class="row" style="justify-content:space-between; flex-wrap:wrap; gap:8px;">
            <span>阶段「<strong>${esc(item.status.phase || "")}</strong>」· 共 <strong>${esc(item.status.unit_count)}</strong> 个执行单元</span>
            <button class="btn btn-sm btn-primary btn-open-plan-studio" data-open-plan="${esc(t.plans_md)}" type="button">在计划编排中打开</button>
          </div>`,
          "ok"
        );
      } else if (item.status.state === "error") {
        addNotice(
          "PLANS.md 已变更但存在格式错误",
          `<div class="alert alert-err">${esc(item.status.error || "解析失败")}</div>`,
          "err"
        );
      }
    }
  }

  async function loadTurnsAndSlash(convId) {
    const t = currentThread();
    const cwdParam = t && t.cwd ? `?cwd=${encodeURIComponent(t.cwd)}` : "";
    const [turnsData, slashData] = await Promise.all([
      apiFetch(`/api/conversations/${encodeURIComponent(convId)}/turns`),
      apiFetch(`/api/conversations/${encodeURIComponent(convId)}/slash-commands${cwdParam}`),
    ]);
    if (state.selectedConvId !== convId) return;
    state.turns = turnsData.items || [];
    state.runtime = turnsData.runtime || { active: false, conversation_id: convId };
    state.slashCommands = slashData.items || [];
    renderHeader();
    renderTimeline(true);
    renderComposerControls();
  }

  function bindStream(convId) {
    closeStream();
    state.replayDone = false;
    state.activeSnapshotId = null;

    state.streamClose = connectConversationStream(convId, {
      onEvent(ev) {
        if (state.selectedConvId !== convId) return;
        const type = ev.type;

        if (type === "snapshot") {
          state.runtime = ev.runtime || { active: false, conversation_id: convId };
          state.activeSnapshotId = state.runtime.active ? state.runtime.id : null;
          if (!state.runtime.active) {
            state.liveTurn = null;
          } else {
            state.liveTurn = {
              id: state.runtime.id,
              kind: state.runtime.kind,
              source: state.runtime.kind === "plan_run" ? "flowforge" : "workbench",
              prompt: state.runtime.prompt || (state.runtime.caption ? `Unit ${state.runtime.unit_id}: ${state.runtime.caption}` : ""),
              text: "",
              tools: [],
              statusText: "运行中",
            };
          }
          renderHeader();
          renderLiveTurn();
          renderComposerControls();
          return;
        }

        if (type === "replay_done") {
          state.replayDone = true;
          renderLiveTurn();
          return;
        }

        // During history replay before replay_done, ignore events from already-finished turns
        if (!state.replayDone) {
          const evId = ev.turn_id || ev.run_id || ev.id;
          if (!state.activeSnapshotId || evId !== state.activeSnapshotId) {
            return;
          }
        }

        if (type === "chat_start") {
          state.runtime = { active: true, kind: "chat_turn", id: ev.turn_id, conversation_id: convId, prompt: ev.prompt };
          state.liveTurn = {
            id: ev.turn_id,
            kind: "chat_turn",
            source: "workbench",
            prompt: ev.prompt || "",
            text: "",
            tools: [],
            statusText: "执行中...",
          };
          renderSidebar();
          renderHeader();
          renderLiveTurn();
          renderComposerControls();
          scrollToBottom(true);
          return;
        }

        if (type === "unit_start") {
          state.runtime = {
            ...(state.runtime || {}),
            active: true,
            kind: "plan_run",
            id: ev.run_id,
            conversation_id: convId,
            unit_id: ev.unit_id,
            caption: ev.caption,
          };
          state.liveTurn = {
            id: ev.run_id,
            kind: "plan_run",
            source: "flowforge",
            prompt: ev.prompt || (ev.script ? `$ ${ev.script}` : `Unit ${ev.unit_id}: ${ev.caption || ""}`),
            caption: `FFa 计划 Unit ${ev.unit_id}: ${ev.caption || ""}`,
            text: "",
            tools: [],
            statusText: `Unit ${ev.unit_id} 执行中...`,
          };
          renderSidebar();
          renderHeader();
          renderLiveTurn();
          renderComposerControls();
          scrollToBottom(true);
          return;
        }

        if (type === "stream_event" && ev.payload) {
          if (!state.liveTurn) {
            state.liveTurn = {
              id: ev.turn_id || ev.run_id || "live",
              kind: ev.run_id ? "plan_run" : "chat_turn",
              source: ev.source || "workbench",
              prompt: "",
              text: "",
              tools: [],
              statusText: "运行中...",
            };
          }
          const inner = ev.payload;
          if (inner.event === "step_update" && inner.step_update) {
            const su = inner.step_update;
            if (su.step_type === "agent_response") {
              if (typeof su.text_delta === "string" && su.text_delta) {
                state.liveTurn.text += su.text_delta;
              }
              if (su.state === "DONE" && su.duration_seconds != null) {
                state.liveTurn.statusText = `响应完成 (${Number(su.duration_seconds).toFixed(1)}s)`;
              }
            } else if (su.step_type === "tool") {
              const existing = state.liveTurn.tools.find((t) => t.step_index === su.step_index);
              const detail = su.tool_info ? JSON.stringify(su.tool_info) : "";
              if (existing) {
                existing.state = su.state || existing.state;
                existing.tool_name = su.tool_name || existing.tool_name;
                existing.duration_seconds = su.duration_seconds;
                if (detail) existing.detail = detail;
              } else {
                state.liveTurn.tools.push({
                  step_index: su.step_index,
                  tool_name: su.tool_name || (su.tool_info && su.tool_info.name) || "tool",
                  state: su.state || "ACTIVE",
                  duration_seconds: su.duration_seconds,
                  detail,
                });
              }
            }
            renderLiveTurn();
          } else if (inner.event === "timeout_warning") {
            state.liveTurn.statusText = "耗时提醒（仍在运行中）";
            renderLiveTurn();
            addNotice(
              "长耗时提醒（进程未中断）",
              `<div class="alert alert-warn">${esc(inner.message || "本轮执行耗时较长，进程仍在继续运行。")}</div>`,
              "warn"
            );
            ctx.toast(inner.message || "本轮耗时较长，进程仍在运行", "warn");
          }
          return;
        }

        if (type === "script_output" && state.liveTurn) {
          state.liveTurn.text += ev.text || "";
          renderLiveTurn();
          return;
        }

        if (type === "interrupt_sent") {
          if (state.liveTurn) {
            state.liveTurn.statusText = "已发送 SIGINT 中断信号...";
            renderLiveTurn();
          } else if (inner.event === "timeout_warning") {
            state.liveTurn.statusText = "耗时提醒（仍在运行中）";
            renderLiveTurn();
            addNotice(
              "长耗时提醒（进程未中断）",
              `<div class="alert alert-warn">${esc(inner.message || "本轮执行耗时较长，进程仍在继续运行。")}</div>`,
              "warn"
            );
            ctx.toast(inner.message || "本轮耗时较长，进程仍在运行", "warn");
          }
          return;
        }

        if (type === "chat_end" || type === "unit_end") {
          if (state.liveTurn) {
            if (ev.error) {
              state.liveTurn.error = ev.error;
              state.liveTurn.statusText = `结束 (${ev.outcome || "failed"}): ${ev.error}`;
            } else {
              state.liveTurn.statusText = `完成 (${ev.outcome || "completed"})`;
            }
            renderLiveTurn();
          }
          if (state.replayDone) {
            Promise.all([loadTurnsAndSlash(convId), loadThreads()]).then(() => {
              if (type === "chat_end" || (ev.outcome && ev.outcome !== "completed")) {
                state.liveTurn = null;
                renderLiveTurn();
              }
              checkCurrentThreadPlansMd({ notifyOnChange: true }).catch(() => {});
            }).catch(() => {});
          }
          return;
        }

        if (type === "worker_done" || type === "run_completed" || type === "pause" || type === "runner_error") {
          state.runtime = { active: false, conversation_id: convId };
          if (ev.error && state.liveTurn) {
            state.liveTurn.error = ev.error;
          }
          if (state.replayDone) {
            state.liveTurn = null;
            Promise.all([loadTurnsAndSlash(convId), loadThreads()]).catch(() => {});
          } else {
            renderHeader();
            renderLiveTurn();
            renderComposerControls();
          }
        }
      },
      onError() {
        // SSE auto-reconnects when server is alive
      },
    });
  }

  async function selectConversation(convId) {
    if (!convId) return;
    let matched = allThreads().find((t) => t.conversation_id === convId);
    if (!matched) {
      matched = {
        name: `会话 ${convId.slice(0, 8)}`,
        thread_type: "adhoc",
        group: "临时会话",
        conversation_id: convId,
        active_harness: "agy",
        cwd: "",
        plans_md: null,
        plans_js: null,
        registered: false,
        runtime: { active: false, conversation_id: convId },
      };
      state.adhocThreads.push(matched);
    }
    state.selectedThreadName = matched.registered ? matched.name : null;
    state.selectedConvId = convId;
    state.liveTurn = null;
    state.localNotices = [];
    state.pendingAttachments = [];
    renderAttachmentsBar();
    renderSidebar();
    await Promise.all([loadModels(matched.active_harness || "agy"), loadTurnsAndSlash(convId)]);
    checkCurrentThreadPlansMd({ notifyOnChange: false }).catch(() => {});
    bindStream(convId);
  }

  function addNotice(title, bodyHtml, kind = "info") {
    state.localNotices.push({ title, bodyHtml, kind, ts: new Date().toTimeString().slice(0, 8) });
    renderNotices();
    scrollToBottom(true);
  }

  async function copyTuiCommand() {
    const t = currentThread();
    if (!t) return;
    let cmd = t.cwd ? `cd ${t.cwd} && agy -r ${t.conversation_id}` : `agy -r ${t.conversation_id}`;
    try {
      const res = await apiFetch(`/api/conversations/${encodeURIComponent(t.conversation_id)}/tui-cmd`);
      if (res && res.command) cmd = res.command;
    } catch {
      // fallback to local string
    }
    try {
      await navigator.clipboard.writeText(cmd);
      ctx.toast(`已复制：${cmd}`, "ok");
    } catch {
      ctx.toast(cmd, "ok");
    }
  }

  async function handleWorkbenchCommand(raw) {
    const trimmed = raw.trim();
    const [cmd, ...restParts] = trimmed.split(/\s+/);
    const arg = restParts.join(" ").trim();
    const convId = state.selectedConvId;

    if (cmd === "/help") {
      const groups = { workbench: [], skill: [], agy: [] };
      for (const item of state.slashCommands) {
        (groups[item.category] || groups.agy).push(item);
      }
      const mkRows = (arr) =>
        arr
          .map(
            (c) =>
              `<li><code class="mono">${esc(c.usage || c.command)}</code> — ${esc(c.description)}</li>`
          )
          .join("");
      addNotice(
        "工作台命令与可用技能指南",
        `<div class="stack">
          <div><strong>工作台本地命令</strong><ul>${mkRows(groups.workbench)}</ul></div>
          <div><strong>当前工作区技能（发送时附带激活指令）</strong><ul>${mkRows(groups.skill) || "<li>暂无（需注册 cwd）</li>"}</ul></div>
          <div><strong>AGY 原生命令（随消息发送给 agy）</strong><ul>${mkRows(groups.agy)}</ul></div>
          <div class="muted">快捷键：<code class="mono">Enter</code> 发送 · <code class="mono">Shift+Enter</code> 换行 · 输入 <code class="mono">/</code> 唤起面板（<code class="mono">↑/↓/Tab/Enter/Esc</code>）</div>
        </div>`
      );
      return true;
    }

    if (cmd === "/reload") {
      await loadThreads();
      if (convId) await loadTurnsAndSlash(convId);
      ctx.toast("已刷新线程注册表、历史对话与技能列表", "ok");
      return true;
    }

    if (cmd === "/mode") {
      const target = arg.toLowerCase();
      if (!target) {
        ctx.toast(`当前模式：${state.mode || "默认"}（用法：/mode plan | auto | accept-edits | default）`, "ok");
        return true;
      }
      if (target === "default" || target === "null") {
        state.mode = "";
      } else if (["plan", "auto", "accept-edits"].includes(target)) {
        state.mode = target;
        if (target === "plan") {
          state.dangerouslySkipPermissions = false;
        }
      } else {
        ctx.toast(`不支持的模式 ${target}，可选：plan / auto / accept-edits / default`, "err");
        return true;
      }
      renderComposerControls();
      ctx.toast(`执行模式已切换为：${state.mode || "默认"}`, "ok");
      return true;
    }

    if (cmd === "/model") {
      if (!arg) {
        ctx.toast(`当前模型：${state.model || "默认"}（用法：/model <slug> | default）`, "ok");
        return true;
      }
      state.model = arg === "default" || arg === "null" ? "" : arg;
      renderComposerControls();
      ctx.toast(`模型已切换为：${state.model || "默认"}`, "ok");
      return true;
    }

    if (cmd === "/compact") {
      if (!convId) return true;
      if (activeHarness() !== "agy") {
        ctx.toast(`当前引擎为 ${activeHarness()}，仅 agy 支持原生 /compact 压缩。`, "err");
        return true;
      }
      ctx.toast("正在压缩会话体积...", "ok");
      const res = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/compact`, {
        method: "POST",
        body: {},
      });
      const detail = res.stdout || res.stderr || `returncode=${res.returncode}`;
      addNotice(
        res.ok ? "会话压缩完成 (/compact)" : "会话压缩失败 (/compact)",
        `<pre class="code-block">${esc(detail)}</pre>`,
        res.ok ? "ok" : "err"
      );
      return true;
    }

    if (cmd === "/harness") {
      const target = arg.trim();
      if (!target) {
        ctx.toast(`当前引擎：${activeHarness()}（用法：/harness ${availableHarnesses().join(" | ")}）`, "ok");
        return true;
      }
      await switchThreadHarness(target);
      return true;
    }

    if (cmd === "/switch") {
      if (!arg) {
        ctx.toast("用法：/switch <线程名称或 ID 前缀>", "err");
        return true;
      }
      const q = arg.toLowerCase();
      const match = allThreads().find(
        (t) => t.name.toLowerCase().includes(q) || t.conversation_id.toLowerCase().startsWith(q)
      );
      if (!match) {
        ctx.toast(`未找到匹配「${arg}」的线程`, "err");
        return true;
      }
      await selectConversation(match.conversation_id);
      ctx.toast(`已切换到 ${match.name}`, "ok");
      return true;
    }

    if (cmd === "/plan-import") {
      const t = currentThread();
      if (!t || !t.plans_md) {
        ctx.toast("当前线程没有关联 PLANS.md", "err");
        return true;
      }
      ctx.openPlansMdInStudio(t.plans_md);
      return true;
    }

    if (cmd === "/tui") {
      await copyTuiCommand();
      return true;
    }

    return false;
  }

  function renderAttachmentsBar() {
    const bar = container.querySelector("#composer-attachments");
    if (!bar) return;
    if (state.pendingAttachments.length === 0 && !state.uploadingImages) {
      bar.innerHTML = "";
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    const chips = state.pendingAttachments
      .map(
        (att, idx) => `
          <div class="attach-chip">
            <img class="chat-zoomable" src="${esc(att.url)}" alt="${esc(att.name)}" data-path="${esc(att.path)}" title="点击预览" />
            <span class="mono" style="font-size:11px; max-width:140px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(att.name)}</span>
            <button class="attach-remove" data-idx="${idx}" type="button" title="移除">×</button>
          </div>
        `
      )
      .join("");
    const uploadingBadge = state.uploadingImages
      ? `<span class="badge badge-running" style="align-self:center;">上传图片中...</span>`
      : "";
    bar.innerHTML = `${chips}${uploadingBadge}`;
    bar.querySelectorAll(".attach-remove").forEach((btn) => {
      btn.onclick = () => {
        state.pendingAttachments.splice(Number(btn.dataset.idx), 1);
        renderAttachmentsBar();
        renderComposerControls();
      };
    });
    bar.querySelectorAll(".chat-zoomable").forEach((img) => {
      img.onclick = () => openImageLightbox(img);
    });
  }

  function openImageLightbox(img) {
    const pathNote = img.dataset.path || img.src;
    ctx.openModal(
      img.alt || "图片预览",
      `<div class="lightbox-wrap">
        <img src="${esc(img.src)}" alt="${esc(img.alt || "")}" class="lightbox-img" />
        <div class="muted mono" style="margin-top:8px; word-break:break-all; font-size:11px;">${esc(pathNote)}</div>
      </div>`
    );
  }

  async function uploadImageFile(file) {
    const convId = state.selectedConvId;
    if (!convId) {
      ctx.toast("请先选择一个会话后再上传图片", "err");
      return;
    }
    state.uploadingImages = true;
    renderAttachmentsBar();
    renderComposerControls();
    try {
      const fd = new FormData();
      fd.append("file", file, file.name || "screenshot.png");
      const resp = await fetch(`/api/conversations/${encodeURIComponent(convId)}/uploads`, {
        method: "POST",
        body: fd,
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(data.error || `${resp.status} ${resp.statusText}`);
      }
      state.pendingAttachments.push(data);
    } catch (err) {
      ctx.toast(`图片上传失败：${err.message}`, "err");
    } finally {
      state.uploadingImages = false;
      renderAttachmentsBar();
      renderComposerControls();
    }
  }

  async function sendPrompt() {
    const convId = state.selectedConvId;
    const t = currentThread();
    const raw = state.draft;
    const hasImages = state.pendingAttachments.length > 0;
    if (!convId || (!raw.trim() && !hasImages)) return;

    if (raw.trim().startsWith("/") && !hasImages) {
      const firstTok = raw.trim().split(/\s+/)[0];
      const wbSet = new Set(["/help", "/reload", "/mode", "/model", "/compact", "/switch", "/harness", "/plan-import", "/tui"]);
      if (wbSet.has(firstTok)) {
        try {
          await handleWorkbenchCommand(raw);
          state.draft = "";
          state.paletteOpen = false;
          const ta = container.querySelector("#chat-input");
          if (ta) ta.value = "";
          renderSlashPalette();
        } catch (err) {
          ctx.toast(err.message, "err");
        }
        return;
      }
    }

    if (effectiveRuntime().active) {
      ctx.toast("当前会话正在执行中，请等待完成或先点击「停止 (SIGINT)」", "err");
      return;
    }

    let finalPrompt = raw;
    if (hasImages) {
      const baseText = raw.trim() ? raw.replace(/\s+$/, "") : "请查看附图。";
      const listLines = state.pendingAttachments.map((att) => `- ${att.path}`).join("\n");
      finalPrompt = `${baseText}\n\n[用户附图，请使用 read_file 查看]\n${listLines}`;
    }

    const overrides = {
      mode: state.mode || null,
      model: state.model || null,
      dangerously_skip_permissions: state.dangerouslySkipPermissions,
    };

    const body = {
      prompt: finalPrompt,
      overrides,
      harness: activeHarness(),
      effort: state.effort || null,
      images: hasImages ? state.pendingAttachments.map((att) => att.path) : [],
    };
    if (t && t.cwd) body.cwd = t.cwd;

    try {
      const res = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/chat`, {
        method: "POST",
        body,
      });
      state.runtime = res.runtime || { active: true, kind: "chat_turn", id: res.turn_id, conversation_id: convId };
      state.draft = "";
      state.pendingAttachments = [];
      state.paletteOpen = false;
      const ta = container.querySelector("#chat-input");
      if (ta) ta.value = "";
      renderAttachmentsBar();
      renderSlashPalette();
      renderHeader();
      renderComposerControls();
    } catch (err) {
      ctx.toast(err.message, "err");
    }
  }

  function updatePaletteFromDraft() {
    const text = state.draft;
    const m = text.match(/^\/([^\s]*)$/);
    if (!m) {
      state.paletteOpen = false;
      state.paletteItems = [];
      state.paletteIndex = 0;
      renderSlashPalette();
      return;
    }
    const q = m[1].toLowerCase();
    const filtered = state.slashCommands.filter(
      (c) =>
        c.name.toLowerCase().includes(q) ||
        c.command.toLowerCase().includes(q) ||
        String(c.description || "").toLowerCase().includes(q)
    );
    state.paletteItems = filtered;
    state.paletteOpen = filtered.length > 0;
    state.paletteIndex = 0;
    renderSlashPalette();
  }

  function applyPaletteChoice(item, { executeIfNoArg = false } = {}) {
    if (!item) return;
    if (executeIfNoArg && item.category === "workbench" && noArgWorkbenchCmd(item.command)) {
      state.draft = item.command;
      state.paletteOpen = false;
      renderSlashPalette();
      sendPrompt();
      return;
    }
    state.draft = `${item.command} `;
    state.paletteOpen = false;
    const ta = container.querySelector("#chat-input");
    if (ta) {
      ta.value = state.draft;
      ta.focus();
    }
    renderSlashPalette();
  }

  function buildShell() {
    container.innerHTML = `
      <div class="workbench-layout">
        <aside class="panel thread-sidebar">
          <div class="panel-header">
            <h3>项目线程</h3>
            <button id="wb-refresh-threads" class="btn btn-sm" type="button">刷新</button>
          </div>
          <div class="panel-body stack" style="gap:8px;">
            <input id="wb-thread-filter" class="input" type="text" placeholder="搜索项目名 / 群 / ID..." value="${esc(state.filterText)}" />
            <div id="wb-thread-list" class="stack" style="gap:6px;"></div>
            <details class="tool-card">
              <summary class="muted">按 ID 打开任意会话</summary>
              <form id="wb-adhoc-form" class="stack" style="margin-top:8px; gap:6px;">
                <input id="wb-adhoc-id" class="input mono" type="text" placeholder="conversation_id (UUID)" required />
                <input id="wb-adhoc-cwd" class="input mono" type="text" placeholder="可选：工作目录绝对路径" />
                <button class="btn btn-sm" type="submit">打开会话</button>
              </form>
            </details>
          </div>
        </aside>

        <section class="panel chat-main">
          <div id="chat-header" class="panel-header chat-header"></div>
          <div id="chat-timeline" class="chat-timeline">
            <div id="chat-turns-container" class="stack" style="gap:12px;"></div>
            <div id="chat-notices-container" class="stack" style="gap:8px; margin-top:10px;"></div>
            <div id="live-turn-box"></div>
          </div>
          <div class="composer-box">
            <div id="slash-palette" class="slash-palette hidden"></div>
            <div id="composer-busy-banner" class="alert alert-warn hidden"></div>
            <div id="composer-attachments" class="composer-attachments hidden"></div>
            <input id="wb-image-input" type="file" accept="image/png,image/jpeg,image/gif,image/webp,image/bmp" multiple class="hidden" />
            <textarea id="chat-input" class="textarea chat-textarea" placeholder="输入消息直接对话（支持 Ctrl+V 粘贴截图或拖拽图片），或输入 / 查看全部命令与技能（Enter 发送，Shift+Enter 换行）"></textarea>
            <div id="composer-controls" class="row composer-controls"></div>
          </div>
        </section>
      </div>
    `;

    container.querySelector("#wb-refresh-threads").onclick = () => {
      loadThreads().catch((e) => ctx.toast(e.message, "err"));
    };
    container.querySelector("#wb-thread-filter").oninput = (e) => {
      state.filterText = e.target.value;
      renderSidebar();
    };
    container.querySelector("#wb-adhoc-form").onsubmit = async (e) => {
      e.preventDefault();
      const cid = container.querySelector("#wb-adhoc-id").value.trim();
      const cwd = container.querySelector("#wb-adhoc-cwd").value.trim();
      if (!cid) return;
      state.adhocThreads.push({
        name: `会话 ${cid.slice(0, 8)}`,
        thread_type: "adhoc",
        group: "临时会话",
        conversation_id: cid,
        cwd,
        plans_md: null,
        plans_js: null,
        runtime: { active: false, conversation_id: cid },
      });
      await selectConversation(cid);
    };

    const ta = container.querySelector("#chat-input");
    const fileInput = container.querySelector("#wb-image-input");
    const composerBox = container.querySelector(".composer-box");
    fileInput.onchange = async (e) => {
      const files = Array.from(e.target.files || []);
      fileInput.value = "";
      for (const f of files) {
        await uploadImageFile(f);
      }
    };
    ta.addEventListener("paste", async (e) => {
      const items = Array.from(e.clipboardData?.items || []);
      const imgFiles = items
        .filter((it) => it.kind === "file" && it.type.startsWith("image/"))
        .map((it) => it.getAsFile())
        .filter(Boolean);
      if (imgFiles.length === 0) return;
      e.preventDefault();
      for (const f of imgFiles) {
        await uploadImageFile(f);
      }
    });
    composerBox.addEventListener("dragover", (e) => {
      if (Array.from(e.dataTransfer?.types || []).includes("Files")) {
        e.preventDefault();
        composerBox.classList.add("drag-active");
      }
    });
    composerBox.addEventListener("dragleave", () => {
      composerBox.classList.remove("drag-active");
    });
    composerBox.addEventListener("drop", async (e) => {
      composerBox.classList.remove("drag-active");
      const files = Array.from(e.dataTransfer?.files || []).filter((f) => f.type.startsWith("image/") || IMAGE_EXT_RE.test(f.name || ""));
      if (files.length === 0) return;
      e.preventDefault();
      for (const f of files) {
        await uploadImageFile(f);
      }
    });
    ta.oninput = (e) => {
      state.draft = e.target.value;
      updatePaletteFromDraft();
    };
    ta.onkeydown = (e) => {
      if (state.paletteOpen && state.paletteItems.length > 0) {
        if (e.key === "ArrowDown") {
          e.preventDefault();
          state.paletteIndex = (state.paletteIndex + 1) % state.paletteItems.length;
          renderSlashPalette();
          return;
        }
        if (e.key === "ArrowUp") {
          e.preventDefault();
          state.paletteIndex = (state.paletteIndex - 1 + state.paletteItems.length) % state.paletteItems.length;
          renderSlashPalette();
          return;
        }
        if (e.key === "Tab") {
          e.preventDefault();
          applyPaletteChoice(state.paletteItems[state.paletteIndex], { executeIfNoArg: false });
          return;
        }
        if (e.key === "Escape") {
          e.preventDefault();
          state.paletteOpen = false;
          renderSlashPalette();
          return;
        }
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          applyPaletteChoice(state.paletteItems[state.paletteIndex], { executeIfNoArg: true });
          return;
        }
      }
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendPrompt();
      }
    };

    container.querySelector("#chat-timeline").addEventListener("click", async (e) => {
      const zoomImg = e.target.closest(".chat-zoomable");
      if (zoomImg) {
        openImageLightbox(zoomImg);
        return;
      }
      const openPlanBtn = e.target.closest(".btn-open-plan-studio");
      if (openPlanBtn) {
        const mdPath = openPlanBtn.dataset.openPlan;
        if (mdPath) {
          ctx.openPlansMdInStudio(mdPath);
        }
        return;
      }
      const btn = e.target.closest(".copy-code-btn");
      if (!btn) return;
      const codeEl = btn.closest(".md-code-wrap")?.querySelector("pre code");
      if (!codeEl) return;
      try {
        await navigator.clipboard.writeText(codeEl.textContent || "");
        btn.textContent = "已复制";
        setTimeout(() => { btn.textContent = "复制"; }, 1400);
      } catch {
        ctx.toast("复制失败，请手动选中复制", "err");
      }
    });
  }

  function renderSidebar() {
    const box = container.querySelector("#wb-thread-list");
    if (!box) return;
    const q = state.filterText.trim().toLowerCase();
    const list = allThreads().filter((t) => {
      if (!q) return true;
      return (
        t.name.toLowerCase().includes(q) ||
        String(t.group || "").toLowerCase().includes(q) ||
        t.conversation_id.toLowerCase().includes(q)
      );
    });

    if (list.length === 0) {
      box.innerHTML = `<div class="muted">${state.registry.error ? esc(state.registry.error) : "未找到线程"}</div>`;
      return;
    }

    const groups = new Map();
    for (const item of list) {
      const gName = item.group || (item.thread_type === "admin" ? "管理专员" : "未分组");
      if (!groups.has(gName)) groups.set(gName, []);
      groups.get(gName).push(item);
    }

    let html = "";
    for (const [gName, items] of groups.entries()) {
      html += `<div class="thread-group-label">${esc(gName)} (${items.length})</div>`;
      for (const item of items) {
        const active = state.selectedThreadName ? item.name === state.selectedThreadName : item.conversation_id === state.selectedConvId;
        const rt = (item.conversation_id === state.selectedConvId ? effectiveRuntime() : item.runtime) || {};
        const isBusy = Boolean(rt.active);
        const dotCls = isBusy ? "status-dot busy" : "status-dot idle";
        const statusText = isBusy ? (rt.kind === "plan_run" ? "FFa执行中" : "对话中") : "空闲";
        const hBadge = item.registered ? harnessBadgeHtml(item.active_harness || "agy") : "";
        html += `
          <div class="list-item ${active ? "active" : ""}" data-conv="${esc(item.conversation_id)}">
            <div style="min-width:0; flex:1;">
              <div class="row" style="gap:6px;">
                <span class="${dotCls}"></span>
                <strong style="word-break:break-word;">${esc(item.name)}</strong>
                ${hBadge}
              </div>
              <div class="muted mono" style="font-size:11px; margin-top:2px;">${esc(item.conversation_id.slice(0, 8))}…</div>
            </div>
            <span class="badge ${isBusy ? "badge-running" : "badge-pending"}">${statusText}</span>
          </div>
        `;
      }
    }

    box.innerHTML = html;
    box.querySelectorAll("[data-conv]").forEach((el) => {
      el.onclick = () => selectConversation(el.dataset.conv).catch((err) => ctx.toast(err.message, "err"));
    });
  }

  function renderHeader() {
    const hdr = container.querySelector("#chat-header");
    if (!hdr) return;
    const t = currentThread();
    if (!t) {
      hdr.innerHTML = '<div class="muted">请从左侧选择一个项目线程开始对话或实时监控</div>';
      return;
    }
    const rt = effectiveRuntime();
    let rtPill = '<span class="badge badge-pending">空闲</span>';
    if (rt.active) {
      const label = rt.kind === "plan_run"
        ? `FFa 计划执行中${rt.unit_id != null ? ` (Unit ${rt.unit_id})` : ""}${rt.pid ? ` · PID ${rt.pid}` : ""}`
        : `工作台对话中${rt.pid ? ` · PID ${rt.pid}` : ""}`;
      rtPill = `<span class="badge badge-running"><span class="status-dot busy" style="margin-right:5px;"></span>${esc(label)}</span>`;
    }

    const snap = t.plans_md ? state.projectPlanSnapshots.get(t.plans_md) : null;
    const planBtnLabel = snap && snap.state === "ready"
      ? `打开 PLANS.md (${snap.unit_count} 单元)`
      : "打开 PLANS.md";

    const isBusy = Boolean(rt.active);
    const curH = t.active_harness || "agy";
    const raReady = Boolean(state.registry.ra_enabled && t.registered);
    const hList = availableHarnesses();
    const harnessOpts = hList.map(
      (h) => `<option value="${esc(h)}" ${h === curH ? "selected" : ""}>${esc(h)}</option>`
    );
    const lazyNote = curH === "agy" && t.pending_delta_from_seq != null
      ? `<span class="badge badge-pending" title="切回 AGY 后的跨平台历史将在下轮发送时自动带入">待惰性同步</span>`
      : "";

    hdr.innerHTML = `
      <div style="min-width:0;">
        <div class="row" style="gap:8px; flex-wrap:wrap;">
          <h2>${esc(t.name)}</h2>
          ${t.group ? `<span class="badge badge-unknown">${esc(t.group)}</span>` : ""}
          ${harnessBadgeHtml(curH)}
          ${lazyNote}
          ${rtPill}
        </div>
        <div class="muted mono" style="margin-top:3px; word-break:break-all;">
          ${esc(t.conversation_id)}${t.cwd ? ` · ${esc(t.cwd)}` : ""}
        </div>
      </div>
      <div class="row" style="flex-wrap:wrap;">
        ${t.registered ? `<select id="wb-harness-select" class="select" style="width:auto;" ${isBusy || state.switching || !raReady ? "disabled" : ""} title="${raReady ? "热切换当前线程底层 CLI 引擎" : "未启用 Ra 多 Harness 配置"}">${harnessOpts.join("")}</select>` : ""}
        ${rt.active && rt.kind === "plan_run" && rt.id ? `<button id="wb-jump-run" class="btn btn-sm btn-primary" type="button">查看任务控制台</button>` : ""}
        ${t.plans_md ? `<button id="wb-import-plans" class="btn btn-sm" type="button">${esc(planBtnLabel)}</button>` : ""}
        <button id="wb-copy-tui" class="btn btn-sm" type="button">复制 TUI 命令</button>
        <button id="wb-reload-turns" class="btn btn-sm" type="button">刷新历史</button>
      </div>
    `;

    const hSel = hdr.querySelector("#wb-harness-select");
    if (hSel) {
      hSel.onchange = (e) => {
        switchThreadHarness(e.target.value).catch((err) => {
          ctx.toast(err.message, "err");
          renderHeader();
        });
      };
    }
    const jumpBtn = hdr.querySelector("#wb-jump-run");
    if (jumpBtn) jumpBtn.onclick = () => ctx.openRunInMonitor(rt.id);
    const impBtn = hdr.querySelector("#wb-import-plans");
    if (impBtn) impBtn.onclick = () => ctx.openPlansMdInStudio(t.plans_md);
    hdr.querySelector("#wb-copy-tui").onclick = copyTuiCommand;
    hdr.querySelector("#wb-reload-turns").onclick = () => {
      loadTurnsAndSlash(t.conversation_id).catch((e) => ctx.toast(e.message, "err"));
    };
  }

  function renderTimeline(forceScroll = false) {
    const box = container.querySelector("#chat-turns-container");
    if (!box) return;
    if (!state.selectedConvId) {
      box.innerHTML = '<div class="muted">未选择会话</div>';
      return;
    }
    if (state.turns.length === 0) {
      box.innerHTML = '<div class="muted">该会话暂无历史对话记录，发送首条消息即可开始。</div>';
    } else {
      box.innerHTML = state.turns
        .map((turn) => {
          const userTexts = (turn.inputs || []).map((i) => i.text || i.raw_content || "").filter(Boolean).join("\n\n");
          const toolItems = [];
          const responseParts = [];
          const errParts = [];
          let lastModel = null;

          for (const out of turn.outputs || []) {
            if (out.model) lastModel = out.model;
            if (Array.isArray(out.tool_calls) && out.tool_calls.length > 0) {
              for (const tc of out.tool_calls) {
                toolItems.push(tc);
              }
            }
            if (out.error) {
              errParts.push(out.error);
            }
            if (out.text && (out.step_type === "PLANNER_RESPONSE" || out.step_type === "ERROR_MESSAGE")) {
              responseParts.push(out.text);
            }
          }

          const toolsHtml = toolItems.length
            ? `<details class="tool-card">
                <summary class="muted">工具调用（${toolItems.length} 次）</summary>
                <div class="stack" style="margin-top:6px; gap:4px;">
                  ${toolItems.map((tc) => `<div class="mono" style="font-size:11px;">• <strong>${esc(tc.name || "tool")}</strong> ${esc(JSON.stringify(tc.args || tc))}</div>`).join("")}
                </div>
              </details>`
            : "";

          const replyHtml = responseParts.length
            ? `<div class="msg-bubble msg-assistant md-content">${renderMarkdown(responseParts.join("\n\n"))}</div>`
            : "";

          const errHtml = errParts.length
            ? `<div class="alert alert-err" style="margin-top:6px;">${esc(errParts.join("; "))}</div>`
            : "";

          const statusCls = turn.status === "DONE" ? "badge-completed" : (turn.status === "ERROR" || turn.status === "CANCELED" ? "badge-failed" : "badge-pending");

          return `
            <article class="msg-turn">
              <div class="row" style="justify-content:space-between; margin-bottom:6px;">
                <div class="row" style="gap:6px;">
                  <span class="mono muted">#${turn.turn_index + 1}</span>
                  ${sourceBadgeHtml(turn.source)}
                  <span class="badge ${statusCls}">${esc(turn.status || "DONE")}</span>
                  ${lastModel ? `<span class="muted mono" style="font-size:11px;">${esc(lastModel)}</span>` : ""}
                </div>
                <span class="muted mono" style="font-size:11px;">${esc(formatTime(turn.started_at))}</span>
              </div>
              ${renderUserBubbleHtml(userTexts)}
              ${toolsHtml}
              ${replyHtml}
              ${errHtml}
            </article>
          `;
        })
        .join("");
    }
    renderNotices();
    renderLiveTurn();
    scrollToBottom(forceScroll);
  }

  function renderNotices() {
    const box = container.querySelector("#chat-notices-container");
    if (!box) return;
    box.innerHTML = state.localNotices
      .map(
        (n) => `
          <div class="msg-turn notice-card ${n.kind === "err" ? "notice-err" : (n.kind === "warn" ? "notice-warn" : "")}">
            <div class="row" style="justify-content:space-between; margin-bottom:6px;">
              <strong>${esc(n.title)}</strong>
              <span class="muted mono">${esc(n.ts)}</span>
            </div>
            <div>${n.bodyHtml}</div>
          </div>
        `
      )
      .join("");
  }

  function renderLiveTurn() {
    const box = container.querySelector("#live-turn-box");
    if (!box) return;
    const live = state.liveTurn;
    if (!live) {
      box.innerHTML = "";
      return;
    }

    const toolsHtml = live.tools.length
      ? `<div class="stack" style="gap:4px; margin:8px 0;">
          ${live.tools
            .map((t) => {
              const badge = t.state === "DONE" ? "badge-completed" : "badge-running";
              const dur = t.duration_seconds != null ? ` · ${Number(t.duration_seconds).toFixed(2)}s` : "";
              return `<div class="tool-live-row"><span class="badge ${badge}">${esc(t.state)}</span> <span class="mono">${esc(t.tool_name)}</span><span class="muted mono">${esc(dur)}</span></div>`;
            })
            .join("")}
        </div>`
      : "";

    box.innerHTML = `
      <article class="msg-turn msg-live">
        <div class="row" style="justify-content:space-between; margin-bottom:6px;">
          <div class="row" style="gap:6px;">
            ${sourceBadgeHtml(live.source)}
            <span class="badge badge-running"><span class="status-dot busy" style="margin-right:5px;"></span>${esc(live.statusText || "实时执行中")}</span>
            ${live.caption ? `<span class="muted">${esc(live.caption)}</span>` : ""}
          </div>
          <span class="muted mono">${esc(live.id)}</span>
        </div>
        ${renderUserBubbleHtml(live.prompt)}
        ${toolsHtml}
        ${live.text ? `<div class="msg-bubble msg-assistant md-content">${renderMarkdown(live.text)}</div>` : '<div class="muted" style="padding:6px 0;">等待模型流式输出...</div>'}
        ${live.error ? `<div class="alert alert-err" style="margin-top:6px;">${esc(live.error)}</div>` : ""}
      </article>
    `;
    scrollToBottom(false);
  }

  function renderSlashPalette() {
    const pal = container.querySelector("#slash-palette");
    if (!pal) return;
    if (!state.paletteOpen || state.paletteItems.length === 0) {
      pal.classList.add("hidden");
      pal.innerHTML = "";
      return;
    }
    pal.classList.remove("hidden");
    pal.innerHTML = state.paletteItems
      .map(
        (item, idx) => `
          <div class="slash-item ${idx === state.paletteIndex ? "active" : ""}" data-idx="${idx}">
            <div class="row" style="gap:8px;">
              ${categoryLabel(item.category)}
              <strong class="mono">${esc(item.command)}</strong>
              <span class="muted mono" style="font-size:11px;">${esc(item.usage || "")}</span>
            </div>
            <div class="muted" style="margin-top:2px;">${esc(item.description)}</div>
          </div>
        `
      )
      .join("");

    pal.querySelectorAll(".slash-item").forEach((el) => {
      el.onmousedown = (e) => {
        e.preventDefault();
        applyPaletteChoice(state.paletteItems[Number(el.dataset.idx)], { executeIfNoArg: true });
      };
    });
  }

  function renderComposerControls() {
    const bar = container.querySelector("#composer-controls");
    const banner = container.querySelector("#composer-busy-banner");
    const ta = container.querySelector("#chat-input");
    if (!bar) return;

    const rt = effectiveRuntime();
    const isBusy = Boolean(rt.active);
    if (banner) {
      if (isBusy) {
        banner.classList.remove("hidden");
        banner.textContent = rt.kind === "plan_run"
          ? `当前会话正在执行 FFa 计划 (${rt.id})，发送框已锁定以防双进程写冲突；可直接观战或点击「停止 (SIGINT)」。`
          : `当前对话正在运行中 (${rt.id})，请等待本轮结束或点击「停止 (SIGINT)」中断。`;
      } else {
        banner.classList.add("hidden");
      }
    }
    if (ta) {
      ta.disabled = !state.selectedConvId;
    }

    const modelOpts = [
      `<option value="" ${state.model === "" ? "selected" : ""}>模型：默认</option>`,
      ...state.models.map(
        (m) => `<option value="${esc(m.slug)}" ${state.model === m.slug ? "selected" : ""}>${esc(m.slug)}${m.label && m.label !== m.slug ? ` (${esc(m.label)})` : ""}</option>`
      ),
    ];
    if (state.model && !state.models.some((m) => m.slug === state.model)) {
      modelOpts.push(`<option value="${esc(state.model)}" selected>${esc(state.model)}</option>`);
    }

    const curH = activeHarness();
    const effOpts = state.supportedEfforts.length > 0
      ? [
          `<option value="" ${state.effort === "" ? "selected" : ""}>推理：默认</option>`,
          ...state.supportedEfforts.map((lv) => `<option value="${esc(lv)}" ${state.effort === lv ? "selected" : ""}>effort: ${esc(lv)}</option>`),
        ]
      : [];

    bar.innerHTML = `
      <select id="wb-mode-select" class="select" style="width:auto;">
        <option value="" ${state.mode === "" ? "selected" : ""}>模式：默认</option>
        <option value="plan" ${state.mode === "plan" ? "selected" : ""}>plan（只读规划）</option>
        <option value="auto" ${state.mode === "auto" ? "selected" : ""}>auto</option>
        <option value="accept-edits" ${state.mode === "accept-edits" ? "selected" : ""}>accept-edits</option>
      </select>
      <select id="wb-model-select" class="select" style="width:auto; max-width:240px;">
        ${modelOpts.join("")}
      </select>
      ${effOpts.length > 0 ? `<select id="wb-effort-select" class="select" style="width:auto;">${effOpts.join("")}</select>` : ""}
      <label class="row muted" style="gap:5px; cursor:pointer;" title="headless 模式无交互弹窗；plan 只读模式一般无需勾选，授权执行读写或 SSH 任务时按需勾选">
        <input id="wb-skip-perms" type="checkbox" ${state.dangerouslySkipPermissions ? "checked" : ""} />
        跳过权限确认
      </label>
      <div style="flex:1;"></div>
      <button id="wb-attach-img-btn" class="btn btn-sm" type="button" ${!state.selectedConvId || state.uploadingImages ? "disabled" : ""}>📎 图片</button>
      <button id="wb-help-btn" class="btn btn-sm btn-ghost" type="button">/help</button>
      ${isBusy ? `<button id="wb-stop-btn" class="btn btn-danger" type="button">停止 (SIGINT)</button>` : ""}
      <button id="wb-send-btn" class="btn btn-primary" type="button" ${!state.selectedConvId || isBusy || state.uploadingImages || state.switching ? "disabled" : ""}>发送</button>
    `;

    bar.querySelector("#wb-attach-img-btn").onclick = () => {
      container.querySelector("#wb-image-input")?.click();
    };

    bar.querySelector("#wb-mode-select").onchange = (e) => {
      state.mode = e.target.value;
      if (state.mode === "plan") {
        state.dangerouslySkipPermissions = false;
        renderComposerControls();
      }
    };
    bar.querySelector("#wb-model-select").onchange = (e) => {
      state.model = e.target.value;
      writePref(MODEL_PREF_KEY, curH, state.model);
    };
    const effSel = bar.querySelector("#wb-effort-select");
    if (effSel) {
      effSel.onchange = (e) => {
        state.effort = e.target.value;
        writePref(EFFORT_PREF_KEY, curH, state.effort);
      };
    }
    bar.querySelector("#wb-skip-perms").onchange = (e) => {
      state.dangerouslySkipPermissions = e.target.checked;
    };
    bar.querySelector("#wb-help-btn").onclick = () => {
      handleWorkbenchCommand("/help").catch(() => {});
    };
    const stopBtn = bar.querySelector("#wb-stop-btn");
    if (stopBtn) {
      stopBtn.onclick = async () => {
        if (!state.selectedConvId) return;
        try {
          const res = await apiFetch(`/api/conversations/${encodeURIComponent(state.selectedConvId)}/interrupt`, {
            method: "POST",
            body: {},
          });
          ctx.toast(res.signal_sent ? "已发送 SIGINT 中断当前执行" : "当前无活动子进程可中断", res.signal_sent ? "ok" : "err");
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
    }
    bar.querySelector("#wb-send-btn").onclick = sendPrompt;
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(() => {
      if (state.isVisible) {
        loadThreads().catch(() => {});
      }
    }, 4000);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  return {
    async init() {
      buildShell();
      await Promise.all([loadModels(), loadThreads({ autoSelect: true })]);
      startPolling();
    },
    onActivate() {
      state.isVisible = true;
      loadThreads().catch(() => {});
      startPolling();
    },
    onDeactivate() {
      state.isVisible = false;
      stopPolling();
    },
    selectConversation,
  };
}
