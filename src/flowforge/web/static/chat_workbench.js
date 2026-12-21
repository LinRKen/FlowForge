import {
  EFFORT_HINTS,
  apiFetch,
  composeModelSelection,
  connectConversationStream,
  connectRoomStream,
  esc,
  formatEffortLabel,
  getHarnessMeta,
  groupHarnessModels,
  harnessBadgeHtml,
  harnessIconHtml,
  modelBrandIconHtml,
  resolveModelSelection,
} from "./api.js";
import { createRoomAgentPanel } from "./wb_agent_panel.js";
import { renderContextMinimap } from "./wb_minimap.js";
import {
  bindRoomHeaderEvents,
  openArchiveRoomModal,
  openBlackboardModal,
  openCreateRoomModal,
  openRoomSettingsModal,
  openSpecEditorModal,
  openSyncRoomModal,
  renderRoomHeaderHtml,
  renderRoomLiveMembersHtml,
  renderRoomSpecBarHtml,
  renderRoomTimelineHtml,
  roomStatusBadgeHtml,
} from "./war_room.js";
import {
  openMonitorsDrawer,
  renderMonitorPillHtml,
  subscribeMonitors,
} from "./monitors_ui.js";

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
  const src = String(rawText ?? "").replace(
    /<(ffa-ui-protocol|ffa-skills-index|ffa-skill-activation|ffa-rules|ffa-team-message)(?:\s+[^>]*)?>[\s\S]*?<\/\1>\s*/gi,
    ""
  );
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
  const thumbsHtml = images.length
    ? `<div class="ag-user-attachments">${images
        .map(
          (img) =>
            `<img class="msg-thumb chat-zoomable" src="${esc(img.url)}" alt="${esc(img.name)}" data-path="${esc(img.path)}" title="点击放大查看" loading="lazy" />`
        )
        .join("")}</div>`
    : "";
  const textHtml = cleanText
    ? `<div class="ag-user-msg"><pre class="msg-user-pre">${esc(cleanText)}</pre></div>
       <div class="ag-user-actions">
         <button class="ag-footer-btn copy-user-btn" type="button" title="复制消息">
           <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
           <span>复制</span>
         </button>
       </div>`
    : "";
  return `<div class="ag-user-row">${thumbsHtml}${textHtml}</div>`;
}

function unescapeHtmlEntities(str) {
  return String(str ?? "")
    .replace(/&quot;/g, '"')
    .replace(/&gt;/g, ">")
    .replace(/&lt;/g, "<")
    .replace(/&amp;/g, "&");
}

function renderKatexExpr(rawExpr, displayMode = false) {
  const expr = String(rawExpr ?? "").trim();
  if (!expr) return "";
  const katexApi = typeof globalThis !== "undefined" ? globalThis.katex : null;
  if (katexApi && typeof katexApi.renderToString === "function") {
    try {
      return katexApi.renderToString(expr, {
        displayMode: Boolean(displayMode),
        throwOnError: false,
        strict: false,
        trust: false,
      });
    } catch {
      // fall through to safe escaped fallback
    }
  }
  return `<code class="md-math-fallback">${esc(expr)}</code>`;
}

function matchDisplayMathBlock(rawLines, startIdx) {
  if (startIdx >= rawLines.length) return null;
  const firstTrim = rawLines[startIdx].trim();

  if (firstTrim.startsWith("\\[")) {
    if (firstTrim.endsWith("\\]") && firstTrim.length >= 4) {
      const expr = firstTrim.slice(2, -2).trim();
      if (expr) {
        return { expr, rawBlock: rawLines[startIdx], nextIndex: startIdx + 1 };
      }
      return null;
    }
    for (let j = startIdx + 1; j < rawLines.length; j += 1) {
      const t = rawLines[j].trim();
      if (/^\u0000CB\d+\u0000$/.test(t)) return null;
      if (t.endsWith("\\]")) {
        const parts = [];
        const firstRest = firstTrim.slice(2).trim();
        if (firstRest) parts.push(firstRest);
        for (let k = startIdx + 1; k < j; k += 1) parts.push(rawLines[k]);
        const lastRest = t.slice(0, -2).trim();
        if (lastRest) parts.push(lastRest);
        const expr = parts.join("\n").trim();
        if (!expr) return null;
        return { expr, rawBlock: rawLines.slice(startIdx, j + 1).join("\n"), nextIndex: j + 1 };
      }
    }
    return null;
  }

  if (firstTrim.startsWith("$$")) {
    if (firstTrim.endsWith("$$") && firstTrim.length > 4) {
      const expr = firstTrim.slice(2, -2).trim();
      if (expr) {
        return { expr, rawBlock: rawLines[startIdx], nextIndex: startIdx + 1 };
      }
      return null;
    }
    if (firstTrim === "$$" || !firstTrim.slice(2).includes("$$")) {
      for (let j = startIdx + 1; j < rawLines.length; j += 1) {
        const t = rawLines[j].trim();
        if (/^\u0000CB\d+\u0000$/.test(t)) return null;
        if (t.endsWith("$$")) {
          const parts = [];
          const firstRest = firstTrim.slice(2).trim();
          if (firstRest) parts.push(firstRest);
          for (let k = startIdx + 1; k < j; k += 1) parts.push(rawLines[k]);
          const lastRest = t.slice(0, -2).trim();
          if (lastRest) parts.push(lastRest);
          const expr = parts.join("\n").trim();
          if (!expr) return null;
          return { expr, rawBlock: rawLines.slice(startIdx, j + 1).join("\n"), nextIndex: j + 1 };
        }
      }
    }
    return null;
  }

  return null;
}

function renderInlineMarkdown(escapedLine) {
  let out = escapedLine;
  const inlineCodes = [];
  const mathTokens = [];
  const imgs = [];
  out = out.replace(/`([^`\n]+)`/g, (_m, code) => {
    const idx = inlineCodes.length;
    inlineCodes.push(`<code>${code}</code>`);
    return `\u0000IC${idx}\u0000`;
  });
  const pushMath = (expr, displayMode) => {
    const idx = mathTokens.length;
    mathTokens.push(renderKatexExpr(unescapeHtmlEntities(expr), displayMode));
    return `\u0000MT${idx}\u0000`;
  };
  out = out.replace(/\\\[([^\n]+?)\\\]/g, (_m, expr) => pushMath(expr, true));
  out = out.replace(/\$\$([^$\n]+?)\$\$/g, (_m, expr) => pushMath(expr, true));
  out = out.replace(/\\\(([^\n]+?)\\\)/g, (_m, expr) => pushMath(expr, false));
  out = out.replace(/(?<!\\)\$(?!\s)((?:\\\$|[^$\n])+?)(?<!\s)(?<!\\)\$(?!\d)/g, (_m, expr) => pushMath(expr, false));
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
  out = out.replace(/\u0000MT(\d+)\u0000/g, (_m, i) => mathTokens[Number(i)] || "");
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

const REC_PREFIX_RE = /^\s*(?:\(\s*Recommended\s*\)|（\s*推荐\s*）|\[\s*Recommended\s*\]|【\s*推荐\s*】)\s*/i;
const OTHER_OPT_RE = /^(?:其他|其它|other)(?:\s*[（(].*[)）])?$/i;
const FFA_QUESTION_BLOCK_RE = /(`{3,})(?:ffa-question|ffa_question|ffa-options)[ \t]*\r?\n([\s\S]*?)\1/gi;
const FFA_QUESTION_PARTIAL_RE = /`{3,}(?:ffa-question|ffa_question|ffa-options)[\s\S]*$/i;

function parseFfaQuestionBlock(rawJson) {
  let parsed;
  try {
    parsed = JSON.parse(String(rawJson || "").trim());
  } catch {
    return null;
  }
  const rawList = Array.isArray(parsed)
    ? parsed
    : (Array.isArray(parsed?.questions)
      ? parsed.questions
      : (parsed && typeof parsed === "object" && parsed.question ? [parsed] : []));

  const questions = [];
  for (const item of rawList) {
    if (!item || typeof item !== "object") continue;
    const qText = String(item.question || item.title || item.prompt || "").trim();
    const rawOpts = Array.isArray(item.options) ? item.options : [];
    const opts = [];
    for (const o of rawOpts) {
      let label = "";
      let desc = "";
      if (typeof o === "string") {
        label = o;
      } else if (o && typeof o === "object") {
        label = String(o.label || o.text || o.value || "");
        desc = String(o.description || "").trim();
      }
      label = label.trim();
      if (!label) continue;
      const isRec = REC_PREFIX_RE.test(label) || Boolean(o && typeof o === "object" && o.recommended);
      const cleanLabel = label.replace(REC_PREFIX_RE, "").trim();
      if (!cleanLabel || OTHER_OPT_RE.test(cleanLabel)) continue;
      const fullText = desc ? `${cleanLabel} — ${desc}` : cleanLabel;
      opts.push({ text: fullText, recommended: isRec });
    }
    if (qText && opts.length > 0) {
      questions.push({
        question: qText,
        isMulti: Boolean(item.is_multi_select ?? item.multi_select ?? item.multiSelect),
        options: opts,
      });
    }
  }
  return questions.length > 0 ? { questions } : null;
}

function extractFfaQuestions(rawText, { isStreaming = false } = {}) {
  let src = String(rawText ?? "").replace(/\r\n/g, "\n");
  const questionSets = [];
  src = src.replace(FFA_QUESTION_BLOCK_RE, (full, _fence, body) => {
    const qSet = parseFfaQuestionBlock(body);
    if (!qSet) return full;
    questionSets.push(qSet);
    return "";
  });
  let isGeneratingCard = false;
  if (isStreaming && FFA_QUESTION_PARTIAL_RE.test(src)) {
    src = src.replace(FFA_QUESTION_PARTIAL_RE, "");
    isGeneratingCard = true;
  }
  return {
    cleanedText: src.trim(),
    questionSets,
    isGeneratingCard,
  };
}

const FFA_Q_SKIPPED_TEXT = "（已跳过，请按你的推荐方案或默认判断继续）";
const FFA_Q_SKIPPED_DISPLAY = "（已跳过）";

function isSkippedAnswerText(rawText) {
  const s = String(rawText ?? "").trim();
  return Boolean(s) && (s === FFA_Q_SKIPPED_DISPLAY || s === FFA_Q_SKIPPED_TEXT || s.startsWith("（已跳过"));
}

function parseAnsweredCardValues(qCount, rawReplyText) {
  const clean = String(rawReplyText ?? "").trim();
  const out = new Array(qCount).fill("");
  if (!clean || qCount <= 0) return out;
  if (qCount === 1) {
    out[0] = clean;
    return out;
  }
  let matchedAny = false;
  for (const line of clean.split(/\r?\n/)) {
    const m = line.match(/^Q(\d+)\s*[:：]\s*(.+)$/i);
    if (m) {
      const idx = Number(m[1]) - 1;
      if (idx >= 0 && idx < qCount) {
        out[idx] = m[2].trim();
        matchedAny = true;
      }
    }
  }
  if (!matchedAny) {
    out[0] = clean;
  }
  return out;
}

function renderQuestionCardHtml(
  qSet,
  {
    turnIdx,
    cardIdx,
    isInteractive = false,
    isAnswered = false,
    answerText = "",
    allowRechoose = false,
    answerTurnIdx = -1,
    collapsible = false,
  }
) {
  const qs = Array.isArray(qSet?.questions) ? qSet.questions : [];
  if (qs.length === 0) return "";

  if (isAnswered) {
    const answers = parseAnsweredCardValues(qs.length, answerText);
    const countLabel = `${qs.length} ${qs.length === 1 ? "question" : "questions"}`;
    const rechooseBtn = allowRechoose && answerTurnIdx >= 0
      ? `<button class="ag-footer-btn ffa-q-rechoose-btn" data-answer-turn-idx="${answerTurnIdx}" type="button" title="回撤该选择并重新作答">重选</button>`
      : "";
    const bodyHtml = qs.map((q, qIdx) => {
      const ans = answers[qIdx];
      const isSkipped = isSkippedAnswerText(ans);
      const displayAns = isSkipped ? FFA_Q_SKIPPED_DISPLAY : ans;
      const skippedCls = isSkipped ? " is-skipped" : "";
      return `
        <div class="ffa-q-answered-item">
          <div class="ffa-q-answered-q">${qs.length > 1 ? `${qIdx + 1}. ` : ""}${esc(q.question)}</div>
          ${displayAns ? `<div class="ffa-q-answered-a${skippedCls}">${esc(displayAns)}</div>` : ""}
        </div>
      `;
    }).join("");
    return `
      <div class="ffa-q-card is-answered" data-turn-idx="${turnIdx}" data-card-idx="${cardIdx}" data-qcount="${qs.length}">
        <div class="ffa-q-answered-head">
          <span class="ffa-q-answered-head-left">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="3"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
            <span>${esc(countLabel)}</span>
          </span>
          ${rechooseBtn}
        </div>
        <div class="ffa-q-answered-body">${bodyHtml}</div>
      </div>
    `;
  }

  const qIconSvg = `
    <span class="ffa-q-qicon" aria-hidden="true">
      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
        <circle cx="12" cy="12" r="9.5"/>
        <path d="M9.4 9.3a2.7 2.7 0 0 1 5.1.9c0 1.7-2.5 2.3-2.5 3.6"/>
        <circle cx="12" cy="17.2" r="0.6" fill="currentColor" stroke="none"/>
      </svg>
    </span>
  `;
  const useStepper = Boolean(collapsible && qs.length > 1);

  const itemsHtml = qs.map((q, qIdx) => {
    const optsHtml = q.options.map((opt, oIdx) => {
      const recTag = opt.recommended ? `<span class="ffa-q-rec-text">（推荐）</span>` : "";
      return `
        <button class="ffa-q-opt" type="button" data-q-idx="${qIdx}" data-opt-idx="${oIdx}" data-opt-text="${esc(opt.text)}" ${isInteractive ? "" : "disabled"}>
          <span class="ffa-q-num">${oIdx + 1}</span>
          <span class="ffa-q-opt-body">
            ${recTag}<span class="ffa-q-opt-text">${esc(opt.text)}</span>
          </span>
        </button>
      `;
    }).join("");

    const topPagerHtml = collapsible && qs.length > 1
      ? `
        <div class="ffa-q-pager-group">
          <button class="ffa-q-icon-btn ffa-q-prev-btn" type="button" title="上一题" ${qIdx === 0 ? "disabled" : ""}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>
          </button>
          <span class="ffa-q-pager-text">${qIdx + 1} / ${qs.length}</span>
          <button class="ffa-q-icon-btn ffa-q-next-btn" type="button" title="下一题" ${qIdx === qs.length - 1 ? "disabled" : ""}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>
          </button>
        </div>
      `
      : "";

    const topActionsHtml = collapsible
      ? `
        <div class="ffa-q-top-actions">
          ${topPagerHtml}
          <button class="ffa-q-icon-btn ffa-dock-collapse-btn" type="button" title="收起">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>
          </button>
          <button class="ffa-q-icon-btn ffa-q-dismiss-btn" type="button" title="取消提问（暂不继续）">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
          </button>
        </div>
      `
      : "";

    const otherNum = q.options.length + 1;
    const initAction = qs.length > 1 && qIdx < qs.length - 1 ? "next" : "submit";
    const initLabel = initAction === "next"
      ? '下一题 <span class="ffa-q-enter-glyph" aria-hidden="true">→</span>'
      : '提交 <span class="ffa-q-enter-glyph" aria-hidden="true">↵</span>';
    const bottomRowHtml = isInteractive
      ? `
        <div class="ffa-q-bottom-row">
          <div class="ffa-q-opt is-other" data-q-idx="${qIdx}" data-is-other="1">
            <span class="ffa-q-num">${otherNum}</span>
            <input class="ffa-q-other-input" type="text" data-q-idx="${qIdx}" placeholder="其他（输入你的回答）" />
          </div>
          <div class="ffa-q-actions">
            <button class="ffa-q-skip-btn ffa-q-skip-text" type="button" title="${qs.length > 1 ? "跳过本题并继续" : "跳过并按推荐/默认继续"}">跳过</button>
            <button class="ffa-q-primary-btn ffa-q-submit-btn" type="button" data-action="${initAction}" disabled>${initLabel}</button>
          </div>
        </div>
      `
      : "";

    const activeCls = !useStepper || qIdx === 0 ? "is-active" : "";
    const titlePrefix = !useStepper && qs.length > 1 ? `${qIdx + 1}. ` : "";
    const multiHint = q.isMulti ? `<span class="ffa-q-multi-hint">（多选）</span>` : "";
    const skippedHint = qs.length > 1 ? `<span class="ffa-q-skipped-hint">已跳过</span>` : "";

    return `
      <div class="ffa-q-item ${activeCls}" data-q-idx="${qIdx}" data-multi="${q.isMulti ? "1" : "0"}">
        <div class="ffa-q-top">
          <div class="ffa-q-title-wrap">
            ${qIconSvg}
            <div class="ffa-q-title-text">${titlePrefix}${esc(q.question)}${multiHint}${skippedHint}</div>
          </div>
          ${topActionsHtml}
        </div>
        <div class="ffa-q-opts">
          ${optsHtml}
        </div>
        ${bottomRowHtml}
      </div>
    `;
  }).join("");

  return `
    <div class="ffa-q-card ${collapsible ? "is-docked" : ""}" data-turn-idx="${turnIdx}" data-card-idx="${cardIdx}" data-qcount="${qs.length}" ${useStepper ? 'data-active-step="0"' : ""}>
      <div class="ffa-q-body">${itemsHtml}</div>
    </div>
  `;
}

function renderBlockCopyBtnHtml(rawText, { alwaysSubtle = false, title = "复制内容" } = {}) {
  const clean = String(rawText ?? "").trim();
  if (!clean) return "";
  const encoded = esc(clean).replace(/\n/g, "&#10;");
  return `<button class="md-block-copy-btn${alwaysSubtle ? " is-always-subtle" : ""}" type="button" data-copy-text="${encoded}" title="${esc(title)}"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg><span>复制</span></button>`;
}

export function renderMarkdown(rawText) {
  const src = String(rawText ?? "").replace(/\r\n/g, "\n");
  if (!src.trim()) return "";

  const codeBlocks = [];
  const withTokens = src.replace(
    /(^|\n)[ \t]*(`{3,})([^\n`]*)\n(?:([\s\S]*?)\n)?[ \t]*\2[ \t]*(?=\n|$)/g,
    (_m, lead, _fence, lang, body) => {
      const idx = codeBlocks.length;
      const safeLang = esc((lang || "").trim() || "text");
      const safeBody = esc(String(body ?? "").replace(/\n$/, ""));
      codeBlocks.push(
        `<div class="md-code-wrap"><div class="md-code-head"><span class="mono">${safeLang}</span><button class="btn btn-sm btn-ghost copy-code-btn" type="button">复制</button></div><pre class="code-block"><code>${safeBody}</code></pre></div>`
      );
      return `${lead}\n\u0000CB${idx}\u0000\n`;
    }
  );

  const rawLines = withTokens.split("\n");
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

    const mathBlock = matchDisplayMathBlock(rawLines, i);
    if (mathBlock) {
      const copyBtn = renderBlockCopyBtnHtml(mathBlock.expr, { alwaysSubtle: true, title: "复制公式 (LaTeX)" });
      const rendered = renderKatexExpr(mathBlock.expr, true);
      html.push(`<div class="md-copy-block md-math-wrap">${copyBtn}<div class="md-math-display">${rendered}</div></div>`);
      i = mathBlock.nextIndex;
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
      const rawTableLines = [rawLines[i], rawLines[i + 1]];
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        rawTableLines.push(rawLines[i]);
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      const thHtml = headers.map((h) => `<th>${h}</th>`).join("");
      const trHtml = rows
        .map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`)
        .join("");
      const copyBtn = renderBlockCopyBtnHtml(rawTableLines.join("\n"), { alwaysSubtle: true, title: "复制表格 (Markdown)" });
      html.push(`<div class="md-copy-block md-table-box">${copyBtn}<div class="md-table-wrap"><table><thead><tr>${thHtml}</tr></thead><tbody>${trHtml}</tbody></table></div></div>`);
      continue;
    }

    if (trimmed.startsWith("&gt;")) {
      const quoteLines = [];
      const rawQuoteLines = [];
      while (i < lines.length && lines[i].trim().startsWith("&gt;")) {
        rawQuoteLines.push(rawLines[i].trim().replace(/^>\s?/, ""));
        quoteLines.push(renderInlineMarkdown(lines[i].trim().replace(/^&gt;\s?/, "")));
        i += 1;
      }
      const copyBtn = renderBlockCopyBtnHtml(rawQuoteLines.join("\n"), { alwaysSubtle: true, title: "复制引用内容" });
      html.push(`<div class="md-copy-block md-quote-wrap">${copyBtn}<blockquote>${quoteLines.join("<br />")}</blockquote></div>`);
      continue;
    }

    if (/^[-*]\s+/.test(trimmed)) {
      const items = [];
      const rawListLines = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
        rawListLines.push(rawLines[i].trim());
        items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^[-*]\s+/, ""))}</li>`);
        i += 1;
      }
      const copyBtn = renderBlockCopyBtnHtml(rawListLines.join("\n"), { alwaysSubtle: false, title: "复制列表" });
      html.push(`<div class="md-copy-block md-list-wrap">${copyBtn}<ul>${items.join("")}</ul></div>`);
      continue;
    }

    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      const rawListLines = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        rawListLines.push(rawLines[i].trim());
        items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
        i += 1;
      }
      const copyBtn = renderBlockCopyBtnHtml(rawListLines.join("\n"), { alwaysSubtle: false, title: "复制列表" });
      html.push(`<div class="md-copy-block md-list-wrap">${copyBtn}<ol>${items.join("")}</ol></div>`);
      continue;
    }

    const para = [];
    const rawParaLines = [];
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
        (cur.startsWith("|") && i + 1 < lines.length && isTableDivider(lines[i + 1])) ||
        matchDisplayMathBlock(rawLines, i) !== null
      ) {
        break;
      }
      rawParaLines.push(rawLines[i]);
      para.push(renderInlineMarkdown(lines[i]));
      i += 1;
    }
    if (para.length) {
      const copyBtn = renderBlockCopyBtnHtml(rawParaLines.join("\n"), { alwaysSubtle: false, title: "复制段落" });
      html.push(`<div class="md-copy-block md-para-wrap">${copyBtn}<p>${para.join("<br />")}</p></div>`);
    }
  }

  return html.join("");
}

function formatTime(isoStr) {
  if (!isoStr) return "";
  const m = String(isoStr).match(/(\d{2}:\d{2}:\d{2})/);
  return m ? m[1] : String(isoStr);
}

function formatElapsedCompact(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return `${Math.max(1, s)}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return rem > 0 ? `${m}m ${rem}s` : `${m}m`;
}

function computeTurnDurationSeconds(turn) {
  const a = Date.parse(turn?.started_at || "");
  const b = Date.parse(turn?.completed_at || "");
  if (Number.isFinite(a) && Number.isFinite(b) && b - a >= 1000) {
    return (b - a) / 1000;
  }
  return null;
}

function fileBasename(filePath) {
  const parts = String(filePath || "").split(/[/\\]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : String(filePath || "");
}

function fileBadgeHtml(filePath) {
  const name = fileBasename(filePath).toLowerCase();
  if (/\.(m?js|cjs)$/.test(name)) return `<span class="ag-file-badge ft-js">JS</span>`;
  if (/\.(tsx?)$/.test(name)) return `<span class="ag-file-badge ft-ts">TS</span>`;
  if (/\.jsx$/.test(name)) return `<span class="ag-file-badge ft-js">JSX</span>`;
  if (/\.(html?|xml|svg)$/.test(name)) return `<span class="ag-file-badge ft-html">&lt;/&gt;</span>`;
  if (/\.(css|scss|less)$/.test(name)) return `<span class="ag-file-badge ft-css">{ }</span>`;
  if (/\.py$/.test(name)) {
    return `<span class="ag-file-badge ft-py" aria-hidden="true"><svg width="13" height="13" viewBox="0 0 24 24" fill="none"><path d="M11.9 2C7.8 2 8.1 3.8 8.1 3.8v1.9h4v.6H6.5S3 5.9 3 10.6c0 4.7 3 4.5 3 4.5h1.8v-2.2s-.1-3 3-3h5.1s2.8 0 2.8-2.7V4.7S19.1 2 11.9 2zm-2.1 1.6a.9.9 0 1 1 0 1.8.9.9 0 0 1 0-1.8z" fill="#3776ab"/><path d="M12.1 22c4.1 0 3.8-1.8 3.8-1.8v-1.9h-4v-.6h5.6s3.5.4 3.5-4.3c0-4.7-3-4.5-3-4.5h-1.8v2.2s.1 3-3 3H8.1s-2.8 0-2.8 2.7v2.5S4.9 22 12.1 22zm2.1-1.6a.9.9 0 1 1 0-1.8.9.9 0 0 1 0 1.8z" fill="#eab308"/></svg></span>`;
  }
  if (/\.json$/.test(name)) return `<span class="ag-file-badge ft-json">{}</span>`;
  if (/\.md$/.test(name)) return `<span class="ag-file-badge ft-md">MD</span>`;
  if (/\.(sh|bash|zsh)$/.test(name)) return `<span class="ag-file-badge ft-sh">$</span>`;
  return `<span class="ag-file-badge ft-generic"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg></span>`;
}

function countLinesStr(s) {
  if (s == null || s === "") return 0;
  return String(s).split(/\r?\n/).length;
}

function computeEditDiffStats(params) {
  if (!params || typeof params !== "object") return null;
  if (params.DiffAdd != null || params.DiffDel != null) {
    const add = Number(params.DiffAdd || 0);
    const del = Number(params.DiffDel || 0);
    if (Number.isFinite(add) && Number.isFinite(del)) {
      return { add: Math.max(0, add), del: Math.max(0, del) };
    }
  }
  if (Array.isArray(params.Edits) && params.Edits.length > 0) {
    let add = 0;
    let del = 0;
    for (const ed of params.Edits) {
      if (!ed || typeof ed !== "object") continue;
      add += countLinesStr(ed.Replacement);
      del += countLinesStr(ed.Target);
    }
    return { add, del };
  }
  if (typeof params.Target === "string" || typeof params.Replacement === "string") {
    return {
      add: countLinesStr(params.Replacement),
      del: countLinesStr(params.Target),
    };
  }
  if (typeof params.TargetContent === "string" || typeof params.ReplacementContent === "string") {
    return {
      add: countLinesStr(params.ReplacementContent),
      del: countLinesStr(params.TargetContent),
    };
  }
  if (typeof params.old_string === "string" || typeof params.new_string === "string") {
    return {
      add: countLinesStr(params.new_string),
      del: countLinesStr(params.old_string),
    };
  }
  if (typeof params.Content === "string" && !params.Target) {
    return { add: countLinesStr(params.Content), del: 0 };
  }
  if (typeof params.content === "string" && !params.old_string) {
    return { add: countLinesStr(params.content), del: 0 };
  }
  return null;
}

function parseStepMeta(tc) {
  let info = tc?.tool_info;
  if (!info && typeof tc?.detail === "string" && tc.detail.startsWith("{")) {
    try {
      info = JSON.parse(tc.detail);
    } catch {
      info = null;
    }
  }
  const params = (tc?.params && typeof tc.params === "object" && tc.params)
    || (info && typeof info.parameters === "object" && info.parameters)
    || (tc?.parameters && typeof tc.parameters === "object" && tc.parameters)
    || (tc?.args && typeof tc.args === "object" && tc.args)
    || {};
  const name = String(tc?.tool_name || tc?.name || info?.name || "tool");
  const norm = name.toLowerCase();
  const pathVal = params.Path
    || params.TargetFile
    || params.AbsolutePath
    || params.FilePath
    || params.file_path
    || params.SearchPath
    || params.DirectoryPath
    || params.path
    || "";
  return { name, norm, params, pathVal };
}

function formatToolStepHtml(tc, { isActive = false } = {}) {
  const { name, norm, params, pathVal } = parseStepMeta(tc);
  const chevSvg = `<svg class="ag-work-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>`;

  if (["read_file", "view_file", "view_file_outline", "view_code_item", "read"].includes(norm)) {
    const verb = isActive ? "Analyzing" : "Analyzed";
    const sLine = params.StartLine ?? params.offset;
    let eLine = params.EndLine;
    if (eLine == null && sLine != null && typeof params.limit === "number" && params.limit > 0) {
      eLine = Number(sLine) + Number(params.limit) - 1;
    }
    const range = sLine != null ? `#L${sLine}${eLine != null ? `-${eLine}` : ""}` : "";
    const target = pathVal ? fileBasename(pathVal) : (tc?.summary || name);
    return `<div class="ag-work-row" title="${esc(pathVal || target)}">
      <span class="ag-work-verb">${verb}</span>
      ${pathVal ? fileBadgeHtml(pathVal) : ""}
      <span class="ag-work-target">${esc(target)}</span>
      ${range ? `<span class="ag-work-range">${esc(range)}</span>` : ""}
    </div>`;
  }

  if (["edit_file", "write_file", "replace_file_content", "multi_replace_file_content", "write_to_file", "edit", "multiedit", "write"].includes(norm)) {
    const isCreate = norm === "write_file" || norm === "write_to_file" || norm === "write";
    const verb = isActive ? (isCreate ? "Creating" : "Editing") : (isCreate ? "Created" : "Edited");
    const target = pathVal ? fileBasename(pathVal) : (tc?.summary || name);
    const diff = computeEditDiffStats(params);
    const diffHtml = diff
      ? `<span class="ag-diff-add">+${diff.add}</span><span class="ag-diff-del">-${diff.del}</span>`
      : "";
    return `<div class="ag-work-row" title="${esc(pathVal || target)}">
      <span class="ag-work-verb">${verb}</span>
      ${pathVal ? fileBadgeHtml(pathVal) : ""}
      <span class="ag-work-target">${esc(target)}</span>
      ${diffHtml}
    </div>`;
  }

  if (["run_command", "command_execution", "send_command_input", "bash"].includes(norm)) {
    const verb = isActive ? "Running" : "Ran";
    const cmdLine = String(params.CommandLine || params.command || "").trim();
    const firstLine = cmdLine ? cmdLine.split(/\r?\n/)[0].trim() : "";
    const rawLabel = String(params.toolSummary || params.description || firstLine || tc?.summary || name).trim();
    const label = rawLabel.length > 76 ? `${rawLabel.slice(0, 73)}...` : rawLabel;
    if (cmdLine) {
      return `<div class="ag-work-row">
        <details class="ag-step-inline-detail">
          <summary>
            <span class="ag-work-verb">${verb}</span>
            <span class="ag-work-target">${esc(label)}</span>
            ${chevSvg}
          </summary>
          <div class="ag-step-inline-body md-copy-block">
            ${renderBlockCopyBtnHtml(cmdLine, { alwaysSubtle: true, title: "复制命令" })}
            <pre class="code-block"><code>${esc(cmdLine)}</code></pre>
          </div>
        </details>
      </div>`;
    }
    return `<div class="ag-work-row">
      <span class="ag-work-verb">${verb}</span>
      <span class="ag-work-target">${esc(label)}</span>
    </div>`;
  }

  if (["grep_search", "find_by_name", "search_web", "web_search", "list_dir", "grep", "glob", "webfetch"].includes(norm)) {
    const isList = norm === "list_dir" || norm === "glob";
    const verb = isActive ? (isList ? "Listing" : "Searching") : (isList ? "Listed" : "Searched");
    const query = params.Query || params.Pattern || params.pattern || params.query || (pathVal ? fileBasename(pathVal) : "") || tc?.summary || name;
    const shortQ = String(query).length > 72 ? `${String(query).slice(0, 69)}...` : String(query);
    return `<div class="ag-work-row">
      <span class="ag-work-verb">${verb}</span>
      <span class="ag-work-target">${esc(shortQ)}</span>
    </div>`;
  }

  const fallbackTarget = tc?.summary && tc.summary !== name ? tc.summary : name;
  return `<div class="ag-work-row">
    <span class="ag-work-verb">${isActive ? "Running" : "Ran"}</span>
    <span class="ag-work-target">${esc(fallbackTarget)}</span>
  </div>`;
}

function formatThoughtStepHtml(step) {
  const chevSvg = `<svg class="ag-work-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>`;
  const label = step?.duration_seconds != null
    ? `Thought for ${formatElapsedCompact(step.duration_seconds)}`
    : "Thought";
  const hasText = typeof step?.text === "string" && step.text.trim().length > 0;
  const hasTokens = typeof step?.thinking_tokens === "number" && step.thinking_tokens > 0;
  if (hasText || hasTokens) {
    const bodyHtml = hasText
      ? `<div class="ag-thought-body">${esc(step.text.trim())}</div>`
      : `<div class="ag-thought-meta">Thinking tokens: ${esc(step.thinking_tokens)}${step.duration_seconds != null ? ` · ${Number(step.duration_seconds).toFixed(1)}s` : ""}（该引擎流式协议未返回思考原文）</div>`;
    return `<div class="ag-work-row">
      <details class="ag-step-inline-detail ag-thought-detail">
        <summary>
          <span class="ag-work-verb">${esc(label)}</span>
          ${chevSvg}
        </summary>
        ${bodyHtml}
      </details>
    </div>`;
  }
  return `<div class="ag-work-row"><span class="ag-work-verb">${esc(label)}</span></div>`;
}

function formatCommentaryStepHtml(step) {
  const txt = String(step?.text || "").trim();
  if (!txt) return "";
  return `<div class="ag-work-commentary">${esc(txt)}</div>`;
}

function formatTraceStepHtml(step, { isActive = false } = {}) {
  if (step && step.kind === "thought") {
    return formatThoughtStepHtml(step);
  }
  if (step && step.kind === "commentary") {
    return formatCommentaryStepHtml(step);
  }
  return formatToolStepHtml(step, { isActive });
}

function normalizeClientChecklist(rawSteps) {
  if (!Array.isArray(rawSteps)) return [];
  const mapSt = {
    done: "done",
    completed: "done",
    in_progress: "in_progress",
    active: "in_progress",
    pending: "pending",
    failed: "failed",
    error: "failed",
    skipped: "skipped",
  };
  const out = [];
  for (const s of rawSteps) {
    if (!s || typeof s !== "object") continue;
    const title = String(s.title || s.content || s.step || s.text || s.activeForm || "").trim();
    if (!title) continue;
    const status = s.completed === true ? "done" : (mapSt[String(s.status || "pending").toLowerCase()] || "pending");
    out.push({ title, status });
  }
  return out;
}

function renderChecklistCardHtml(checklist) {
  if (!Array.isArray(checklist) || checklist.length === 0) return "";
  const iconFor = (st) => {
    if (st === "done") {
      return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="8.5 12.2 10.9 14.6 15.8 9.4"/></svg>`;
    }
    if (st === "in_progress") {
      return `<svg width="13" height="13" viewBox="0 0 16 16" fill="currentColor"><circle cx="5.2" cy="5.2" r="1.5"/><circle cx="10.8" cy="5.2" r="1.5"/><circle cx="5.2" cy="10.8" r="1.5"/><circle cx="10.8" cy="10.8" r="1.5"/></svg>`;
    }
    if (st === "failed") {
      return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><line x1="9" y1="9" x2="15" y2="15"/><line x1="15" y1="9" x2="9" y2="15"/></svg>`;
    }
    return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-dasharray="${st === "skipped" ? "3 3" : "none"}"><circle cx="12" cy="12" r="9"/></svg>`;
  };
  return `<div class="ag-checklist-card">
    ${checklist.map((item) => {
      const st = item.status || "pending";
      return `<div class="ag-checklist-item st-${esc(st)}">
        <span class="ag-checklist-icon" aria-hidden="true">${iconFor(st)}</span>
        <span class="ag-checklist-title">${esc(item.title || "")}</span>
      </div>`;
    }).join("")}
  </div>`;
}

function syncScrollFade(listEl) {
  if (!listEl) return;
  const hasTop = listEl.scrollTop > 4;
  const hasBottom = listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight > 6;
  listEl.classList.toggle("has-top-fade", hasTop);
  listEl.classList.toggle("has-bottom-fade", hasBottom);
}

function summarizeActiveHeadline(live) {
  const items = live?.traceItems || [];
  const tools = items.filter((it) => !it.kind || it.kind === "tool");
  const active = [...tools].reverse().find((t) => t.state !== "DONE" && t.state !== "ERROR");
  if (active) {
    const { name, norm, params, pathVal } = parseStepMeta(active);
    if (["run_command", "command_execution", "bash"].includes(norm)) {
      const cmdLine = String(params.CommandLine || params.command || "").trim();
      const firstLine = cmdLine ? cmdLine.split(/\r?\n/)[0].trim() : "";
      const desc = String(params.toolSummary || params.description || firstLine || name).trim();
      const shortDesc = desc.length > 64 ? `${desc.slice(0, 61)}...` : desc;
      return `Running ${shortDesc}`;
    }
    if (["read_file", "view_file", "read"].includes(norm)) {
      return `Analyzing ${pathVal ? fileBasename(pathVal) : name}`;
    }
    if (["edit_file", "write_file", "replace_file_content", "multi_replace_file_content", "edit", "multiedit", "write"].includes(norm)) {
      return `Editing ${pathVal ? fileBasename(pathVal) : name}`;
    }
    if (["grep_search", "find_by_name", "search_web", "web_search", "grep", "glob"].includes(norm)) {
      const q = String(params.Query || params.Pattern || params.pattern || name).trim();
      return `Searching ${q.length > 56 ? `${q.slice(0, 53)}...` : q}`;
    }
    return `Running ${name}`;
  }
  if (live?.focus) {
    return live.focus;
  }
  const activeStep = (live?.checklist || []).find((c) => c.status === "in_progress");
  if (activeStep?.title) {
    return activeStep.title;
  }
  const lastTool = tools[tools.length - 1];
  if (lastTool) {
    const { name, norm, params, pathVal } = parseStepMeta(lastTool);
    if (["run_command", "command_execution", "bash"].includes(norm)) {
      const cmdLine = String(params.CommandLine || params.command || "").trim();
      const firstLine = cmdLine ? cmdLine.split(/\r?\n/)[0].trim() : "";
      const desc = String(params.toolSummary || params.description || firstLine || name).trim();
      return `Ran ${desc.length > 64 ? `${desc.slice(0, 61)}...` : desc}`;
    }
    if (["read_file", "view_file", "read"].includes(norm)) {
      return `Analyzed ${pathVal ? fileBasename(pathVal) : name}`;
    }
    if (["edit_file", "write_file", "replace_file_content", "multi_replace_file_content", "edit", "multiedit", "write"].includes(norm)) {
      return `Edited ${pathVal ? fileBasename(pathVal) : name}`;
    }
  }
  return live?.caption || "Working";
}

function sourceBadgeHtml(source) {
  if (source === "tui") return '<span class="badge badge-tui">原生 TUI</span>';
  if (source === "flowforge") return '<span class="badge badge-flowforge">FFa</span>';
  if (source === "workbench") return '<span class="badge badge-flowforge">工作台</span>';
  if (getHarnessMeta(source)) {
    return harnessBadgeHtml(source);
  }
  return `<span class="badge badge-unknown">${esc(source || "未知")}</span>`;
}

function categoryLabel(itemOrCategory) {
  const category = typeof itemOrCategory === "string" ? itemOrCategory : itemOrCategory?.category;
  const scope = typeof itemOrCategory === "object" && itemOrCategory ? itemOrCategory.scope : "";
  if (category === "mention") return '<span class="badge badge-lead-role">@点名</span>';
  if (category === "workbench") return '<span class="badge badge-script">工作台</span>';
  if (category === "skill") {
    return scope === "workspace"
      ? '<span class="badge badge-tui">工作区技能</span>'
      : '<span class="badge badge-flowforge">全局技能</span>';
  }
  return '<span class="badge badge-prompt">AGY</span>';
}

function noArgWorkbenchCmd(cmd) {
  return cmd === "/help" || cmd === "/reload" || cmd === "/compact" || cmd === "/plan-import" || cmd === "/tui";
}

function emitDesktopNotify(payload) {
  if (typeof window !== "undefined" && window.ffaDesktop?.notify) {
    window.ffaDesktop.notify(payload).catch(() => {});
  }
}

export function createChatWorkbench(container, ctx) {
  const MODEL_PREF_KEY = "ffa_model_by_harness_v1";
  const EFFORT_PREF_KEY = "ffa_effort_by_harness_v1";
  const SELECTED_THREAD_KEY = "ffa.chat.selected_thread_v1";
  const DRAFTS_KEY = "ffa.chat.drafts_v1";
  const ATTACHMENTS_KEY = "ffa.chat.attachments_v1";
  const UI_PREFS_KEY = "ffa.chat.ui_prefs_v1";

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

  function currentHarnessPrefs() {
    return {
      model_by_harness: readPrefMap(MODEL_PREF_KEY),
      effort_by_harness: readPrefMap(EFFORT_PREF_KEY),
    };
  }

  function stableThreadKey(thread, convId) {
    if (state.draftChatMode) return "__new_chat_draft__";
    if (state.selectedRoomId) return `room:${state.selectedRoomId}`;
    if (thread && thread.registered && thread.name) return `name:${thread.name}`;
    if (convId) return `id:${convId}`;
    return "";
  }

  function saveSelectedDraftState() {
    try {
      localStorage.setItem(
        SELECTED_THREAD_KEY,
        JSON.stringify({
          mode: "new_chat_draft",
          harness: state.draftChatHarness || "agy",
          cwd: state.draftChatCwd || "",
        })
      );
    } catch {
      // ignore storage errors
    }
  }

  function saveSelectedRoom(roomId) {
    if (!roomId) return;
    try {
      localStorage.setItem(
        SELECTED_THREAD_KEY,
        JSON.stringify({
          mode: "room",
          roomId,
        })
      );
    } catch {
      // ignore storage errors
    }
  }

  function saveSelectedThread(thread) {
    if (!thread) return;
    try {
      localStorage.setItem(
        SELECTED_THREAD_KEY,
        JSON.stringify({
          threadName: thread.registered ? thread.name : null,
          conversationId: thread.conversation_id || null,
        })
      );
    } catch {
      // ignore storage errors
    }
  }

  function readSelectedThread() {
    try {
      const raw = localStorage.getItem(SELECTED_THREAD_KEY);
      const obj = raw ? JSON.parse(raw) : null;
      return obj && typeof obj === "object" ? obj : null;
    } catch {
      return null;
    }
  }

  function saveDraftForCurrent() {
    const key = stableThreadKey(currentThread(), state.selectedConvId);
    if (!key) return;
    try {
      const map = readPrefMap(DRAFTS_KEY);
      if (state.draft) {
        map[key] = state.draft;
      } else {
        delete map[key];
      }
      localStorage.setItem(DRAFTS_KEY, JSON.stringify(map));
    } catch {
      // ignore storage errors
    }
  }

  function restoreDraftForThread(thread, convId) {
    const key = stableThreadKey(thread, convId);
    const map = readPrefMap(DRAFTS_KEY);
    const saved = (key && typeof map[key] === "string") ? map[key] : "";
    state.draft = saved;
    const ta = container.querySelector("#chat-input");
    if (ta) {
      ta.value = saved;
      autoResizeComposer();
    }
    updatePaletteFromDraft();
  }

  function saveAttachmentsForCurrent() {
    const key = stableThreadKey(currentThread(), state.selectedConvId);
    if (!key) return;
    try {
      const map = readPrefMap(ATTACHMENTS_KEY);
      if (state.pendingAttachments.length > 0) {
        map[key] = state.pendingAttachments;
      } else {
        delete map[key];
      }
      localStorage.setItem(ATTACHMENTS_KEY, JSON.stringify(map));
    } catch {
      // ignore storage errors
    }
  }

  function restoreAttachmentsForThread(thread, convId) {
    const key = stableThreadKey(thread, convId);
    const map = readPrefMap(ATTACHMENTS_KEY);
    const saved = key && Array.isArray(map[key]) ? map[key] : [];
    state.pendingAttachments = saved.filter((a) => a && typeof a === "object" && a.path && a.url);
    renderAttachmentsBar();
  }

  const DEFAULT_SIDEBAR_WIDTH = 268;
  const MIN_SIDEBAR_WIDTH = 180;
  const MAX_SIDEBAR_WIDTH = 520;

  function clampSidebarWidth(raw) {
    const num = Number(raw);
    const base = Number.isFinite(num) && num > 0 ? Math.round(num) : DEFAULT_SIDEBAR_WIDTH;
    const vwMax = Math.max(MIN_SIDEBAR_WIDTH, Math.floor((window.innerWidth || 1280) * 0.5));
    return Math.max(MIN_SIDEBAR_WIDTH, Math.min(MAX_SIDEBAR_WIDTH, vwMax, base));
  }

  function applySidebarWidth(width) {
    const layout = container.querySelector("#workbench-layout");
    if (!layout) return;
    const clamped = clampSidebarWidth(width);
    layout.style.setProperty("--sidebar-width", `${clamped}px`);
  }

  function saveUiPrefs() {
    try {
      localStorage.setItem(
        UI_PREFS_KEY,
        JSON.stringify({
          sidebarCollapsed: Boolean(state.sidebarCollapsed),
          sidebarWidth: clampSidebarWidth(state.sidebarWidth),
          agentPanelOpen: Boolean(state.agentPanelOpen),
          mode: state.mode,
          dangerouslySkipPermissions: Boolean(state.dangerouslySkipPermissions),
          filterText: state.filterText,
        })
      );
    } catch {
      // ignore storage errors
    }
  }

  const savedUiPrefs = readPrefMap(UI_PREFS_KEY);

  const state = {
    isVisible: true,
    sidebarCollapsed: Boolean(savedUiPrefs.sidebarCollapsed),
    sidebarWidth: Number.isFinite(Number(savedUiPrefs.sidebarWidth)) && Number(savedUiPrefs.sidebarWidth) >= MIN_SIDEBAR_WIDTH
      ? Math.round(Number(savedUiPrefs.sidebarWidth))
      : DEFAULT_SIDEBAR_WIDTH,
    agentPanelOpen: Boolean(savedUiPrefs.agentPanelOpen),
    registry: { path: null, exists: false, updated_at: null, threads: [], available_harnesses: ["agy"], ra_enabled: false, error: null },
    adhocThreads: [],
    filterText: typeof savedUiPrefs.filterText === "string" ? savedUiPrefs.filterText : "",
    selectedThreadName: null,
    selectedConvId: null,
    turns: [],
    contextMinimap: null,
    localNotices: [],
    lastEventSeq: 0,
    messageQueue: [],
    slashCommands: [],
    skills: [],
    skillsGlobalDir: "",
    rules: [],
    rulesGlobalDir: "",
    skillsTab: "skills",
    skillsOpen: false,
    skillsBusy: false,
    models: [],
    modelsByHarness: {},
    supportedEfforts: [],
    runtime: { active: false },
    liveTurn: null, // { id, kind, source, prompt, text, focus, checklist: [], traceItems: [], statusText, startedAtMs, stepsOpen, userScrolledSteps }
    elapsedTimer: null,
    streamClose: null,
    replayDone: false,
    activeSnapshotId: null,
    pollTimer: null,
    chatVisibleLimit: 40,
    roomVisibleLimit: 40,
    roomLiveRenderTimer: null,
    roomLivePendingScroll: false,
    liveTurnRenderTimer: null,
    mode: typeof savedUiPrefs.mode === "string" ? savedUiPrefs.mode : (ctx.meta?.agy?.mode || ""),
    model: ctx.meta?.agy?.model || "",
    effort: "",
    dangerouslySkipPermissions: typeof savedUiPrefs.dangerouslySkipPermissions === "boolean"
      ? savedUiPrefs.dangerouslySkipPermissions
      : Boolean(ctx.meta?.agy?.dangerously_skip_permissions),
    switching: false,
    openPicker: null, // "harness" | "model" | "mode" | null
    modelSearch: "",
    draft: "",
    historyIndex: -1,
    historyDraftBackup: "",
    historyCursorUntouched: false,
    sessionSentByConv: new Map(),
    pendingAttachments: [],
    uploadingImages: false,
    paletteOpen: false,
    paletteIndex: 0,
    paletteItems: [],
    palettePrefix: "",
    draftChatMode: false,
    draftChatHarness: "agy",
    draftChatCwd: "",
    archivedExpanded: false,
    archivedRoomsExpanded: false,
    preRewindAvailable: false,
    pendingQuestionCollapsed: false,
    dismissedChatQuestionKeys: new Set(),
    lastPendingDock: null,
    rooms: [],
    selectedRoomId: null,
    roomBundle: null,
    roomStreamClose: null,
    roomLiveMembers: new Map(),
    roomSpecCollapsed: false,
    sectionsCollapsed: {
      chats: Boolean(savedUiPrefs.chatsCollapsed),
      ra: Boolean(savedUiPrefs.raCollapsed),
      rooms: Boolean(savedUiPrefs.roomsCollapsed),
    },
  };

  function closeRoomStream() {
    if (state.roomLiveRenderTimer) {
      clearTimeout(state.roomLiveRenderTimer);
      state.roomLiveRenderTimer = null;
      state.roomLivePendingScroll = false;
    }
    if (state.roomStreamClose) {
      state.roomStreamClose();
      state.roomStreamClose = null;
    }
  }

  function leaveRoomMode() {
    closeRoomStream();
    state.selectedRoomId = null;
    state.roomBundle = null;
    state.roomLiveMembers.clear();
  }

  let roomErrorRefreshTimer = null;

  function syncRoomLiveMembersFromRoom(roomObj) {
    const activeList = Array.isArray(roomObj?.active_members) ? roomObj.active_members : [];
    const activeSet = new Set(activeList);
    const activeMeta = roomObj?.active_member_meta || {};
    for (const key of Array.from(state.roomLiveMembers.keys())) {
      if (!activeSet.has(key)) state.roomLiveMembers.delete(key);
    }
    for (const m of activeList) {
      const meta = activeMeta[m] || {};
      const parsedStart = meta.started_at ? Date.parse(meta.started_at) : NaN;
      const prev = state.roomLiveMembers.get(m);
      const metaSteps = Array.isArray(meta.steps) ? meta.steps.map((s) => ({ ...s })) : [];
      const hasActivity = Boolean(
        metaSteps.length
        || meta.focus
        || meta.text
        || (meta.status_text && !String(meta.status_text).startsWith("正在唤醒") && !String(meta.status_text).startsWith("分支已就绪"))
      );
      if (prev) {
        prev.role = meta.role || prev.role || (m === roomObj?.lead ? "lead" : "owner");
        prev.harness = meta.harness || prev.harness || "agy";
        prev.model = meta.model || prev.model || "";
        prev.effort = meta.effort || prev.effort || "";
        prev.sender = meta.sender || prev.sender || "";
        prev.task_id = meta.task_id || prev.task_id || "";
        const prevHasAct = hasActivity || Boolean((Array.isArray(prev.steps) && prev.steps.length) || prev.focus || prev.text);
        if (meta.phase === "finalizing" || meta.phase === "running") {
          prev.phase = meta.phase;
        } else if (prevHasAct || meta.pid != null || prev.pid != null) {
          prev.phase = prev.phase === "finalizing" ? "finalizing" : "running";
        } else {
          prev.phase = meta.phase || prev.phase || "waking";
        }
        if (meta.pid != null) prev.pid = meta.pid;
        if (meta.session_id) prev.session_id = meta.session_id;
        prev.intent = meta.intent || prev.intent || "";
        prev.read_only = meta.read_only != null ? Boolean(meta.read_only) : prev.read_only;
        prev.read_only_clarify = meta.read_only_clarify != null ? Boolean(meta.read_only_clarify) : prev.read_only_clarify;
        if (meta.focus && !prev.focus) prev.focus = String(meta.focus);
        if (
          meta.status_text &&
          (
            !prev.statusText
            || prev.statusText.startsWith("正在唤醒")
            || prev.statusText.startsWith("分支已就绪")
            || prev.statusText === "正在思考与读取上下文..."
          )
        ) {
          prev.statusText = String(meta.status_text);
        }
        if (metaSteps.length && (!Array.isArray(prev.steps) || prev.steps.length === 0)) {
          prev.steps = metaSteps;
        }
        if (meta.text && !prev.text) prev.text = String(meta.text);
        if (Number.isFinite(parsedStart)) prev.startedAtMs = parsedStart;
      } else {
        state.roomLiveMembers.set(m, {
          role: meta.role || (m === roomObj?.lead ? "lead" : "owner"),
          harness: meta.harness || "agy",
          model: meta.model || "",
          effort: meta.effort || "",
          sender: meta.sender || "",
          task_id: meta.task_id || "",
          phase: meta.phase || (hasActivity || meta.pid != null ? "running" : "waking"),
          pid: meta.pid != null ? meta.pid : null,
          session_id: meta.session_id || "",
          intent: meta.intent || "",
          read_only: Boolean(meta.read_only),
          read_only_clarify: Boolean(meta.read_only_clarify),
          startedAtMs: Number.isFinite(parsedStart) ? parsedStart : Date.now(),
          focus: meta.focus ? String(meta.focus) : "",
          statusText: meta.status_text ? String(meta.status_text) : "正在唤醒独立分支会话...",
          steps: metaSteps,
          text: meta.text ? String(meta.text) : "",
        });
      }
    }
    syncElapsedTimer();
  }

  async function refreshSelectedRoom({ rebindStream = false } = {}) {
    const roomId = state.selectedRoomId;
    if (!roomId) return;
    const bundle = await apiFetch(`/api/rooms/${encodeURIComponent(roomId)}`);
    if (state.selectedRoomId !== roomId) return;
    state.roomBundle = bundle;
    if (bundle?.room) {
      const idx = state.rooms.findIndex((r) => r.room_id === roomId);
      if (idx >= 0) {
        state.rooms[idx] = { ...state.rooms[idx], ...bundle.room };
      }
    }
    syncRoomLiveMembersFromRoom(bundle?.room);
    renderSidebar();
    renderHeader();
    renderTimeline(true);
    renderComposerControls();
    if (rebindStream) {
      bindRoomStream(roomId);
    }
  }

  async function loadRooms() {
    try {
      const data = await apiFetch("/api/rooms?include_archived=true");
      state.rooms = Array.isArray(data?.rooms) ? data.rooms : [];
      renderSidebar();
      if (state.selectedRoomId) {
        const cur = state.roomBundle?.room;
        if (!cur || !state.roomStreamClose) {
          refreshSelectedRoom({ rebindStream: !state.roomStreamClose }).catch(() => {});
        }
      }
    } catch {
      // ignore transient room list errors
    }
  }

  async function deleteRoomWithConfirm(room) {
    if (!room || !room.room_id) return;
    const label = room.title || room.room_id;
    const ok = window.confirm(`确认删除作战群「${label}」？\n仅清理该群的隔离分支、Spec 与群聊时间线，不会影响各成员的主线台账。`);
    if (!ok) return;
    try {
      await apiFetch(`/api/rooms/${encodeURIComponent(room.room_id)}`, { method: "DELETE" });
      try {
        const draftMap = readPrefMap(DRAFTS_KEY);
        if (Object.prototype.hasOwnProperty.call(draftMap, `room:${room.room_id}`)) {
          delete draftMap[`room:${room.room_id}`];
          localStorage.setItem(DRAFTS_KEY, JSON.stringify(draftMap));
        }
      } catch {
        // ignore storage errors
      }
      if (state.selectedRoomId === room.room_id) {
        leaveRoomMode();
        try {
          localStorage.removeItem(SELECTED_THREAD_KEY);
        } catch {
          // ignore storage errors
        }
        renderHeader();
        renderTimeline(false);
        renderComposerControls();
      }
      await loadRooms();
      ctx.toast(`已删除作战群「${label}」`, "ok");
    } catch (err) {
      ctx.toast(err.message, "err");
    }
  }

  function bindRoomStream(roomId) {
    closeRoomStream();
    if (roomErrorRefreshTimer) {
      clearTimeout(roomErrorRefreshTimer);
      roomErrorRefreshTimer = null;
    }
    state.roomStreamClose = connectRoomStream(roomId, {
      onEvent: (ev) => {
        if (state.selectedRoomId !== roomId) return;
        if (!state.roomBundle) state.roomBundle = { room: null, spec: null, timeline: [] };
        if (ev.type === "snapshot") {
          state.roomBundle = {
            room: ev.room || null,
            spec: ev.spec || null,
            timeline: Array.isArray(ev.timeline) ? ev.timeline : [],
          };
          state.roomLiveMembers.clear();
          syncRoomLiveMembersFromRoom(ev.room);
          renderHeader();
          renderTimeline(true);
          renderComposerControls();
          return;
        }
        if (ev.type === "room_state") {
          const prevRoom = state.roomBundle.room;
          const prevSpec = state.roomBundle.spec;
          state.roomBundle.room = ev.room || state.roomBundle.room;
          state.roomBundle.spec = ev.spec || state.roomBundle.spec;
          renderAgentPanel();
          syncRoomLiveMembersFromRoom(ev.room);
          const idx = state.rooms.findIndex((r) => r.room_id === roomId);
          if (idx >= 0 && ev.room) {
            state.rooms[idx] = { ...state.rooms[idx], ...ev.room };
          }
          const structuralChanged = Boolean(
            !prevRoom
            || (ev.room && ev.room.status !== prevRoom.status)
            || (ev.spec && JSON.stringify(ev.spec) !== JSON.stringify(prevSpec))
            || (ev.room && JSON.stringify(ev.room.pending_question || null) !== JSON.stringify(prevRoom.pending_question || null))
          );
          const enteredWaitingUser = Boolean(
            ev.room
            && prevRoom
            && prevRoom.status !== "waiting_user"
            && ev.room.status === "waiting_user"
            && ev.room.pending_question
          );
          renderSidebar();
          renderHeader();
          if (structuralChanged) {
            renderTimeline(false);
          } else {
            scheduleRoomLiveRender(false);
          }
          renderComposerControls();
          if (enteredWaitingUser) {
            const rTitle = ev.room.title || ev.room.room_id || roomId;
            emitDesktopNotify({
              kind: "question",
              title: `作战群需要确认：${rTitle}`,
              body: "有新的决策选项等待你作答。",
              route: { view: "chat", roomId },
            });
          }
          return;
        }
        if (ev.type === "timeline_event" && ev.event) {
          const tl = state.roomBundle.timeline || [];
          const eid = ev.event.event_id;
          if (!eid || !tl.some((x) => x.event_id === eid)) {
            tl.push(ev.event);
            state.roomBundle.timeline = tl;
            renderTimeline(true);
          }
          return;
        }
        if (ev.type === "member_start" && ev.member) {
          const parsedStart = ev.started_at ? Date.parse(ev.started_at) : NaN;
          const prev = state.roomLiveMembers.get(ev.member);
          state.roomLiveMembers.set(ev.member, {
            role: ev.role || prev?.role || "owner",
            harness: ev.harness || prev?.harness || "agy",
            model: ev.model || prev?.model || "",
            effort: ev.effort || prev?.effort || "",
            sender: ev.sender || prev?.sender || "",
            task_id: ev.task_id || prev?.task_id || "",
            phase: ev.phase || prev?.phase || "waking",
            pid: ev.pid != null ? ev.pid : (prev?.pid ?? null),
            session_id: ev.session_id || prev?.session_id || "",
            intent: ev.intent || prev?.intent || "",
            read_only: Boolean(ev.read_only),
            read_only_clarify: Boolean(ev.read_only_clarify),
            startedAtMs: Number.isFinite(parsedStart) ? parsedStart : (prev?.startedAtMs || Date.now()),
            focus: prev?.focus || "",
            statusText: ev.status_text || prev?.statusText || "正在唤醒独立分支会话...",
            steps: Array.isArray(prev?.steps) ? prev.steps : [],
            text: prev?.text || "",
          });
          syncElapsedTimer();
          renderRoomLiveMembers(true);
          return;
        }
        if (ev.type === "member_process" && ev.member) {
          const cur = state.roomLiveMembers.get(ev.member);
          if (cur) {
            if (ev.phase) cur.phase = ev.phase;
            if (ev.pid != null) cur.pid = ev.pid;
            if (ev.harness) cur.harness = ev.harness;
            if (ev.session_id) cur.session_id = ev.session_id;
            if (
              ev.status_text &&
              (
                ev.phase === "finalizing"
                || !cur.statusText
                || cur.statusText.startsWith("正在唤醒")
                || cur.statusText.startsWith("分支已就绪")
                || cur.statusText.startsWith("正在与")
              )
            ) {
              cur.statusText = String(ev.status_text);
            }
            scheduleRoomLiveRender(false);
          }
          return;
        }
        if (ev.type === "member_stream" && ev.member) {
          const cur = state.roomLiveMembers.get(ev.member);
          if (cur) {
            const p = ev.payload || {};
            if (p.event === "step_update" && p.step_update) {
              if (!cur.phase || cur.phase === "waking" || cur.phase === "starting") {
                cur.phase = "running";
              }
              const su = p.step_update;
              if (su.step_type === "focus" && su.focus) {
                cur.focus = String(su.focus).trim();
              } else if (su.step_type === "thought") {
                const sn = String(su.text || "").trim();
                cur.statusText = sn ? sn.slice(-140) : "正在深度思考...";
              } else if (su.step_type === "commentary" && su.text) {
                cur.statusText = String(su.text).trim().slice(-160);
              } else if (su.step_type === "agent_response") {
                if (typeof su.text_delta === "string" && su.text_delta) {
                  cur.text = `${cur.text || ""}${su.text_delta}`;
                }
                if (su.duration_seconds != null) {
                  cur.statusText = `响应生成中 (${Number(su.duration_seconds).toFixed(1)}s)`;
                }
              } else if (su.step_type === "tool") {
                const tname = String(su.tool_name || (su.tool_info && su.tool_info.name) || "tool");
                const norm = tname.toLowerCase();
                if (norm === "update_focus") {
                  const foc = String(su.tool_info?.parameters?.focus || "").trim();
                  if (foc) cur.focus = foc;
                } else if (norm !== "update_steps") {
                  const params = su.tool_info?.parameters || {};
                  const rawPrev = params.CommandLine || params.cmd || params.Query || params.Path || "";
                  const preview = String(rawPrev).replace(/\s+/g, " ").trim().slice(0, 90);
                  const key = `tool:${su.step_index ?? cur.steps.length}`;
                  const idx = cur.steps.findIndex((x) => x.key === key);
                  const rec = { key, label: tname, preview, state: su.state || "ACTIVE" };
                  if (idx >= 0) cur.steps[idx] = rec;
                  else {
                    cur.steps.push(rec);
                    if (cur.steps.length > 12) cur.steps.splice(0, cur.steps.length - 12);
                  }
                  cur.statusText = preview ? `正在调用工具：${tname} · ${preview}` : `正在调用工具：${tname}`;
                }
              }
              scheduleRoomLiveRender(false);
            } else if (p.event === "timeout_warning") {
              cur.statusText = String(p.message || "本轮耗时较长，进程仍在运行...");
              scheduleRoomLiveRender(false);
            } else if (p.type === "text_delta" && typeof p.delta === "string") {
              if (!cur.phase || cur.phase === "waking" || cur.phase === "starting") {
                cur.phase = "running";
              }
              cur.text = `${cur.text || ""}${p.delta}`;
              scheduleRoomLiveRender(false);
            }
          }
          return;
        }
        if (ev.type === "member_end" && ev.member) {
          state.roomLiveMembers.delete(ev.member);
          syncElapsedTimer();
          renderRoomLiveMembers(false);
          renderRoomPendingDock();
          return;
        }
        if (ev.type === "worker_done") {
          const hadLive = state.roomLiveMembers.size > 0;
          const rTitle = state.roomBundle?.room?.title || state.roomBundle?.room?.room_id || roomId;
          state.roomLiveMembers.clear();
          syncElapsedTimer();
          loadRooms().catch(() => {});
          renderHeader();
          renderRoomLiveMembers(false);
          renderRoomPendingDock();
          renderComposerControls();
          if (hadLive) {
            emitDesktopNotify({
              kind: "complete",
              title: `作战群阶段完成：${rTitle}`,
              body: "成员本轮响应已完成。",
              route: { view: "chat", roomId },
            });
          }
        }
      },
      onError: () => {
        if (state.selectedRoomId === roomId && !roomErrorRefreshTimer) {
          roomErrorRefreshTimer = setTimeout(() => {
            roomErrorRefreshTimer = null;
            if (state.selectedRoomId === roomId) {
              refreshSelectedRoom({ rebindStream: false }).catch(() => {});
            }
          }, 2000);
        }
      },
    });
  }

  async function selectRoom(roomId) {
    if (!roomId) return;
    if (
      (state.selectedConvId && !state.selectedRoomId) ||
      state.draftChatMode ||
      (state.selectedRoomId && state.selectedRoomId !== roomId)
    ) {
      saveDraftForCurrent();
      if (!state.selectedRoomId) saveAttachmentsForCurrent();
    }
    closeStream();
    closeRoomStream();
    state.draftChatMode = false;
    state.selectedThreadName = null;
    state.selectedConvId = null;
    state.selectedRoomId = roomId;
    state.roomVisibleLimit = 40;
    resetInputHistory();
    state.skillsOpen = false;
    state.preRewindAvailable = false;
    state.pendingQuestionCollapsed = false;
    state.lastPendingDock = null;
    state.liveTurn = null;
    state.localNotices = [];
    state.runtime = { active: false };
    state.roomLiveMembers.clear();
    restoreDraftForThread(null, null);
    restoreAttachmentsForThread(null, null);
    renderSidebar();
    renderPreRewindBar();
    const bundle = await apiFetch(`/api/rooms/${encodeURIComponent(roomId)}`);
    if (state.selectedRoomId !== roomId) return;
    state.roomBundle = bundle;
    saveSelectedRoom(roomId);
    renderHeader();
    renderTimeline(true);
    renderComposerControls();
    bindRoomStream(roomId);
  }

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
    if (state.draftChatMode) return state.draftChatHarness || "agy";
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

  let pendingScrollRaf = 0;

  function cancelPendingScroll() {
    if (pendingScrollRaf) {
      cancelAnimationFrame(pendingScrollRaf);
      pendingScrollRaf = 0;
    }
  }

  function isNearBottom(el) {
    if (!el) return true;
    return el.scrollHeight - el.scrollTop - el.clientHeight < 120;
  }

  function scrollToBottom(force = false) {
    const tl = container.querySelector("#chat-timeline");
    if (!tl) return;
    const shouldScroll = force || isNearBottom(tl);
    if (!shouldScroll) return;
    tl.scrollTop = tl.scrollHeight;
    cancelPendingScroll();
    pendingScrollRaf = requestAnimationFrame(() => {
      pendingScrollRaf = 0;
      const curTl = container.querySelector("#chat-timeline");
      if (!curTl) return;
      if (force || isNearBottom(curTl)) {
        curTl.scrollTop = curTl.scrollHeight;
      }
    });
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
    if (h === activeHarness() || (!currentThread() && !state.draftChatMode)) {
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
    if (autoSelect && !state.selectedConvId && !state.draftChatMode && !state.selectedRoomId) {
      const saved = readSelectedThread();
      if (saved && saved.mode === "room" && saved.roomId) {
        try {
          await selectRoom(saved.roomId);
          return;
        } catch {
          try {
            localStorage.removeItem(SELECTED_THREAD_KEY);
          } catch {
            // ignore storage errors
          }
        }
      }
      if (saved && saved.mode === "new_chat_draft") {
        state.draftChatHarness = saved.harness || "agy";
        state.draftChatCwd = saved.cwd || "";
        await enterNewChatDraft();
        return;
      }
      if (list.length > 0) {
        let initial = null;
        if (saved) {
          if (saved.threadName) {
            initial = list.find((t) => t.name === saved.threadName) || null;
          }
          if (!initial && saved.conversationId) {
            initial = list.find((t) => t.conversation_id === saved.conversationId) || null;
          }
        }
        const fallback = list.find((t) => !t.archived) || list[0];
        await selectConversation((initial || fallback).conversation_id);
        return;
      }
      await enterNewChatDraft();
      return;
    }
    if (state.draftChatMode || state.selectedRoomId) {
      renderSidebar();
      renderHeader();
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
    if (!state.openPicker) {
      renderComposerControls();
    }
  }

  async function enterNewChatDraft({ preserveText = false } = {}) {
    if (!state.draftChatMode && (state.selectedConvId || state.selectedRoomId)) {
      saveDraftForCurrent();
      if (state.selectedConvId) saveAttachmentsForCurrent();
    }
    leaveRoomMode();
    closeStream();
    state.draftChatMode = true;
    state.selectedThreadName = null;
    state.selectedConvId = null;
    state.skillsOpen = false;
    state.turns = [];
    state.liveTurn = null;
    state.localNotices = [];
    state.preRewindAvailable = false;
    state.runtime = { active: false };
    state.openPicker = null;
    resetInputHistory();
    saveSelectedDraftState();
    if (!preserveText) {
      restoreDraftForThread(null, null);
      restoreAttachmentsForThread(null, null);
    }
    renderSidebar();
    renderHeader();
    renderPreRewindBar();
    renderTimeline(true);
    await Promise.all([loadModels(state.draftChatHarness || "agy"), loadDraftSkills()]);
    renderComposerControls();
    container.querySelector("#chat-input")?.focus();
  }

  async function materializeDraftChat(firstPrompt = "") {
    const res = await apiFetch("/api/chats", {
      method: "POST",
      body: {
        first_prompt: firstPrompt,
        harness: state.draftChatHarness || "agy",
        cwd: state.draftChatCwd.trim() || null,
      },
    });
    const chat = res.chat;
    const prevDraft = state.draft;
    const prevAtts = [...state.pendingAttachments];

    // Clear __new_chat_draft__ storage entries
    state.draftChatMode = false;
    try {
      const dm = readPrefMap(DRAFTS_KEY);
      delete dm.__new_chat_draft__;
      localStorage.setItem(DRAFTS_KEY, JSON.stringify(dm));
      const am = readPrefMap(ATTACHMENTS_KEY);
      delete am.__new_chat_draft__;
      localStorage.setItem(ATTACHMENTS_KEY, JSON.stringify(am));
    } catch {
      // ignore storage errors
    }

    state.draftChatCwd = "";
    const existingThreads = Array.isArray(state.registry.threads) ? state.registry.threads : [];
    state.registry.threads = [chat, ...existingThreads.filter((x) => x.name !== chat.name)];
    state.selectedThreadName = chat.name;
    state.selectedConvId = chat.conversation_id;
    saveSelectedThread(chat);
    state.draft = prevDraft;
    state.pendingAttachments = prevAtts;
    saveDraftForCurrent();
    saveAttachmentsForCurrent();
    bindStream(chat.conversation_id);
    renderSidebar();
    renderHeader();
    renderComposerControls();
    return chat;
  }

  async function renameChat(chat) {
    if (!chat || chat.registry !== "chat") return;
    const next = window.prompt("重命名对话", chat.title || chat.name);
    if (next == null) return;
    const cleaned = next.trim();
    if (!cleaned) {
      ctx.toast("对话标题不能为空", "err");
      return;
    }
    const res = await apiFetch(`/api/chats/${encodeURIComponent(chat.name)}`, {
      method: "PATCH",
      body: { title: cleaned },
    });
    const updated = res.chat;
    const threads = state.registry.threads || [];
    const idx = threads.findIndex((x) => x.name === updated.name);
    if (idx >= 0) threads[idx] = updated;
    renderSidebar();
    renderHeader();
    ctx.toast("已重命名对话", "ok");
  }

  async function togglePinChat(chat) {
    if (!chat || chat.registry !== "chat") return;
    const res = await apiFetch(`/api/chats/${encodeURIComponent(chat.name)}`, {
      method: "PATCH",
      body: { pinned: !chat.pinned },
    });
    await loadThreads();
    ctx.toast(res.chat.pinned ? "已置顶对话" : "已取消置顶", "ok");
  }

  async function toggleArchiveChat(chat) {
    if (!chat || chat.registry !== "chat") return;
    const nextArch = !chat.archived;
    await apiFetch(`/api/chats/${encodeURIComponent(chat.name)}`, {
      method: "PATCH",
      body: { archived: nextArch },
    });
    const wasSelected = state.selectedThreadName === chat.name || state.selectedConvId === chat.conversation_id;
    await loadThreads();
    if (nextArch && wasSelected) {
      const nextThread = allThreads().find((x) => !x.archived && x.name !== chat.name);
      if (nextThread) {
        await selectConversation(nextThread.conversation_id);
      } else {
        await enterNewChatDraft();
      }
    }
    ctx.toast(nextArch ? "已归档对话（不删除原生会话）" : "已恢复对话", "ok");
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
      saveSelectedThread(updated);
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
      ctx.toast(`${updated.title || updated.name} 已热切换至 ${updated.active_harness}`, "ok");
    } finally {
      state.switching = false;
      renderHeader();
      renderComposerControls();
    }
  }

  async function loadContextMinimap(convId) {
    const rail = container.querySelector("#wb-context-minimap");
    if (!convId || state.draftChatMode || state.selectedRoomId) {
      state.contextMinimap = null;
      renderContextMinimap(rail, null);
      return;
    }
    try {
      const h = encodeURIComponent(activeHarness());
      const m = encodeURIComponent(state.model || "");
      const data = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/context-minimap?harness=${h}&model=${m}`);
      if (state.selectedConvId !== convId) return;
      state.contextMinimap = data;
      renderContextMinimap(rail, data, {
        onJumpTurn: (turnIdx) => {
          const target = container.querySelector(`#chat-turns-container [data-turn-anchor="${turnIdx}"]`);
          if (target) {
            target.scrollIntoView({ behavior: "smooth", block: "start" });
          } else if (state.chatVisibleLimit > 0 && state.turns.length > state.chatVisibleLimit) {
            state.chatVisibleLimit = 0;
            renderTimeline(false);
            const t2 = container.querySelector(`#chat-turns-container [data-turn-anchor="${turnIdx}"]`);
            if (t2) t2.scrollIntoView({ behavior: "smooth", block: "start" });
          }
        },
        onOpenBudgetSettings: () => ctx.openSettingsModal?.({ tab: "context" }),
      });
    } catch {
      // ignore minimap errors
    }
  }

  async function loadQueue(convId) {
    if (!convId || state.draftChatMode || state.selectedRoomId) {
      state.messageQueue = [];
      renderQueueStrip();
      return;
    }
    try {
      const data = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/queue`);
      if (state.selectedConvId !== convId) return;
      state.messageQueue = Array.isArray(data.items) ? data.items : [];
      renderQueueStrip();
    } catch {
      // ignore queue fetch errors
    }
  }

  function renderQueueStrip() {
    const strip = container.querySelector("#composer-queue-strip");
    if (!strip) return;
    if (state.draftChatMode || state.selectedRoomId || !Array.isArray(state.messageQueue) || state.messageQueue.length === 0) {
      strip.innerHTML = "";
      strip.classList.add("hidden");
      return;
    }
    strip.classList.remove("hidden");
    const itemsHtml = state.messageQueue.map((item, idx) => {
      const qid = item.id || item.queue_id;
      return `
      <div class="queue-item" data-queue-id="${esc(qid)}">
        <span class="queue-idx">#${idx + 1}</span>
        <span class="queue-text" title="${esc(item.prompt)}">${esc(item.prompt)}</span>
        <div class="queue-actions">
          <button class="btn btn-xs btn-ghost queue-edit-btn" data-queue-id="${esc(qid)}" type="button">编辑</button>
          <button class="btn btn-xs btn-ghost queue-del-btn" data-queue-id="${esc(qid)}" type="button">移除</button>
        </div>
      </div>
    `;
    }).join("");
    strip.innerHTML = `
      <div class="queue-header">
        <span class="queue-title">待发送队列（${state.messageQueue.length} 条，本轮正常完成后按序自动发出）</span>
        <button id="wb-queue-clear" class="btn btn-xs btn-ghost" type="button">清空队列</button>
      </div>
      <div class="queue-list">${itemsHtml}</div>
    `;
    const convId = state.selectedConvId;
    strip.querySelector("#wb-queue-clear")?.addEventListener("click", async () => {
      if (!convId) return;
      try {
        await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/queue`, { method: "DELETE" });
        state.messageQueue = [];
        renderQueueStrip();
      } catch (err) {
        ctx.toast(err.message, "err");
      }
    });
    strip.querySelectorAll(".queue-del-btn").forEach((btn) => {
      btn.onclick = async () => {
        if (!convId) return;
        const qid = btn.dataset.queueId;
        try {
          const res = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/queue/${encodeURIComponent(qid)}`, { method: "DELETE" });
          state.messageQueue = Array.isArray(res.items) ? res.items : state.messageQueue.filter((x) => (x.id || x.queue_id) !== qid);
          renderQueueStrip();
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
    });
    strip.querySelectorAll(".queue-edit-btn").forEach((btn) => {
      btn.onclick = async () => {
        if (!convId) return;
        const qid = btn.dataset.queueId;
        const cur = state.messageQueue.find((x) => (x.id || x.queue_id) === qid);
        if (!cur) return;
        const nextText = window.prompt("编辑排队消息：", cur.prompt);
        if (nextText == null || !nextText.trim()) return;
        try {
          const res = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/queue/${encodeURIComponent(qid)}`, {
            method: "PATCH",
            body: { prompt: nextText.trim() },
          });
          state.messageQueue = Array.isArray(res.items) ? res.items : state.messageQueue;
          renderQueueStrip();
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
    });
  }

  async function loadDraftSkills() {
    const cwdVal = (state.draftChatCwd || "").trim();
    const params = new URLSearchParams();
    if (cwdVal) params.set("cwd", cwdVal);
    params.set("harness", activeHarness());
    const q = `?${params.toString()}`;
    try {
      const data = await apiFetch(`/api/skills${q}`);
      if (!state.draftChatMode) return;
      state.skills = Array.isArray(data.items) ? data.items : [];
      state.skillsGlobalDir = data.global_skills_dir || "";
      state.rules = Array.isArray(data.rules) ? data.rules : [];
      state.rulesGlobalDir = data.rules_dir || "";
      state.slashCommands = Array.isArray(data.slash_commands) ? data.slash_commands : [];
      renderHeader();
      updatePaletteFromDraft();
    } catch {
      // ignore draft skill fetch failures
    }
  }

  async function toggleSessionSkill(skillName, enabled) {
    const convId = state.selectedConvId;
    if (!convId || state.draftChatMode) return;
    const t = currentThread();
    state.skillsBusy = true;
    renderHeader();
    try {
      const body = { skill: skillName, enabled: Boolean(enabled), harness: activeHarness() };
      if (t && t.cwd) body.cwd = t.cwd;
      const data = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/skills`, {
        method: "PATCH",
        body,
      });
      if (state.selectedConvId !== convId) return;
      state.skills = Array.isArray(data.items) ? data.items : [];
      state.skillsGlobalDir = data.global_skills_dir || state.skillsGlobalDir;
      if (Array.isArray(data.rules)) {
        state.rules = data.rules;
        state.rulesGlobalDir = data.rules_dir || state.rulesGlobalDir;
      }
      if (Array.isArray(data.slash_commands)) {
        state.slashCommands = data.slash_commands;
      }
      updatePaletteFromDraft();
    } catch (err) {
      ctx.toast(err.message, "err");
    } finally {
      state.skillsBusy = false;
      renderHeader();
    }
  }

  async function loadTurnsAndSlash(convId) {
    const t = currentThread();
    const cwdParam = t && t.cwd ? `?cwd=${encodeURIComponent(t.cwd)}` : "";
    const slashParams = new URLSearchParams();
    if (t && t.cwd) slashParams.set("cwd", t.cwd);
    slashParams.set("harness", activeHarness());
    const [turnsData, slashData, skillsData] = await Promise.all([
      apiFetch(`/api/conversations/${encodeURIComponent(convId)}/turns`),
      apiFetch(`/api/conversations/${encodeURIComponent(convId)}/slash-commands?${slashParams.toString()}`),
      apiFetch(`/api/conversations/${encodeURIComponent(convId)}/skills${cwdParam}`).catch(() => null),
    ]);
    if (state.selectedConvId !== convId) return;
    state.turns = turnsData.items || [];
    state.preRewindAvailable = Boolean(turnsData.pre_rewind_available);
    state.runtime = turnsData.runtime || { active: false, conversation_id: convId };
    state.slashCommands = slashData.items || [];
    if (skillsData) {
      state.skills = Array.isArray(skillsData.items) ? skillsData.items : [];
      state.skillsGlobalDir = skillsData.global_skills_dir || "";
      state.rules = Array.isArray(skillsData.rules) ? skillsData.rules : [];
      state.rulesGlobalDir = skillsData.rules_dir || "";
    }
    renderHeader();
    renderPreRewindBar();
    renderTimeline(true);
    renderComposerControls();
  }

  function renderPreRewindBar() {
    const bar = container.querySelector("#wb-pre-rewind-bar");
    if (!bar) return;
    const t = currentThread();
    const isChat = t && t.registry === "chat";
    const rt = effectiveRuntime();
    if (!isChat || state.draftChatMode || !state.preRewindAvailable || rt.active) {
      bar.classList.add("hidden");
      bar.innerHTML = "";
      return;
    }
    bar.classList.remove("hidden");
    bar.innerHTML = `
      <span class="muted">刚才的代码还原已保留回撤前备份，在发送下一条新消息前可随时反悔：</span>
      <button id="wb-undo-code-restore-btn" class="btn btn-sm" type="button">撤销上次代码还原</button>
    `;
    const btn = bar.querySelector("#wb-undo-code-restore-btn");
    if (btn) {
      btn.onclick = async () => {
        btn.disabled = true;
        try {
          const res = await apiFetch(`/api/chats/${encodeURIComponent(t.name)}/undo-code-restore`, {
            method: "POST",
            body: {},
          });
          state.preRewindAvailable = false;
          renderPreRewindBar();
          const cnt = (res.restored_paths?.length || 0) + (res.deleted_paths?.length || 0);
          ctx.toast(`已撤销代码还原（恢复 ${cnt} 个文件）`, "ok");
          if (state.selectedConvId) {
            await loadTurnsAndSlash(state.selectedConvId);
          }
        } catch (err) {
          btn.disabled = false;
          ctx.toast(err.message, "err");
        }
      };
    }
  }

  async function openRewindModal(chat, turn) {
    if (!chat || chat.registry !== "chat" || typeof turn?.seq !== "number") return;
    const toSeq = Math.max(0, turn.seq - 1);
    let preview;
    try {
      preview = await apiFetch(
        `/api/chats/${encodeURIComponent(chat.name)}/rewind-preview?to_seq=${encodeURIComponent(String(toSeq))}`
      );
    } catch (err) {
      ctx.toast(err.message, "err");
      return;
    }
    const code = preview.code || {};
    const files = Array.isArray(code.files) ? code.files : [];
    const curH = chat.active_harness || "agy";
    const agyNote = curH === "agy"
      ? `<div class="rewind-warn-box">当前引擎为 <strong>agy</strong>，将采用懒重建（0 空跑 token），下次发送消息时自动开启新会话并注入前 ${preview.kept_count} 轮历史。</div>`
      : "";
    const gitWarn = code.git_head_changed
      ? `<div class="rewind-warn-box">检测到相关轮次发生过 <code>git commit</code>（HEAD 变更），文件快照仅还原工作区内容，不会重置 Git 提交历史。</div>`
      : "";
    const sshWarn = code.ssh_detected
      ? `<div class="rewind-warn-box">检测到被撤回轮次包含 <code>ssh / scp / rsync</code> 远端命令，本地快照无法回滚远端服务器副作用。</div>`
      : "";

    const filesHtml = files.length
      ? `
        <div class="stack" style="gap:8px; margin-top:8px;">
          <label class="row" style="gap:8px; cursor:pointer;">
            <input id="rewind-restore-code" type="checkbox" checked />
            <strong>同时还原工作区代码修改（共 ${files.length} 个文件）</strong>
          </label>
          <div id="rewind-file-list" class="rewind-file-list">
            ${files.map((f, idx) => {
              const badge = f.conflict
                ? `<span class="rewind-conflict-badge" title="Agent 修改后该文件又被手动编辑过">你手动修改过 · 默认跳过</span>`
                : "";
              const diffBlock = f.diff
                ? `<details class="rewind-diff-details"><summary>查看 diff (${esc(f.revert_action)} · +${f.added}/-${f.deleted})</summary><pre class="rewind-diff-pre">${esc(f.diff)}${f.diff_truncated ? "\n...(已截断)" : ""}</pre></details>`
                : `<span class="muted mono" style="font-size:11px;">${f.binary ? "二进制文件" : `${esc(f.revert_action)} (+${f.added}/-${f.deleted})`}</span>`;
              return `
                <div class="rewind-file-row">
                  <label class="row" style="gap:8px; align-items:center; cursor:pointer; flex-wrap:wrap;">
                    <input class="rewind-file-chk" type="checkbox" data-path="${esc(f.path)}" data-conflict="${f.conflict ? "1" : "0"}" ${f.default_selected ? "checked" : ""} />
                    <code class="mono" style="font-size:12px;">${esc(f.path)}</code>
                    ${badge}
                  </label>
                  ${diffBlock}
                </div>
              `;
            }).join("")}
          </div>
        </div>
      `
      : `<div class="muted" style="font-size:12.5px;">这些轮次没有产生需要还原的工作区文件改动（仅回撤对话历史）。</div>`;

    ctx.openModal(
      "回撤到此轮并编辑",
      `<div class="stack" style="gap:12px;">
        <div style="font-size:13px;">
          将删除第 <strong>${turn.seq}</strong> 轮及之后的 <strong>${preview.dropped_count}</strong> 轮对话（保留前 <strong>${preview.kept_count}</strong> 轮），并将原提问放回输入框。
        </div>
        ${preview.refill_prompt ? `<div class="muted" style="font-size:12px; background:var(--surface-2); padding:8px 10px; border-radius:8px; max-height:90px; overflow:auto;">将回填提问：${esc(preview.refill_prompt.slice(0, 260))}</div>` : ""}
        ${agyNote}
        ${gitWarn}
        ${sshWarn}
        ${filesHtml}
        <div class="row" style="justify-content:flex-end; gap:8px; margin-top:6px;">
          <button id="rewind-cancel-btn" class="btn btn-ghost btn-sm" type="button">取消</button>
          <button id="rewind-confirm-btn" class="btn btn-primary btn-sm" type="button">确认回撤</button>
        </div>
      </div>`
    );

    const masterChk = document.getElementById("rewind-restore-code");
    const fileListEl = document.getElementById("rewind-file-list");
    if (masterChk && fileListEl) {
      masterChk.onchange = () => {
        fileListEl.style.opacity = masterChk.checked ? "1" : "0.45";
        fileListEl.querySelectorAll("input.rewind-file-chk").forEach((el) => {
          el.disabled = !masterChk.checked;
        });
      };
    }
    document.getElementById("rewind-cancel-btn").onclick = () => ctx.closeModal();
    const confirmBtn = document.getElementById("rewind-confirm-btn");
    confirmBtn.onclick = async () => {
      confirmBtn.disabled = true;
      const restoreCode = Boolean(masterChk && masterChk.checked);
      const forceConflicts = [];
      const skipPaths = [];
      if (restoreCode) {
        document.querySelectorAll("input.rewind-file-chk").forEach((el) => {
          const p = el.dataset.path;
          const isConf = el.dataset.conflict === "1";
          if (!p) return;
          if (el.checked && isConf) forceConflicts.push(p);
          else if (!el.checked) skipPaths.push(p);
        });
      }
      try {
        const res = await apiFetch(`/api/chats/${encodeURIComponent(chat.name)}/rewind`, {
          method: "POST",
          body: {
            to_seq: toSeq,
            restore_code: restoreCode,
            force_conflict_paths: forceConflicts,
            skip_paths: skipPaths,
          },
        });
        ctx.closeModal();
        const updated = res.chat;
        if (updated) {
          const threads = state.registry.threads || [];
          const idx = threads.findIndex((x) => x.name === updated.name);
          if (idx >= 0) threads[idx] = updated;
          else threads.unshift(updated);
          state.selectedThreadName = updated.name;
          state.selectedConvId = updated.conversation_id;
          saveSelectedThread(updated);
          bindStream(updated.conversation_id);
        }
        state.preRewindAvailable = Boolean(res.code_restore?.pre_rewind_available);
        const parsedRefill = parseUserAttachments(res.refill_prompt || "");
        const nextText = parsedRefill.cleanText || res.refill_prompt || "";
        state.draft = nextText;
        saveDraftForCurrent();
        const ta = container.querySelector("#chat-input");
        if (ta) {
          ta.value = nextText;
          autoResizeComposer();
          ta.focus();
          ta.setSelectionRange(ta.value.length, ta.value.length);
        }
        await Promise.all([
          loadTurnsAndSlash(state.selectedConvId),
          loadThreads(),
        ]);
        const codeMsg = res.code_restore
          ? `，已还原 ${(res.code_restore.restored_paths?.length || 0) + (res.code_restore.deleted_paths?.length || 0)} 个文件`
          : "";
        ctx.toast(`已回撤到第 ${toSeq} 轮${codeMsg}`, "ok");
      } catch (err) {
        confirmBtn.disabled = false;
        ctx.toast(err.message, "err");
      }
    };
  }

  function openForkModal(chat, turn) {
    if (!chat || chat.registry !== "chat" || typeof turn?.seq !== "number") return;
    const defaultTitle = `${chat.title || chat.name} (分支 #${turn.seq})`;
    const isCustom = Boolean(chat.custom_cwd);
    const cwdSection = isCustom
      ? `
        <div class="stack" style="gap:6px;">
          <div class="rewind-warn-box">源对话绑定了自定义目录 <code class="mono">${esc(chat.cwd)}</code>：默认共享同一工作目录；如需隔离试错可切换为新建空目录。</div>
          <label class="row" style="gap:8px; cursor:pointer;"><input type="radio" name="fork-cwd-mode" value="auto" checked /> <span>共享原目录 (<code class="mono">${esc(chat.cwd)}</code>)</span></label>
          <label class="row" style="gap:8px; cursor:pointer;"><input type="radio" name="fork-cwd-mode" value="empty" /> <span>新建空白隔离沙箱目录</span></label>
        </div>
      `
      : `<div class="muted" style="font-size:12.5px;">将为新对话分配独立沙箱目录，并按第 ${turn.seq} 轮的工作区快照拷贝文件，原对话一字不动。</div>`;

    ctx.openModal(
      "从此轮后分叉新对话",
      `<div class="stack" style="gap:12px;">
        <div style="font-size:13px;">保留第 <strong>1 到 ${turn.seq} 轮</strong> 对话上下文，创建一条独立普通对话继续探索。</div>
        <div class="stack" style="gap:5px;">
          <label for="fork-title-input" style="font-size:12px;" class="muted">新对话标题</label>
          <input id="fork-title-input" class="input" type="text" value="${esc(defaultTitle)}" maxlength="80" />
        </div>
        ${cwdSection}
        <div class="row" style="justify-content:flex-end; gap:8px; margin-top:4px;">
          <button id="fork-cancel-btn" class="btn btn-ghost btn-sm" type="button">取消</button>
          <button id="fork-confirm-btn" class="btn btn-primary btn-sm" type="button">创建分叉对话</button>
        </div>
      </div>`
    );

    document.getElementById("fork-cancel-btn").onclick = () => ctx.closeModal();
    const confirmBtn = document.getElementById("fork-confirm-btn");
    confirmBtn.onclick = async () => {
      confirmBtn.disabled = true;
      const titleVal = (document.getElementById("fork-title-input")?.value || "").trim() || defaultTitle;
      const modeEl = document.querySelector('input[name="fork-cwd-mode"]:checked');
      const cwdMode = modeEl ? modeEl.value : "auto";
      try {
        const res = await apiFetch(`/api/chats/${encodeURIComponent(chat.name)}/fork`, {
          method: "POST",
          body: {
            up_to_seq: turn.seq,
            title: titleVal,
            cwd_mode: cwdMode,
          },
        });
        ctx.closeModal();
        const forked = res.chat;
        if (forked) {
          state.registry.threads = [forked, ...(state.registry.threads || []).filter((x) => x.name !== forked.name)];
          await selectConversation(forked.conversation_id);
        }
        await loadThreads();
        ctx.toast(`已从第 ${turn.seq} 轮分叉新对话`, "ok");
      } catch (err) {
        confirmBtn.disabled = false;
        ctx.toast(err.message, "err");
      }
    };
  }

  function createLiveTurnState({ id, kind, source, prompt = "", caption = "" }) {
    return {
      id,
      kind,
      source,
      prompt,
      caption,
      text: "",
      focus: "",
      checklist: [],
      traceItems: [],
      statusText: "Working",
      startedAtMs: Date.now(),
      stepsOpen: true,
      userScrolledSteps: false,
      finished: false,
      failed: false,
      error: "",
    };
  }

  function upsertLiveStep(live, key, item) {
    if (!live) return;
    if (!Array.isArray(live.traceItems)) live.traceItems = [];
    const idx = live.traceItems.findIndex((x) => x.key === key);
    if (idx === -1) {
      live.traceItems.push({ ...item, key });
      return;
    }
    const prev = live.traceItems[idx];
    const next = { ...prev, ...item, key };
    if (prev.kind === "tool" && item.kind === "tool") {
      if (prev.tool_info && !item.tool_info) {
        next.tool_info = prev.tool_info;
      }
      if (prev.detail && !item.detail) {
        next.detail = prev.detail;
      }
    }
    live.traceItems[idx] = next;
  }

  function bindStream(convId, { fromSeq = 0 } = {}) {
    closeStream();
    state.replayDone = false;
    state.activeSnapshotId = null;

    state.streamClose = connectConversationStream(convId, {
      fromSeq,
      onEvent(ev) {
        if (state.selectedConvId !== convId) return;
        if (typeof ev.seq === "number" && ev.seq > state.lastEventSeq) {
          state.lastEventSeq = ev.seq;
        }
        const type = ev.type;

        if (type === "queue_updated") {
          state.messageQueue = Array.isArray(ev.items) ? ev.items : [];
          renderQueueStrip();
          return;
        }

        if (type === "monitor_wake") {
          ctx.toast("后台监控已触发，正在唤醒当前会话…", "ok");
          return;
        }

        if (type === "snapshot") {
          state.runtime = ev.runtime || { active: false, conversation_id: convId };
          state.activeSnapshotId = state.runtime.active ? state.runtime.id : null;
          if (!state.runtime.active) {
            state.liveTurn = null;
          } else {
            state.liveTurn = createLiveTurnState({
              id: state.runtime.id,
              kind: state.runtime.kind,
              source: state.runtime.kind === "plan_run" ? "flowforge" : "workbench",
              prompt: state.runtime.prompt || (state.runtime.caption ? `Unit ${state.runtime.unit_id}: ${state.runtime.caption}` : ""),
              caption: state.runtime.caption || "",
            });
            const ts = Date.parse(state.runtime.started_at || "");
            if (Number.isFinite(ts)) {
              state.liveTurn.startedAtMs = ts;
            }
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
          state.liveTurn = createLiveTurnState({
            id: ev.turn_id,
            kind: "chat_turn",
            source: "workbench",
            prompt: ev.prompt || "",
          });
          renderSidebar();
          renderHeader();
          renderTimeline(false);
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
          state.liveTurn = createLiveTurnState({
            id: ev.run_id,
            kind: "plan_run",
            source: "flowforge",
            prompt: ev.prompt || (ev.script ? `$ ${ev.script}` : `Unit ${ev.unit_id}: ${ev.caption || ""}`),
            caption: `FFa 计划 Unit ${ev.unit_id}: ${ev.caption || ""}`,
          });
          state.liveTurn.statusText = `Unit ${ev.unit_id} 执行中...`;
          renderSidebar();
          renderHeader();
          renderLiveTurn();
          renderComposerControls();
          scrollToBottom(true);
          return;
        }

        if (type === "stream_event" && ev.payload) {
          if (!state.liveTurn) {
            state.liveTurn = createLiveTurnState({
              id: ev.turn_id || ev.run_id || "live",
              kind: ev.run_id ? "plan_run" : "chat_turn",
              source: ev.source || "workbench",
            });
          }
          const inner = ev.payload;
          if (inner.event === "step_update" && inner.step_update) {
            const su = inner.step_update;
            if (su.step_type === "checklist") {
              const normSteps = normalizeClientChecklist(su.steps);
              if (normSteps.length || Array.isArray(su.steps)) {
                state.liveTurn.checklist = normSteps;
              }
            } else if (su.step_type === "focus") {
              const foc = String(su.focus || "").trim();
              if (foc) state.liveTurn.focus = foc;
            } else if (su.step_type === "commentary") {
              const ctxt = String(su.text || "").trim();
              if (ctxt) {
                upsertLiveStep(state.liveTurn, `commentary:${su.step_index ?? state.liveTurn.traceItems.length}`, {
                  kind: "commentary",
                  text: ctxt,
                });
              }
            } else if (su.step_type === "thought") {
              upsertLiveStep(state.liveTurn, `thought:${su.step_index ?? state.liveTurn.traceItems.length}`, {
                kind: "thought",
                duration_seconds: su.duration_seconds != null ? Number(su.duration_seconds) : null,
                text: su.text || null,
                thinking_tokens: su.thinking_tokens != null ? Number(su.thinking_tokens) : null,
              });
            } else if (su.step_type === "agent_response") {
              if (typeof su.text_delta === "string" && su.text_delta) {
                state.liveTurn.text += su.text_delta;
              }
              if (su.state === "DONE") {
                if (su.usage && Number(su.usage.thinking_tokens) > 0) {
                  upsertLiveStep(state.liveTurn, `ag-thought:${su.step_index ?? state.liveTurn.traceItems.length}`, {
                    kind: "thought",
                    duration_seconds: su.duration_seconds != null ? Number(su.duration_seconds) : null,
                    text: null,
                    thinking_tokens: Number(su.usage.thinking_tokens),
                  });
                }
                if (su.duration_seconds != null) {
                  state.liveTurn.statusText = `响应完成 (${Number(su.duration_seconds).toFixed(1)}s)`;
                }
              }
            } else if (su.step_type === "tool") {
              const tname = String(su.tool_name || (su.tool_info && su.tool_info.name) || "tool");
              const norm = tname.toLowerCase();
              const rawParams = (su.tool_info && su.tool_info.parameters) || {};
              if (norm === "update_steps") {
                const normSteps = normalizeClientChecklist(rawParams.steps);
                if (normSteps.length || Array.isArray(rawParams.steps)) {
                  state.liveTurn.checklist = normSteps;
                }
              } else if (norm === "update_focus") {
                const foc = String(rawParams.focus || "").trim();
                if (foc) state.liveTurn.focus = foc;
              } else {
                const detail = su.tool_info ? JSON.stringify(su.tool_info) : "";
                upsertLiveStep(state.liveTurn, `tool:${su.step_index ?? state.liveTurn.traceItems.length}`, {
                  kind: "tool",
                  step_index: su.step_index,
                  tool_name: tname,
                  state: su.state || "ACTIVE",
                  duration_seconds: su.duration_seconds,
                  tool_info: su.tool_info || null,
                  detail,
                });
              }
            }
            scheduleLiveTurnRender();
          } else if (inner.event === "timeout_warning") {
            state.liveTurn.statusText = "耗时提醒（仍在运行中）";
            renderLiveTurn();
            addNotice(
              "长耗时提醒（进程未中断）",
              `<div class="alert alert-warn">${esc(inner.message || "本轮执行耗时较长，进程仍在继续运行。")}</div>`,
              "warn"
            );
            ctx.toast(inner.message || "本轮耗时较长，进程仍在运行", "warn");
            emitDesktopNotify({
              kind: "timeout",
              title: `长耗时提醒：${currentThread()?.title || currentThread()?.name || convId}`,
              body: inner.message || "本轮执行耗时较长，进程仍在运行。",
              route: { view: "chat", convId },
            });
          }
          return;
        }

        if (type === "script_output" && state.liveTurn) {
          state.liveTurn.text += ev.text || "";
          scheduleLiveTurnRender();
          return;
        }

        if (type === "interrupt_sent") {
          const msg = ev.message || ev.notice || "已发送 SIGINT 软中断，等待进程退出...";
          if (state.liveTurn) {
            state.liveTurn.statusText = msg;
            renderLiveTurn();
          }
          if (ev.ssh_detected) {
            addNotice("中断提醒（检测到 SSH 命令）", `<div class="alert alert-warn">${esc(msg)}</div>`, "warn");
          }
          return;
        }

        if (type === "interrupt_escalated") {
          const sigLabel = ev.signal || ev.stage || "SIGTERM/SIGKILL";
          if (state.liveTurn) {
            state.liveTurn.statusText = ev.message || `中断已升级为 ${sigLabel} 强制终止进程组...`;
            renderLiveTurn();
          }
          ctx.toast(ev.message || `子进程未响应 SIGINT，已升级发送 ${sigLabel}`, "warn");
          return;
        }

        if (type === "chat_end" || type === "unit_end") {
          state.pendingQuestionCollapsed = false;
          const nextConvId = ev.conversation_id || convId;
          if (ev.conversation_id && ev.conversation_id !== convId) {
            const threads = state.registry.threads || [];
            const match = threads.find((t) => t.conversation_id === convId || (ev.thread_name && t.name === ev.thread_name));
            if (match) {
              match.conversation_id = ev.conversation_id;
              match.session_pending = false;
            }
            if (state.selectedConvId === convId) {
              state.selectedConvId = ev.conversation_id;
              if (match) saveSelectedThread(match);
            }
          }
          const isFailed = Boolean(ev.error) || (Boolean(ev.outcome) && ev.outcome !== "completed");
          if (!state.liveTurn && isFailed) {
            state.liveTurn = createLiveTurnState({
              id: ev.turn_id || ev.run_id || "failed",
              kind: type === "unit_end" ? "plan_run" : "chat_turn",
              source: ev.source || "workbench",
              prompt: ev.prompt || "",
            });
          }
          if (state.liveTurn) {
            state.liveTurn.finished = true;
            if (isFailed) {
              state.liveTurn.failed = true;
              state.liveTurn.error = ev.error || `执行未完成 (${ev.outcome || "failed"})`;
              state.liveTurn.statusText = "执行失败";
              ctx.toast(state.liveTurn.error, "err");
            } else {
              state.liveTurn.failed = false;
              state.liveTurn.statusText = `完成 (${ev.outcome || "completed"})`;
            }
            renderLiveTurn();
          }
          if (state.replayDone) {
            const tLabel = currentThread()?.title || currentThread()?.name || nextConvId;
            if (isFailed) {
              emitDesktopNotify({
                kind: "error",
                title: `执行失败：${tLabel}`,
                body: ev.error || `执行未完成 (${ev.outcome || "failed"})`,
                route: { view: "chat", convId: nextConvId },
              });
            } else {
              const hasQ = extractFfaQuestions(state.liveTurn?.text || "", { isStreaming: false }).questionSets.length > 0;
              emitDesktopNotify({
                kind: hasQ ? "question" : "complete",
                title: hasQ ? `需要确认选项：${tLabel}` : `回复已完成：${tLabel}`,
                body: hasQ ? "Agent 输出了交互式选项卡片，点击前往确认。" : "点击查看最新回复。",
                route: { view: "chat", convId: nextConvId },
              });
            }
            const endedId = state.liveTurn?.id;
            Promise.all([loadTurnsAndSlash(nextConvId), loadThreads()]).then(() => {
              if (!isFailed && state.liveTurn && state.liveTurn.id === endedId && !state.liveTurn.failed) {
                state.liveTurn = null;
                renderLiveTurn();
              }
              if (nextConvId !== convId && state.selectedConvId === nextConvId) {
                state.lastEventSeq = 0;
                bindStream(nextConvId);
              }
              loadQueue(nextConvId).catch(() => {});
              loadContextMinimap(nextConvId).catch(() => {});
            }).catch(() => {});
          }
          return;
        }

        if (type === "worker_done" || type === "run_completed" || type === "pause" || type === "runner_error") {
          state.runtime = { active: false, conversation_id: convId };
          if (ev.error) {
            if (!state.liveTurn) {
              state.liveTurn = createLiveTurnState({
                id: ev.turn_id || ev.run_id || "failed",
                kind: ev.run_id ? "plan_run" : "chat_turn",
                source: ev.source || "workbench",
                prompt: ev.prompt || "",
              });
            }
            state.liveTurn.finished = true;
            state.liveTurn.failed = true;
            state.liveTurn.error = ev.error;
            state.liveTurn.statusText = "执行失败";
            ctx.toast(ev.error, "err");
          }
          if (state.replayDone && !state.liveTurn?.failed && !state.liveTurn?.finished) {
            state.liveTurn = null;
            Promise.all([loadTurnsAndSlash(convId), loadThreads()]).catch(() => {});
          } else {
            renderSidebar();
            renderHeader();
            renderLiveTurn();
            renderPendingQuestionDock(state.lastPendingDock);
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
    if ((state.selectedConvId && state.selectedConvId !== convId) || state.draftChatMode || state.selectedRoomId) {
      saveDraftForCurrent();
      if (state.selectedConvId) saveAttachmentsForCurrent();
    }
    leaveRoomMode();
    state.draftChatMode = false;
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
    state.chatVisibleLimit = 40;
    state.skillsOpen = false;
    state.preRewindAvailable = false;
    state.pendingQuestionCollapsed = false;
    state.lastPendingDock = null;
    saveSelectedThread(matched);
    state.liveTurn = null;
    state.localNotices = [];
    state.lastEventSeq = 0;
    state.messageQueue = [];
    renderQueueStrip();
    resetInputHistory();
    restoreDraftForThread(matched, convId);
    restoreAttachmentsForThread(matched, convId);
    renderSidebar();
    renderPreRewindBar();
    loadModels(matched.active_harness || "agy").catch(() => {});
    await loadTurnsAndSlash(convId);
    loadQueue(convId).catch(() => {});
    loadContextMinimap(convId).catch(() => {});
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
      const wsSkills = groups.skill.filter((s) => s.scope === "workspace");
      const globalSkills = groups.skill.filter((s) => s.scope !== "workspace");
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
          <div><strong>工作区技能（作用域内 .agents / .claude）</strong><ul>${mkRows(wsSkills) || "<li>暂无</li>"}</ul></div>
          <div><strong>全局跨 Harness 技能（FlowForge-agy/skills）</strong><ul>${mkRows(globalSkills) || "<li>暂无</li>"}</ul></div>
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
        saveAttachmentsForCurrent();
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

  async function compressImageForModel(file, { maxDim = 1280, quality = 0.82, minBytes = 140 * 1024 } = {}) {
    if (!file || typeof file.type !== "string" || !file.type.startsWith("image/") || file.type === "image/gif") {
      return null;
    }
    let imgSource = null;
    let revokeUrl = "";
    try {
      let w = 0;
      let h = 0;
      if (typeof createImageBitmap === "function") {
        imgSource = await createImageBitmap(file);
        w = imgSource.width;
        h = imgSource.height;
      } else {
        revokeUrl = URL.createObjectURL(file);
        const img = new Image();
        await new Promise((resolve, reject) => {
          img.onload = resolve;
          img.onerror = reject;
          img.src = revokeUrl;
        });
        imgSource = img;
        w = img.naturalWidth || img.width;
        h = img.naturalHeight || img.height;
      }
      if (!w || !h) return null;
      if (file.size <= minBytes && Math.max(w, h) <= maxDim) {
        return null;
      }
      const scale = Math.max(w, h) > maxDim ? maxDim / Math.max(w, h) : 1;
      const tw = Math.max(1, Math.round(w * scale));
      const th = Math.max(1, Math.round(h * scale));
      const canvas = document.createElement("canvas");
      canvas.width = tw;
      canvas.height = th;
      const ctx2d = canvas.getContext("2d");
      if (!ctx2d) return null;
      ctx2d.fillStyle = "#ffffff";
      ctx2d.fillRect(0, 0, tw, th);
      ctx2d.drawImage(imgSource, 0, 0, tw, th);
      const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
      if (!blob || blob.size <= 0 || blob.size >= file.size * 0.92) {
        return null;
      }
      const baseName = String(file.name || "screenshot").replace(/\.[^.]+$/, "") || "screenshot";
      return { blob, filename: `${baseName}.jpg` };
    } catch {
      return null;
    } finally {
      if (imgSource && typeof imgSource.close === "function") {
        try {
          imgSource.close();
        } catch {
          // ignore
        }
      }
      if (revokeUrl) {
        try {
          URL.revokeObjectURL(revokeUrl);
        } catch {
          // ignore
        }
      }
    }
  }

  async function uploadImageFile(file) {
    const comp = await compressImageForModel(file).catch(() => null);
    if (state.selectedRoomId) {
      const roomObj = state.roomBundle?.room;
      if (roomObj?.status === "archived") {
        ctx.toast("已归档作战群不可上传图片", "err");
        return;
      }
      state.uploadingImages = true;
      renderAttachmentsBar();
      renderComposerControls();
      try {
        const fd = new FormData();
        fd.append("file", file, file.name || "screenshot.png");
        if (comp?.blob) {
          fd.append("model_file", comp.blob, comp.filename);
        }
        const resp = await fetch(`/api/rooms/${encodeURIComponent(state.selectedRoomId)}/uploads`, {
          method: "POST",
          body: fd,
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          throw new Error(data.error || `${resp.status} ${resp.statusText}`);
        }
        state.pendingAttachments.push(data);
        saveAttachmentsForCurrent();
      } catch (err) {
        ctx.toast(`图片上传失败：${err.message}`, "err");
      } finally {
        state.uploadingImages = false;
        renderAttachmentsBar();
        renderComposerControls();
      }
      return;
    }
    if (state.draftChatMode) {
      try {
        await materializeDraftChat("图片对话");
      } catch (err) {
        ctx.toast(`初始化新对话失败：${err.message}`, "err");
        return;
      }
    }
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
      if (comp?.blob) {
        fd.append("model_file", comp.blob, comp.filename);
      }
      const resp = await fetch(`/api/conversations/${encodeURIComponent(convId)}/uploads`, {
        method: "POST",
        body: fd,
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(data.error || `${resp.status} ${resp.statusText}`);
      }
      state.pendingAttachments.push(data);
      saveAttachmentsForCurrent();
    } catch (err) {
      ctx.toast(`图片上传失败：${err.message}`, "err");
    } finally {
      state.uploadingImages = false;
      renderAttachmentsBar();
      renderComposerControls();
    }
  }

  async function sendPrompt(overrideRaw = null) {
    const isOverride = typeof overrideRaw === "string";
    const raw = isOverride ? overrideRaw : state.draft;
    const hasImages = isOverride ? false : state.pendingAttachments.length > 0;
    if (!raw.trim() && !hasImages) return;

    if (state.selectedRoomId) {
      const roomId = state.selectedRoomId;
      const roomText = raw.trim();
      const imagePaths = isOverride ? [] : state.pendingAttachments.map((a) => a.path);
      if (!roomText && imagePaths.length === 0) return;
      try {
        const res = await apiFetch(`/api/rooms/${encodeURIComponent(roomId)}/messages`, {
          method: "POST",
          body: { content: roomText, images: imagePaths, ...currentHarnessPrefs() },
        });
        if (roomText) {
          const rKey = `room:${roomId}`;
          const prevList = state.sessionSentByConv.get(rKey) || [];
          prevList.push(roomText);
          state.sessionSentByConv.set(rKey, prevList);
        }
        resetInputHistory();
        if (state.selectedRoomId === roomId) {
          if (!state.roomBundle) state.roomBundle = { room: null, spec: null, timeline: [] };
          if (res?.room) {
            state.roomBundle.room = { ...state.roomBundle.room, ...res.room };
            const idx = state.rooms.findIndex((r) => r.room_id === roomId);
            if (idx >= 0) state.rooms[idx] = { ...state.rooms[idx], ...res.room };
          }
          if (res?.event) {
            const tl = state.roomBundle.timeline || [];
            const eid = res.event.event_id;
            if (!eid || !tl.some((x) => x.event_id === eid)) {
              tl.push(res.event);
              state.roomBundle.timeline = tl;
            }
          }
          renderSidebar();
          renderHeader();
          renderTimeline(true);
          renderComposerControls();
        }
        if (!isOverride) {
          state.draft = "";
          state.pendingAttachments = [];
          state.paletteOpen = false;
          state.palettePrefix = "";
          saveDraftForCurrent();
          saveAttachmentsForCurrent();
          renderAttachmentsBar();
          const ta = container.querySelector("#chat-input");
          if (ta) {
            ta.value = "";
            autoResizeComposer();
          }
          renderSlashPalette();
          renderComposerControls();
          scrollToBottom(true);
        }
      } catch (err) {
        ctx.toast(err.message, "err");
      }
      return;
    }

    if (!state.selectedConvId && !state.draftChatMode) return;

    if (raw.trim().startsWith("/") && !hasImages) {
      const firstTok = raw.trim().split(/\s+/)[0];
      const wbSet = new Set(["/help", "/reload", "/mode", "/model", "/compact", "/switch", "/harness", "/tui"]);
      if (wbSet.has(firstTok)) {
        if (state.draftChatMode) {
          ctx.toast("请先发送首条消息或从左侧选择线程后再使用该命令", "err");
          return;
        }
        try {
          await handleWorkbenchCommand(raw);
          if (!isOverride) {
            state.draft = "";
            state.paletteOpen = false;
            saveDraftForCurrent();
            const ta = container.querySelector("#chat-input");
            if (ta) {
              ta.value = "";
              autoResizeComposer();
            }
            renderSlashPalette();
          }
        } catch (err) {
          ctx.toast(err.message, "err");
        }
        return;
      }
    }

    if (state.draftChatMode) {
      try {
        await materializeDraftChat(raw.trim());
      } catch (err) {
        ctx.toast(`创建新对话失败：${err.message}`, "err");
        return;
      }
    }

    const convId = state.selectedConvId;
    const t = currentThread();
    if (!convId) return;
    if (t?.build_status && t.build_status !== "active") return;

    let finalPrompt = raw;
    if (hasImages) {
      const baseText = raw.trim() ? raw.replace(/\s+$/, "") : "请查看附图。";
      const listLines = state.pendingAttachments.map((att) => `- ${att.path}`).join("\n");
      finalPrompt = `${baseText}\n\n[用户附图，请使用 read_file 查看]\n${listLines}`;
    }

    const grouped = groupHarnessModels(state.models, state.supportedEfforts);
    const sel = resolveModelSelection(grouped, state.model, state.effort);
    const effectiveModel = sel.resolvedModel || state.model || null;
    const effectiveEffort = sel.resolvedEffort || null;

    const overrides = {
      mode: state.mode || null,
      model: effectiveModel,
      dangerously_skip_permissions: state.dangerouslySkipPermissions,
    };

    const body = {
      prompt: finalPrompt,
      overrides,
      harness: activeHarness(),
      effort: effectiveEffort,
      images: hasImages ? state.pendingAttachments.map((att) => att.path) : [],
    };
    if (t && t.cwd) body.cwd = t.cwd;

    if (effectiveRuntime().active) {
      try {
        const qRes = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/queue`, {
          method: "POST",
          body,
        });
        state.messageQueue = Array.isArray(qRes.items) ? qRes.items : state.messageQueue;
        renderQueueStrip();
        if (!isOverride) {
          state.draft = "";
          state.pendingAttachments = [];
          state.paletteOpen = false;
          state.palettePrefix = "";
          saveDraftForCurrent();
          saveAttachmentsForCurrent();
          renderAttachmentsBar();
          const ta = container.querySelector("#chat-input");
          if (ta) {
            ta.value = "";
            autoResizeComposer();
          }
          renderSlashPalette();
          renderComposerControls();
        }
        ctx.toast(`已加入待发送队列（当前 ${state.messageQueue.length} 条）`, "ok");
      } catch (err) {
        ctx.toast(`加入队列失败：${err.message}`, "err");
      }
      return;
    }

    try {
      const res = await apiFetch(`/api/conversations/${encodeURIComponent(convId)}/chat`, {
        method: "POST",
        body,
      });
      const sentText = raw.trim();
      if (sentText) {
        const prevList = state.sessionSentByConv.get(convId) || [];
        prevList.push(sentText);
        state.sessionSentByConv.set(convId, prevList);
      }
      state.runtime = res.runtime || { active: true, kind: "chat_turn", id: res.turn_id, conversation_id: convId };
      state.preRewindAvailable = false;
      if (!isOverride) {
        state.draft = "";
        state.pendingAttachments = [];
        state.paletteOpen = false;
        saveDraftForCurrent();
        saveAttachmentsForCurrent();
        resetInputHistory();
        const ta = container.querySelector("#chat-input");
        if (ta) {
          ta.value = "";
          autoResizeComposer();
        }
        renderAttachmentsBar();
        renderSlashPalette();
      }
      renderHeader();
      renderPreRewindBar();
      renderComposerControls();
      if (isOverride) {
        if (!state.liveTurn) {
          state.liveTurn = createLiveTurnState({
            id: res.turn_id,
            kind: "chat_turn",
            source: "workbench",
            prompt: finalPrompt,
          });
        }
        renderTimeline(false);
      }
    } catch (err) {
      ctx.toast(err.message, "err");
    }
  }

  function updatePaletteFromDraft() {
    const text = state.draft;
    if (state.selectedRoomId && state.roomBundle?.room?.members) {
      const mm = text.match(/^([\s\S]*?)@([A-Za-z0-9._-]*)$/);
      if (mm) {
        const prefix = mm[1] || "";
        const q = (mm[2] || "").toLowerCase();
        const leadName = state.roomBundle.room.lead || "";
        const candidates = (state.roomBundle.room.members || [])
          .filter((name) => name.toLowerCase().includes(q))
          .map((name) => ({
            category: "mention",
            command: `@${name}`,
            usage: name === leadName ? "Lead" : "Owner",
            description: `在作战群中直接点名唤醒 ${name}`,
          }));
        state.palettePrefix = prefix;
        state.paletteItems = candidates;
        state.paletteOpen = candidates.length > 0;
        state.paletteIndex = 0;
        renderSlashPalette();
        return;
      }
    }
    const m = text.match(/^((?:\s*\/[A-Za-z0-9_.-]+\s+){0,3}\s*)\/([^\s]*)$/);
    if (!m) {
      state.paletteOpen = false;
      state.paletteItems = [];
      state.paletteIndex = 0;
      state.palettePrefix = "";
      renderSlashPalette();
      return;
    }
    const prefix = m[1] || "";
    const q = (m[2] || "").toLowerCase();
    const hasChainPrefix = prefix.trim().length > 0;
    const usedCmds = new Set(
      (prefix.match(/\/[A-Za-z0-9_.-]+/g) || []).map((tok) => tok.toLowerCase())
    );
    const filtered = state.slashCommands.filter((c) => {
      if (hasChainPrefix) {
        if (c.category !== "skill") return false;
        if (usedCmds.has(String(c.command || "").toLowerCase())) return false;
      }
      return (
        c.name.toLowerCase().includes(q) ||
        c.command.toLowerCase().includes(q) ||
        String(c.description || "").toLowerCase().includes(q)
      );
    });
    state.palettePrefix = prefix;
    state.paletteItems = filtered;
    state.paletteOpen = filtered.length > 0;
    state.paletteIndex = 0;
    renderSlashPalette();
  }

  function resetInputHistory() {
    state.historyIndex = -1;
    state.historyDraftBackup = "";
    state.historyCursorUntouched = false;
  }

  function getSentHistory() {
    const out = [];
    const pushClean = (raw) => {
      const { cleanText } = parseUserAttachments(raw);
      const t = cleanText.trim();
      if (!t) return;
      if (out.length === 0 || out[out.length - 1] !== t) {
        out.push(t);
      }
    };
    if (state.selectedRoomId && !state.draftChatMode) {
      for (const ev of state.roomBundle?.timeline || []) {
        if (ev && ev.type === "user" && typeof ev.content === "string" && ev.content.trim()) {
          pushClean(ev.content);
        }
      }
      const extraRoom = state.sessionSentByConv.get(`room:${state.selectedRoomId}`) || [];
      for (const s of extraRoom) {
        pushClean(s);
      }
      return out;
    }
    for (const turn of state.turns || []) {
      const combined = (turn.inputs || []).map((i) => i.text || i.raw_content || "").filter(Boolean).join("\n\n");
      if (combined) pushClean(combined);
    }
    const extra = state.selectedConvId ? (state.sessionSentByConv.get(state.selectedConvId) || []) : [];
    for (const s of extra) {
      pushClean(s);
    }
    return out;
  }

  function autoResizeComposer() {
    const ta = container.querySelector("#chat-input");
    if (!ta) return;
    ta.style.height = "auto";
    const next = Math.min(200, Math.max(30, ta.scrollHeight));
    ta.style.height = `${next}px`;
  }

  function applyPaletteChoice(item, { executeIfNoArg = false } = {}) {
    if (!item) return;
    const prefix = String(state.palettePrefix || "");
    if (!prefix.trim() && executeIfNoArg && item.category === "workbench" && noArgWorkbenchCmd(item.command)) {
      state.draft = item.command;
      state.paletteOpen = false;
      state.palettePrefix = "";
      renderSlashPalette();
      sendPrompt();
      return;
    }
    state.draft = `${prefix}${item.command} `;
    state.paletteOpen = false;
    state.palettePrefix = "";
    saveDraftForCurrent();
    const ta = container.querySelector("#chat-input");
    if (ta) {
      ta.value = state.draft;
      autoResizeComposer();
      ta.focus();
    }
    renderSlashPalette();
  }

  function buildShell() {
    container.innerHTML = `
      <div id="workbench-layout" class="workbench-layout ${state.sidebarCollapsed ? "sidebar-collapsed" : ""}">
        <aside class="panel thread-sidebar">
          <div class="panel-header">
            <h3>会话工作台</h3>
            <button id="wb-refresh-threads" class="icon-btn" type="button" title="刷新会话与线程列表" aria-label="刷新会话与线程列表">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg>
            </button>
          </div>
          <div class="panel-body stack" style="gap:8px;">
            <button id="wb-new-chat-btn" class="ag-new-chat-btn ${state.draftChatMode ? "active" : ""}" type="button">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
              <span>新建对话</span>
            </button>
            <input id="wb-thread-filter" class="input" type="text" placeholder="搜索对话标题 / 项目名 / ID..." value="${esc(state.filterText)}" />
            <div id="wb-thread-list" class="stack" style="gap:3px;"></div>
            <details class="tool-card">
              <summary class="muted">按 ID 打开任意会话</summary>
              <form id="wb-adhoc-form" class="stack" style="margin-top:8px; gap:6px;">
                <input id="wb-adhoc-id" class="input mono" type="text" placeholder="conversation_id (UUID)" required />
                <input id="wb-adhoc-cwd" class="input mono" type="text" placeholder="可选：工作目录绝对路径" />
                <button class="btn btn-sm" type="submit">打开会话</button>
              </form>
            </details>
          </div>
          <div class="thread-sidebar-footer">
            <button id="wb-settings-btn" class="sidebar-settings-btn" type="button" title="打开设置（外观、桌面端与运行环境）">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
              <span>设置</span>
            </button>
          </div>
        </aside>
        <div id="wb-sidebar-resizer" class="sidebar-resizer" role="separator" aria-orientation="vertical" aria-label="拖拽调整侧边栏宽度" title="拖拽调整侧边栏宽度（双击恢复默认）"></div>

        <section class="chat-main">
          <div id="chat-header" class="panel-header chat-header"></div>
          <div id="wb-pre-rewind-bar" class="pre-rewind-bar hidden"></div>
          <div class="chat-body-with-minimap">
            <aside id="wb-context-minimap" class="ctx-minimap-rail hidden" aria-label="上下文小地图"></aside>
            <div id="chat-timeline" class="chat-timeline">
              <div class="ag-chat-stream">
                <div id="chat-turns-container"></div>
                <div id="chat-notices-container" class="stack" style="gap:8px; margin-top:10px;"></div>
                <div id="live-turn-box"></div>
              </div>
            </div>
          </div>
          <div class="ag-composer-wrap">
            <div id="wb-pending-question-dock" class="ffa-q-dock hidden"></div>
            <div id="slash-palette" class="slash-palette hidden"></div>
            <div id="composer-queue-strip" class="composer-queue-strip hidden"></div>
            <div id="composer-busy-banner" class="alert alert-warn hidden" style="margin-bottom:8px;"></div>
            <div class="ag-composer-shell">
              <div class="ag-composer-halo" aria-hidden="true"><div class="ag-glow-rotor"></div></div>
              <div class="ag-composer-ring" aria-hidden="true"><div class="ag-glow-rotor"></div></div>
              <div class="ag-composer-card">
                <div id="composer-attachments" class="composer-attachments hidden"></div>
                <input id="wb-image-input" type="file" accept="image/png,image/jpeg,image/gif,image/webp,image/bmp" multiple class="hidden" />
                <textarea id="chat-input" rows="1" class="ag-composer-textarea" placeholder="向项目线程提问，空框按 ↑/↓ 切换历史，粘贴截图或输入 / 触发命令（Enter 发送，Shift+Enter 换行）"></textarea>
                <div id="composer-controls" class="ag-composer-bar"></div>
              </div>
            </div>
          </div>
        </section>
        <aside id="wb-agent-panel" class="wb-agent-panel ${state.agentPanelOpen ? "is-open" : ""}" aria-label="会话信息面板"></aside>
      </div>
    `;

    container.querySelector("#wb-refresh-threads").onclick = () => {
      Promise.all([loadThreads(), loadRooms()]).catch((e) => ctx.toast(e.message, "err"));
    };
    const sbSettingsBtn = container.querySelector("#wb-settings-btn");
    if (sbSettingsBtn) {
      sbSettingsBtn.onclick = () => ctx.openSettingsModal?.();
    }
    ctx.onSidebarStateChange?.(state.sidebarCollapsed);
    subscribeMonitors(() => {
      try {
        renderHeader();
      } catch {}
    });
    applySidebarWidth(state.sidebarWidth);
    const resizerEl = container.querySelector("#wb-sidebar-resizer");
    if (resizerEl) {
      resizerEl.addEventListener("dblclick", () => {
        state.sidebarWidth = DEFAULT_SIDEBAR_WIDTH;
        applySidebarWidth(state.sidebarWidth);
        saveUiPrefs();
      });
      resizerEl.addEventListener("pointerdown", (e) => {
        if (e.button !== 0 || state.sidebarCollapsed) return;
        const layout = container.querySelector("#workbench-layout");
        if (!layout) return;
        e.preventDefault();
        const layoutLeft = layout.getBoundingClientRect().left;
        layout.classList.add("is-resizing");
        resizerEl.classList.add("is-dragging");
        document.body.style.cursor = "col-resize";
        try { resizerEl.setPointerCapture(e.pointerId); } catch {}

        const onMove = (ev) => {
          const nextW = clampSidebarWidth(ev.clientX - layoutLeft);
          state.sidebarWidth = nextW;
          layout.style.setProperty("--sidebar-width", `${nextW}px`);
        };
        const onUp = (ev) => {
          layout.classList.remove("is-resizing");
          resizerEl.classList.remove("is-dragging");
          document.body.style.cursor = "";
          try { resizerEl.releasePointerCapture(ev.pointerId); } catch {}
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          window.removeEventListener("pointercancel", onUp);
          saveUiPrefs();
        };
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onUp);
      });
    }
    window.addEventListener("resize", () => {
      applySidebarWidth(state.sidebarWidth);
    });
    container.querySelector("#wb-new-chat-btn").onclick = () => {
      enterNewChatDraft().catch((e) => ctx.toast(e.message, "err"));
    };
    container.querySelector("#wb-thread-filter").oninput = (e) => {
      state.filterText = e.target.value;
      saveUiPrefs();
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
    const composerCard = container.querySelector(".ag-composer-card");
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
    composerCard.addEventListener("dragover", (e) => {
      if (Array.from(e.dataTransfer?.types || []).includes("Files")) {
        e.preventDefault();
        composerCard.classList.add("drag-active");
      }
    });
    composerCard.addEventListener("dragleave", () => {
      composerCard.classList.remove("drag-active");
    });
    composerCard.addEventListener("drop", async (e) => {
      composerCard.classList.remove("drag-active");
      const files = Array.from(e.dataTransfer?.files || []).filter((f) => f.type.startsWith("image/") || IMAGE_EXT_RE.test(f.name || ""));
      if (files.length === 0) return;
      e.preventDefault();
      for (const f of files) {
        await uploadImageFile(f);
      }
    });
    ta.addEventListener("mousedown", () => {
      state.historyCursorUntouched = false;
    });
    ta.oninput = (e) => {
      state.draft = e.target.value;
      resetInputHistory();
      saveDraftForCurrent();
      autoResizeComposer();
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
      if (!e.isComposing && e.key === "Tab" && e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey && !state.selectedRoomId && !state.paletteOpen) {
        e.preventDefault();
        const modeCycle = ["", "plan", "auto", "accept-edits"];
        const curIdx = Math.max(0, modeCycle.indexOf(state.mode || ""));
        const nextMode = modeCycle[(curIdx + 1) % modeCycle.length];
        state.mode = nextMode;
        if (nextMode === "plan") {
          state.dangerouslySkipPermissions = false;
        }
        saveUiPrefs();
        renderComposerControls();
        return;
      }
      if (!e.isComposing && !e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
        if (e.key === "ArrowLeft" || e.key === "ArrowRight" || e.key === "Home" || e.key === "End") {
          state.historyCursorUntouched = false;
        } else if (e.key === "ArrowUp") {
          const hist = getSentHistory();
          if (state.historyIndex === -1) {
            if (ta.value.trim() === "" && hist.length > 0) {
              e.preventDefault();
              state.historyDraftBackup = ta.value;
              state.historyIndex = hist.length - 1;
              ta.value = state.draft = hist[state.historyIndex];
              state.historyCursorUntouched = true;
              saveDraftForCurrent();
              autoResizeComposer();
              ta.setSelectionRange(ta.value.length, ta.value.length);
              return;
            }
          } else if (hist.length > 0) {
            const onFirstLine = !ta.value.slice(0, ta.selectionStart).includes("\n");
            if (state.historyCursorUntouched || onFirstLine) {
              e.preventDefault();
              state.historyIndex = Math.max(0, state.historyIndex - 1);
              ta.value = state.draft = hist[state.historyIndex];
              state.historyCursorUntouched = true;
              saveDraftForCurrent();
              autoResizeComposer();
              ta.setSelectionRange(ta.value.length, ta.value.length);
              return;
            }
          }
        } else if (e.key === "ArrowDown" && state.historyIndex !== -1) {
          const hist = getSentHistory();
          const onLastLine = !ta.value.slice(ta.selectionEnd).includes("\n");
          if (state.historyCursorUntouched || onLastLine) {
            e.preventDefault();
            if (state.historyIndex < hist.length - 1) {
              state.historyIndex += 1;
              ta.value = state.draft = hist[state.historyIndex];
              state.historyCursorUntouched = true;
              saveDraftForCurrent();
              autoResizeComposer();
              ta.setSelectionRange(ta.value.length, ta.value.length);
            } else {
              const backup = state.historyDraftBackup;
              ta.value = state.draft = backup;
              resetInputHistory();
              saveDraftForCurrent();
              autoResizeComposer();
              ta.setSelectionRange(ta.value.length, ta.value.length);
            }
            return;
          }
        }
      }
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendPrompt();
      }
    };

    if (!state.pickerDocBound) {
      state.pickerDocBound = true;
      document.addEventListener("click", (e) => {
        if (Date.now() < (state.suppressPickerCloseUntil || 0)) {
          return;
        }
        if (state.openPicker && !e.target.closest(".ag-picker-wrap")) {
          state.openPicker = null;
          renderComposerControls();
        }
        if (state.skillsOpen && !e.target.closest(".wb-skills-wrap")) {
          state.skillsOpen = false;
          renderHeader();
        }
      });
      document.addEventListener("keydown", (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        const modalBackdrop = document.getElementById("modal-backdrop");
        const modalOpen = Boolean(modalBackdrop && !modalBackdrop.classList.contains("hidden"));
        const viewChatActive = Boolean(container.classList.contains("active"));

        if (e.key === "Escape") {
          if (state.openPicker) {
            state.openPicker = null;
            renderComposerControls();
          }
          if (state.skillsOpen) {
            state.skillsOpen = false;
            renderHeader();
          }
          return;
        }

        if (!viewChatActive || modalOpen) return;

        // 1. Ctrl+B: toggle sidebar collapse
        if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === "b") {
          e.preventDefault();
          toggleSidebar();
          return;
        }

        // 2. Alt+ArrowUp / Alt+ArrowDown: switch adjacent visible sidebar item
        if (e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
          e.preventDefault();
          stepSidebarSelection(e.key === "ArrowUp" ? -1 : 1);
          return;
        }

        // 3. Pending ffa-question card keyboard navigation (only when not typing in an input/textarea/select)
        if (e.ctrlKey || e.metaKey || e.altKey || state.openPicker || state.paletteOpen) return;
        const ae = document.activeElement;
        if (ae && (ae.matches("input, textarea, select, [contenteditable='true']") || ae.isContentEditable)) {
          return;
        }

        const qCtx = getActivePendingQuestionCard();
        if (!qCtx) return;

        const { card, qItem, opts, isMulti, qItems, curStep } = qCtx;

        if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
          if (qItems.length > 1) {
            e.preventDefault();
            const nextStep = e.key === "ArrowLeft" ? curStep - 1 : curStep + 1;
            setQuestionCardStep(card, nextStep);
          }
          return;
        }

        if (e.key === "ArrowUp" || e.key === "ArrowDown") {
          if (opts.length === 0) return;
          e.preventDefault();
          const curFocusIdx = opts.findIndex((o) => o.classList.contains("is-kb-focus"));
          const curSelIdx = opts.findIndex((o) => o.classList.contains("selected"));
          const baseIdx = curFocusIdx >= 0 ? curFocusIdx : (curSelIdx >= 0 ? curSelIdx : (e.key === "ArrowDown" ? -1 : 0));
          const delta = e.key === "ArrowUp" ? -1 : 1;
          const nextIdx = (baseIdx + delta + opts.length) % opts.length;
          opts.forEach((o, i) => o.classList.toggle("is-kb-focus", i === nextIdx));
          const targetOpt = opts[nextIdx];
          targetOpt.scrollIntoView({ block: "nearest" });
          if (!isMulti) {
            opts.forEach((o) => o.classList.toggle("selected", o === targetOpt));
            if (isQuestionItemAnswered(qItem) && qItem.dataset.skipped === "1") {
              delete qItem.dataset.skipped;
            }
            updateQuestionCardSubmitState(card);
          }
          return;
        }

        if (e.key === " ") {
          const targetOpt = opts.find((o) => o.classList.contains("is-kb-focus"));
          if (!targetOpt) return;
          e.preventDefault();
          targetOpt.click();
          return;
        }

        if (/^[1-9]$/.test(e.key) && !e.shiftKey) {
          const idx = Number(e.key) - 1;
          if (idx >= 0 && idx < opts.length) {
            e.preventDefault();
            opts.forEach((o, i) => o.classList.toggle("is-kb-focus", i === idx));
            const targetOpt = opts[idx];
            targetOpt.scrollIntoView({ block: "nearest" });
            targetOpt.click();
          }
          return;
        }

        if (e.key === "Enter" && !e.shiftKey) {
          const focusedOpt = opts.find((o) => o.classList.contains("is-kb-focus"));
          if (focusedOpt && focusedOpt.dataset.isOther === "1") {
            const otherInp = focusedOpt.querySelector(".ffa-q-other-input");
            if (otherInp && !otherInp.value.trim()) {
              e.preventDefault();
              focusedOpt.classList.add("selected");
              updateQuestionCardSubmitState(card);
              otherInp.focus();
              return;
            }
          }
          const primaryBtn = qItem.querySelector(".ffa-q-primary-btn");
          if (primaryBtn && !primaryBtn.disabled) {
            e.preventDefault();
            primaryBtn.click();
          }
        }
      });
    }

    const turnsBox = container.querySelector("#chat-turns-container");
    if (turnsBox) {
      turnsBox.addEventListener("toggle", (e) => {
        const det = e.target;
        if (det && det.classList?.contains("ag-work-details") && det.open) {
          const listEl = det.querySelector(".ag-work-list.is-scrollable-hist");
          if (listEl) {
            listEl.scrollTop = listEl.scrollHeight;
            syncScrollFade(listEl);
          }
        }
      }, true);
      turnsBox.addEventListener("scroll", (e) => {
        const listEl = e.target;
        if (listEl && listEl.classList?.contains("is-scrollable-hist")) {
          syncScrollFade(listEl);
        }
      }, true);
    }

    const isQuestionItemAnswered = (qi) => {
      if (!qi) return false;
      const selOpts = Array.from(qi.querySelectorAll(".ffa-q-opt.selected"));
      return selOpts.some((optEl) => {
        if (optEl.dataset.isOther === "1") {
          const inp = optEl.querySelector(".ffa-q-other-input");
          return Boolean(inp && inp.value.trim());
        }
        return true;
      });
    };

    const isQuestionItemSkipped = (qi) => Boolean(qi && qi.dataset.skipped === "1");

    const isQuestionItemResolved = (qi) => isQuestionItemAnswered(qi) || isQuestionItemSkipped(qi);

    const updateQuestionCardSubmitState = (card) => {
      if (!card) return;
      const qItems = Array.from(card.querySelectorAll(".ffa-q-item"));
      const allResolved = qItems.length > 0 && qItems.every(isQuestionItemResolved);
      qItems.forEach((qi, idx) => {
        const curAnswered = isQuestionItemAnswered(qi);
        if (curAnswered && qi.dataset.skipped === "1") {
          delete qi.dataset.skipped;
        }
        const curSkipped = isQuestionItemSkipped(qi);
        qi.classList.toggle("is-skipped", curSkipped);
        const curResolved = curAnswered || curSkipped;
        const isLast = idx === qItems.length - 1;
        const primaryBtn = qi.querySelector(".ffa-q-primary-btn");
        if (primaryBtn) {
          if (allResolved) {
            primaryBtn.dataset.action = "submit";
            primaryBtn.innerHTML = '提交 <span class="ffa-q-enter-glyph" aria-hidden="true">↵</span>';
            primaryBtn.disabled = false;
            primaryBtn.title = "";
          } else if (curResolved || !isLast) {
            primaryBtn.dataset.action = "next";
            primaryBtn.innerHTML = '下一题 <span class="ffa-q-enter-glyph" aria-hidden="true">→</span>';
            primaryBtn.disabled = !curResolved;
            primaryBtn.title = "";
          } else {
            primaryBtn.dataset.action = "submit";
            primaryBtn.innerHTML = '提交 <span class="ffa-q-enter-glyph" aria-hidden="true">↵</span>';
            primaryBtn.disabled = true;
            primaryBtn.title = qItems.length > 1 ? "请先回答或跳过所有问题" : "";
          }
        }
        const prevBtn = qi.querySelector(".ffa-q-prev-btn");
        if (prevBtn) prevBtn.disabled = idx === 0;
        const nextBtn = qi.querySelector(".ffa-q-next-btn");
        if (nextBtn) nextBtn.disabled = idx === qItems.length - 1;
      });
    };

    const setQuestionCardStep = (card, nextIdx) => {
      if (!card) return;
      const qItems = Array.from(card.querySelectorAll(".ffa-q-item"));
      if (qItems.length === 0) return;
      const clamped = Math.max(0, Math.min(qItems.length - 1, Number(nextIdx) || 0));
      card.dataset.activeStep = String(clamped);
      qItems.forEach((qi, idx) => {
        qi.classList.toggle("is-active", idx === clamped);
      });
      updateQuestionCardSubmitState(card);
    };

    const collectQuestionCardAnswer = (card) => {
      const qItems = Array.from(card.querySelectorAll(".ffa-q-item"));
      if (qItems.length === 0 || !qItems.every(isQuestionItemResolved)) return "";
      const lines = [];
      qItems.forEach((qi, i) => {
        const chosen = [];
        qi.querySelectorAll(".ffa-q-opt.selected").forEach((optEl) => {
          if (optEl.dataset.isOther === "1") {
            const txt = optEl.querySelector(".ffa-q-other-input")?.value?.trim();
            if (txt) chosen.push(txt);
          } else {
            const txt = optEl.dataset.optText || "";
            if (txt) chosen.push(txt);
          }
        });
        const joined = chosen.join("；") || (isQuestionItemSkipped(qi) ? FFA_Q_SKIPPED_TEXT : "");
        if (qItems.length === 1) {
          if (joined) lines.push(joined);
        } else {
          lines.push(`Q${i + 1}: ${joined || FFA_Q_SKIPPED_TEXT}`);
        }
      });
      return lines.join("\n").trim();
    };

    const dismissQuestionCard = async (triggerBtn) => {
      if (state.selectedRoomId) {
        const roomId = state.selectedRoomId;
        if (triggerBtn) triggerBtn.disabled = true;
        try {
          const res = await apiFetch(`/api/rooms/${encodeURIComponent(roomId)}/questions/dismiss`, {
            method: "POST",
            body: { question_id: state.roomBundle?.room?.pending_question?.id || null },
          });
          if (state.selectedRoomId === roomId) {
            if (res?.room) {
              if (state.roomBundle) {
                state.roomBundle.room = { ...state.roomBundle.room, ...res.room };
              }
              const rIdx = state.rooms.findIndex((rm) => rm.room_id === roomId);
              if (rIdx >= 0) state.rooms[rIdx] = { ...state.rooms[rIdx], ...res.room };
            }
            if (res?.event && state.roomBundle) {
              const tl = state.roomBundle.timeline || [];
              const eid = res.event.event_id;
              if (!eid || !tl.some((x) => x.event_id === eid)) {
                tl.push(res.event);
                state.roomBundle.timeline = tl;
              }
            }
            state.pendingQuestionCollapsed = false;
            state.lastPendingDock = null;
            renderPendingQuestionDock(null);
            renderSidebar();
            renderHeader();
            renderTimeline(false);
          }
        } catch (err) {
          ctx.toast(`取消提问失败：${err.message}`, "err");
          if (triggerBtn) triggerBtn.disabled = false;
          return;
        }
      } else {
        if (state.selectedConvId && state.lastPendingDock) {
          const dismissKey = `${state.selectedConvId}:${state.lastPendingDock.turnIdx ?? 0}`;
          state.dismissedChatQuestionKeys.add(dismissKey);
        }
        state.pendingQuestionCollapsed = false;
        state.lastPendingDock = null;
        renderPendingQuestionDock(null);
      }
      container.querySelector("#chat-input")?.focus();
    };

    const submitQuestionCard = async (card, triggerBtn) => {
      const answerText = collectQuestionCardAnswer(card);
      if (!answerText) return;
      if (triggerBtn) triggerBtn.disabled = true;
      const allActionBtns = Array.from(card.querySelectorAll(".ffa-q-primary-btn, .ffa-q-skip-btn, .ffa-q-dismiss-btn"));
      allActionBtns.forEach((b) => { b.disabled = true; });
      if (state.selectedRoomId) {
        try {
          await apiFetch(`/api/rooms/${encodeURIComponent(state.selectedRoomId)}/questions/answer`, {
            method: "POST",
            body: {
              answer: answerText,
              question_id: state.roomBundle?.room?.pending_question?.id || null,
              ...currentHarnessPrefs(),
            },
          });
        } catch (err) {
          ctx.toast(err.message, "err");
          allActionBtns.forEach((b) => { b.disabled = false; });
          updateQuestionCardSubmitState(card);
        }
        return;
      }
      try {
        await sendPrompt(answerText);
      } catch (err) {
        ctx.toast(err?.message || "提交失败", "err");
        allActionBtns.forEach((b) => { b.disabled = false; });
        updateQuestionCardSubmitState(card);
      }
    };

    const bindQuestionInteractionContainer = (el) => {
      if (!el) return;
      el.addEventListener("input", (e) => {
        const otherInp = e.target.closest(".ffa-q-other-input");
        if (!otherInp) return;
        const qItem = otherInp.closest(".ffa-q-item");
        const otherOpt = otherInp.closest(".ffa-q-opt.is-other");
        const card = otherInp.closest(".ffa-q-card");
        if (!qItem || !otherOpt || !card) return;
        const hasText = Boolean(otherInp.value.trim());
        if (hasText && qItem.dataset.skipped === "1") {
          delete qItem.dataset.skipped;
        }
        if (qItem.dataset.multi !== "1" && hasText) {
          qItem.querySelectorAll(".ffa-q-opt.selected").forEach((opt) => {
            if (opt !== otherOpt) opt.classList.remove("selected");
          });
        }
        otherOpt.classList.toggle("selected", hasText);
        updateQuestionCardSubmitState(card);
      });
      el.addEventListener("keydown", (e) => {
        const otherInp = e.target.closest(".ffa-q-other-input");
        if (!otherInp) return;
        if (e.key === "Escape") {
          e.stopPropagation();
          otherInp.blur();
          return;
        }
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          const qi = otherInp.closest(".ffa-q-item");
          const btn = qi?.querySelector(".ffa-q-primary-btn");
          if (btn && !btn.disabled) btn.click();
        }
      });
      el.addEventListener("click", async (e) => {
        const collapseBtn = e.target.closest(".ffa-dock-collapse-btn, #ffa-dock-collapse-btn");
        if (collapseBtn) {
          state.pendingQuestionCollapsed = true;
          renderPendingQuestionDock(state.lastPendingDock);
          return;
        }
        const expandBtn = e.target.closest("#ffa-dock-expand-btn, .ffa-q-dock-collapsed");
        if (expandBtn) {
          state.pendingQuestionCollapsed = false;
          renderPendingQuestionDock(state.lastPendingDock);
          return;
        }
        const prevBtn = e.target.closest(".ffa-q-prev-btn");
        if (prevBtn && !prevBtn.disabled) {
          const card = prevBtn.closest(".ffa-q-card");
          const curStep = Number(card?.dataset.activeStep || 0);
          setQuestionCardStep(card, curStep - 1);
          return;
        }
        const nextBtn = e.target.closest(".ffa-q-next-btn");
        if (nextBtn && !nextBtn.disabled) {
          const card = nextBtn.closest(".ffa-q-card");
          const curStep = Number(card?.dataset.activeStep || 0);
          setQuestionCardStep(card, curStep + 1);
          return;
        }
        const qOpt = e.target.closest(".ffa-q-opt");
        if (qOpt && !qOpt.disabled) {
          const card = qOpt.closest(".ffa-q-card");
          const qItem = qOpt.closest(".ffa-q-item");
          if (!card || !qItem || card.classList.contains("is-answered")) return;
          const isMulti = qItem.dataset.multi === "1";
          if (qOpt.dataset.isOther === "1") {
            const inp = qOpt.querySelector(".ffa-q-other-input");
            if (!isMulti) {
              qItem.querySelectorAll(".ffa-q-opt.selected").forEach((opt) => {
                if (opt !== qOpt) opt.classList.remove("selected");
              });
              qOpt.classList.add("selected");
            } else if (e.target.closest(".ffa-q-other-input")) {
              qOpt.classList.add("selected");
            } else {
              qOpt.classList.toggle("selected");
            }
            if (qOpt.classList.contains("selected") && !e.target.closest(".ffa-q-other-input")) {
              inp?.focus();
            }
          } else if (isMulti) {
            qOpt.classList.toggle("selected");
          } else {
            qItem.querySelectorAll(".ffa-q-opt.selected").forEach((opt) => opt.classList.remove("selected"));
            qOpt.classList.add("selected");
          }
          if (isQuestionItemAnswered(qItem) && qItem.dataset.skipped === "1") {
            delete qItem.dataset.skipped;
          }
          updateQuestionCardSubmitState(card);
          return;
        }
        const qDismiss = e.target.closest(".ffa-q-dismiss-btn");
        if (qDismiss && !qDismiss.disabled) {
          await dismissQuestionCard(qDismiss);
          return;
        }
        const qSkip = e.target.closest(".ffa-q-skip-btn");
        if (qSkip && !qSkip.disabled) {
          const card = qSkip.closest(".ffa-q-card");
          const qItem = qSkip.closest(".ffa-q-item");
          const qItems = card ? Array.from(card.querySelectorAll(".ffa-q-item")) : [];
          if (!card || !qItem || qItems.length === 0) return;
          qItem.dataset.skipped = "1";
          qItem.querySelectorAll(".ffa-q-opt.selected").forEach((opt) => opt.classList.remove("selected"));
          const otherInp = qItem.querySelector(".ffa-q-other-input");
          if (otherInp) otherInp.value = "";
          updateQuestionCardSubmitState(card);

          if (qItems.length === 1) {
            await submitQuestionCard(card, qSkip);
            return;
          }
          const curStep = qItems.indexOf(qItem);
          let nextStep = qItems.findIndex((item, i) => i > curStep && !isQuestionItemResolved(item));
          if (nextStep === -1) {
            nextStep = qItems.findIndex((item) => !isQuestionItemResolved(item));
          }
          if (nextStep !== -1) {
            setQuestionCardStep(card, nextStep);
            return;
          }
          await submitQuestionCard(card, qSkip);
          return;
        }
        const qPrimary = e.target.closest(".ffa-q-primary-btn, .ffa-q-submit-btn");
        if (qPrimary && !qPrimary.disabled) {
          const card = qPrimary.closest(".ffa-q-card");
          if (!card) return;
          if (qPrimary.dataset.action === "next") {
            const qItems = Array.from(card.querySelectorAll(".ffa-q-item"));
            const curStep = Number(card.dataset.activeStep || 0);
            let targetStep = qItems.findIndex((item, i) => i > curStep && !isQuestionItemResolved(item));
            if (targetStep === -1) {
              targetStep = qItems.findIndex((item) => !isQuestionItemResolved(item));
            }
            if (targetStep === -1) {
              targetStep = Math.min(qItems.length - 1, curStep + 1);
            }
            setQuestionCardStep(card, targetStep);
            return;
          }
          await submitQuestionCard(card, qPrimary);
        }
      });
    };

    const dockEl = container.querySelector("#wb-pending-question-dock");
    bindQuestionInteractionContainer(dockEl);

    const timelineEl = container.querySelector("#chat-timeline");
    bindQuestionInteractionContainer(timelineEl);
    timelineEl.addEventListener("wheel", cancelPendingScroll, { passive: true });
    timelineEl.addEventListener("pointerdown", cancelPendingScroll, { passive: true });
    timelineEl.addEventListener("touchstart", cancelPendingScroll, { passive: true });
    timelineEl.addEventListener("click", async (e) => {
      const loadOlderBtn = e.target.closest(".ag-load-older-btn");
      const loadAllBtn = e.target.closest(".ag-load-all-btn");
      if (loadOlderBtn || loadAllBtn) {
        const mode = (loadOlderBtn || loadAllBtn).dataset.loadOlder || (loadOlderBtn || loadAllBtn).dataset.loadAll;
        const prevH = timelineEl.scrollHeight;
        const prevTop = timelineEl.scrollTop;
        cancelPendingScroll();
        if (mode === "room") {
          state.roomVisibleLimit = loadAllBtn ? Infinity : (Number.isFinite(state.roomVisibleLimit) ? state.roomVisibleLimit + 40 : Infinity);
        } else {
          state.chatVisibleLimit = loadAllBtn ? Infinity : (Number.isFinite(state.chatVisibleLimit) ? state.chatVisibleLimit + 40 : Infinity);
        }
        renderTimeline(false);
        cancelPendingScroll();
        timelineEl.scrollTop = prevTop + (timelineEl.scrollHeight - prevH);
        return;
      }
      const stopMemberBtn = e.target.closest(".room-stop-member-btn");
      if (stopMemberBtn) {
        const member = stopMemberBtn.dataset.stopMember;
        const roomId = state.selectedRoomId;
        if (!member || !roomId) return;
        stopMemberBtn.disabled = true;
        stopMemberBtn.textContent = "停止中...";
        try {
          await apiFetch(`/api/rooms/${encodeURIComponent(roomId)}/members/${encodeURIComponent(member)}/stop`, {
            method: "POST",
            body: {},
          });
          ctx.toast(`已发送停止信号给 ${member}`, "ok");
        } catch (err) {
          ctx.toast(`停止失败：${err.message}`, "err");
          stopMemberBtn.disabled = false;
          stopMemberBtn.textContent = "停止";
        }
        return;
      }
      const rechooseBtn = e.target.closest(".ffa-q-rechoose-btn");
      if (rechooseBtn) {
        const idx = Number(rechooseBtn.dataset.answerTurnIdx);
        const targetTurn = Number.isInteger(idx) ? state.turns[idx] : null;
        const t = currentThread();
        if (t && targetTurn) openRewindModal(t, targetTurn);
        return;
      }
      const zoomImg = e.target.closest(".chat-zoomable");
      if (zoomImg) {
        openImageLightbox(zoomImg);
        return;
      }
      const rewindBtn = e.target.closest(".rewind-turn-btn");
      if (rewindBtn) {
        const idx = Number(rewindBtn.dataset.turnIdx);
        const turn = Number.isInteger(idx) ? state.turns[idx] : null;
        const t = currentThread();
        if (t && turn) openRewindModal(t, turn);
        return;
      }
      const forkBtn = e.target.closest(".fork-turn-btn");
      if (forkBtn) {
        const idx = Number(forkBtn.dataset.turnIdx);
        const turn = Number.isInteger(idx) ? state.turns[idx] : null;
        const t = currentThread();
        if (t && turn) openForkModal(t, turn);
        return;
      }
      const copyUserBtn = e.target.closest(".copy-user-btn");
      if (copyUserBtn) {
        const userText = copyUserBtn.closest(".ag-user-row")?.querySelector(".msg-user-pre")?.textContent || "";
        if (!userText) return;
        try {
          await navigator.clipboard.writeText(userText);
          const lbl = copyUserBtn.querySelector("span");
          if (lbl) lbl.textContent = "已复制";
          setTimeout(() => { if (lbl) lbl.textContent = "复制"; }, 1400);
        } catch {
          ctx.toast("复制失败，请手动选中复制", "err");
        }
        return;
      }
      const copyReplyBtn = e.target.closest(".copy-reply-btn");
      if (copyReplyBtn) {
        const idx = Number(copyReplyBtn.dataset.turnIdx);
        const turn = Number.isInteger(idx) ? state.turns[idx] : null;
        const replyText = (turn?.outputs || [])
          .filter((o) => o.text && (o.step_type === "PLANNER_RESPONSE" || o.step_type === "ERROR_MESSAGE"))
          .map((o) => o.text)
          .join("\n\n");
        if (!replyText) return;
        try {
          await navigator.clipboard.writeText(replyText);
          const lbl = copyReplyBtn.querySelector("span");
          if (lbl) lbl.textContent = "已复制";
          setTimeout(() => { if (lbl) lbl.textContent = "复制"; }, 1400);
        } catch {
          ctx.toast("复制失败，请手动选中复制", "err");
        }
        return;
      }
      const blockCopyBtn = e.target.closest(".md-block-copy-btn");
      if (blockCopyBtn) {
        e.preventDefault();
        e.stopPropagation();
        const copyText = blockCopyBtn.dataset.copyText ?? "";
        if (!copyText) return;
        try {
          await navigator.clipboard.writeText(copyText);
          const lbl = blockCopyBtn.querySelector("span");
          if (lbl) lbl.textContent = "已复制";
          blockCopyBtn.classList.add("is-copied");
          setTimeout(() => {
            if (lbl) lbl.textContent = "复制";
            blockCopyBtn.classList.remove("is-copied");
          }, 1400);
        } catch {
          ctx.toast("复制失败，请手动选中复制", "err");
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
    const newChatBtn = container.querySelector("#wb-new-chat-btn");
    if (newChatBtn) {
      newChatBtn.classList.toggle("active", Boolean(state.draftChatMode));
    }
    const box = container.querySelector("#wb-thread-list");
    if (!box) return;
    const q = state.filterText.trim().toLowerCase();
    const list = allThreads().filter((t) => {
      if (!q) return true;
      return (
        String(t.title || "").toLowerCase().includes(q) ||
        t.name.toLowerCase().includes(q) ||
        String(t.group || "").toLowerCase().includes(q) ||
        t.conversation_id.toLowerCase().includes(q)
      );
    });

    if (list.length === 0 && state.rooms.length === 0) {
      const emptyHtml = `<div class="muted" style="padding:8px;">${state.registry.error ? esc(state.registry.error) : "未找到对话或线程"}</div>`;
      if (box.__lastHtml === emptyHtml) return;
      box.innerHTML = emptyHtml;
      box.__lastHtml = emptyHtml;
      return;
    }

    const activeChats = list.filter((t) => t.registry === "chat" && !t.archived);
    const archivedChats = list.filter((t) => t.registry === "chat" && t.archived);
    const raThreads = list.filter((t) => t.registry !== "chat");

    const renderThreadRow = (item) => {
      const isChat = item.registry === "chat";
      const active = !state.draftChatMode && !state.selectedRoomId && (state.selectedThreadName ? item.name === state.selectedThreadName : item.conversation_id === state.selectedConvId);
      const rt = (item.conversation_id === state.selectedConvId ? effectiveRuntime() : item.runtime) || {};
      const isBusy = Boolean(rt.active);
      const dotCls = isBusy ? "status-dot busy" : "status-dot idle";
      const hBadge = item.registered ? harnessBadgeHtml(item.active_harness || "agy") : "";
      const leadBadge = item.thread_type === "lead" ? `<span class="badge badge-lead-role" title="项目群总管 (PM + Tech Lead)">Lead</span>` : "";
      const busyTag = isBusy ? `<span class="badge badge-running">${rt.kind === "plan_run" ? "计划中" : "运行"}</span>` : "";
      const displayTitle = item.title || item.name;
      const pinMark = isChat && item.pinned ? `<span class="chat-pin-mark" title="已置顶">★</span>` : "";
      const actionsHtml = isChat
        ? `<div class="chat-item-actions">
            ${!item.archived ? `<button class="chat-action-icon" data-chat-act="pin" data-chat-id="${esc(item.name)}" type="button" title="${item.pinned ? "取消置顶" : "置顶"}">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="${item.pinned ? "currentColor" : "none"}" stroke="currentColor" stroke-width="2"><polygon points="12 2 15.1 8.3 22 9.3 17 14.1 18.2 21 12 17.8 5.8 21 7 14.1 2 9.3 8.9 8.3 12 2"/></svg>
            </button>
            <button class="chat-action-icon" data-chat-act="rename" data-chat-id="${esc(item.name)}" type="button" title="重命名">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>
            </button>` : ""}
            <button class="chat-action-icon" data-chat-act="archive" data-chat-id="${esc(item.name)}" type="button" title="${item.archived ? "恢复" : "归档"}">
              ${item.archived
                ? `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 14 4 9 9 4"/><path d="M20 20v-7a4 4 0 0 0-4-4H4"/></svg>`
                : `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>`}
            </button>
          </div>`
        : "";
      return `
        <div class="list-item ${active ? "active" : ""}" data-conv="${esc(item.conversation_id)}" title="${esc(displayTitle)}${isChat ? "" : ` (${item.conversation_id})`}">
          <div style="min-width:0; flex:1;">
            <div class="row" style="gap:6px; flex-wrap:nowrap;">
              <span class="${dotCls}"></span>
              ${pinMark}
              <span style="font-weight:${active ? 600 : 500}; font-size:13px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(displayTitle)}</span>
              ${leadBadge}
            </div>
          </div>
          <div class="row" style="gap:4px; flex-shrink:0;">
            ${actionsHtml}
            ${busyTag}
            ${hBadge}
          </div>
        </div>
      `;
    };

    let html = "";
    // 1. Ordinary Chats section
    html += `<button class="thread-section-head" data-toggle-section="chats" type="button">
      <span>普通对话 · ${activeChats.length}</span>
      <span class="muted">${state.sectionsCollapsed.chats ? "▸" : "▾"}</span>
    </button>`;
    if (!state.sectionsCollapsed.chats) {
      if (activeChats.length === 0) {
        html += `<div class="muted" style="font-size:11.5px; padding:4px 8px;">暂无普通对话，点击上方「新建对话」开始</div>`;
      } else {
        html += activeChats.map(renderThreadRow).join("");
      }
    }

    const activeRooms = state.rooms.filter((r) => r.status !== "archived");
    const archivedRooms = state.rooms.filter((r) => r.status === "archived");
    const renderRoomRow = (r) => {
      const isSel = state.selectedRoomId === r.room_id;
      const actCnt = Array.isArray(r.active_members) ? r.active_members.length : 0;
      const busy = r.status === "running" || actCnt > 0;
      const tc = r.task_counts || { total: 0, done: 0 };
      const tcText = tc.total > 0 ? `${tc.done}/${tc.total}` : "";
      return `
        <div class="list-item ${isSel ? "active" : ""}" data-room-id="${esc(r.room_id)}" title="${esc(r.title || r.room_id)}">
          <div style="min-width:0; flex:1;">
            <div class="row" style="gap:6px; flex-wrap:nowrap;">
              <span class="${busy ? "status-dot busy" : "status-dot idle"}"></span>
              <span style="font-weight:${isSel ? 600 : 500}; font-size:13px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(r.title || r.room_id)}</span>
            </div>
          </div>
          <div class="row" style="gap:4px; flex-shrink:0;">
            ${tcText ? `<span class="badge badge-unknown mono">${esc(tcText)}</span>` : ""}
            ${roomStatusBadgeHtml(r.status)}
          </div>
        </div>
      `;
    };

    // 1.5 War Rooms section
    html += `<div class="thread-section-row">
      <button class="thread-section-head" data-toggle-section="rooms" type="button" style="flex:1;">
        <span>作战群 (War Rooms) · ${activeRooms.length}</span>
        <span class="muted">${state.sectionsCollapsed.rooms ? "▸" : "▾"}</span>
      </button>
      <button id="wb-new-room-btn" class="chat-group-bb-btn" type="button" title="创建多线程协作作战群">+ 新建</button>
    </div>`;
    if (!state.sectionsCollapsed.rooms) {
      if (activeRooms.length === 0) {
        html += `<div class="muted" style="font-size:11.5px; padding:4px 8px;">暂无活跃作战群，点击右侧「+ 新建」拉群协作</div>`;
      } else {
        html += activeRooms.map(renderRoomRow).join("");
      }
    }
    if (archivedRooms.length > 0) {
      html += `<button class="thread-section-head" data-toggle-section="archived_rooms" type="button" style="margin-top:4px; opacity:0.8;">
        <span>已归档作战群 · ${archivedRooms.length}</span>
        <span class="muted">${state.archivedRoomsExpanded ? "▾" : "▸"}</span>
      </button>`;
      if (state.archivedRoomsExpanded) {
        html += archivedRooms.map(renderRoomRow).join("");
      }
    }

    // 2. Project Threads section
    if (raThreads.length > 0) {
      html += `<button class="thread-section-head" data-toggle-section="ra" type="button" style="margin-top:6px;">
        <span>项目线程 · ${raThreads.length}</span>
        <span class="muted">${state.sectionsCollapsed.ra ? "▸" : "▾"}</span>
      </button>`;
      if (!state.sectionsCollapsed.ra) {
        const groups = new Map();
        for (const item of raThreads) {
          const gName = item.group || (item.thread_type === "admin" ? "管理专员" : (item.thread_type === "lead" ? "全局 Lead" : "未分组"));
          if (!groups.has(gName)) groups.set(gName, []);
          groups.get(gName).push(item);
        }
        const orderedGroups = Array.from(groups.entries()).sort(([a], [b]) => {
          const rank = (k) => (k === "管理专员" ? 0 : (k === "全局 Lead" ? 1 : (k === "未分组" ? 9 : 2)));
          return rank(a) - rank(b);
        });
        for (const [gName, items] of orderedGroups) {
          items.sort((a, b) => {
            const al = ["lead", "build_main"].includes(a.thread_type) ? 0 : 1;
            const bl = ["lead", "build_main"].includes(b.thread_type) ? 0 : 1;
            return al - bl;
          });
          const canBb = items.some((item) => item.registry === "ra") && gName !== "管理专员" && gName !== "全局 Lead" && gName !== "未分组";
          html += `<div class="thread-group-label row" style="justify-content:space-between;">
            <span>${esc(gName)} · ${items.length}</span>
            ${canBb ? `<button class="chat-group-bb-btn" data-open-blackboard="${esc(gName)}" type="button" title="查看 ${esc(gName)} 项目群黑板">黑板</button>` : ""}
          </div>`;
          html += items.map(renderThreadRow).join("");
        }
      }
    }

    // 3. Archived General Chats section
    if (archivedChats.length > 0) {
      html += `<button class="thread-section-head" data-toggle-section="archived" type="button" style="margin-top:8px; opacity:0.8;">
        <span>已归档对话 · ${archivedChats.length}</span>
        <span class="muted">${state.archivedExpanded ? "▾" : "▸"}</span>
      </button>`;
      if (state.archivedExpanded) {
        html += archivedChats.map(renderThreadRow).join("");
      }
    }

    if (box.__lastHtml === html) {
      return;
    }
    box.innerHTML = html;
    box.__lastHtml = html;
    box.querySelectorAll("[data-toggle-section]").forEach((btn) => {
      btn.onclick = () => {
        const sec = btn.dataset.toggleSection;
        if (sec === "archived") {
          state.archivedExpanded = !state.archivedExpanded;
        } else if (sec === "archived_rooms") {
          state.archivedRoomsExpanded = !state.archivedRoomsExpanded;
        } else if (sec === "chats" || sec === "ra" || sec === "rooms") {
          state.sectionsCollapsed[sec] = !state.sectionsCollapsed[sec];
        }
        renderSidebar();
      };
    });
    const newRoomBtn = box.querySelector("#wb-new-room-btn");
    if (newRoomBtn) {
      newRoomBtn.onclick = (e) => {
        e.stopPropagation();
        openCreateRoomModal({
          threads: allThreads().filter((t) => t.registry !== "build"),
          getHarnessPrefs: currentHarnessPrefs,
          onCreated: async (room) => {
            await loadRooms();
            if (room?.room_id) await selectRoom(room.room_id);
          },
          toast: (m, k) => ctx.toast(m, k),
        });
      };
    }
    box.querySelectorAll("[data-open-blackboard]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        openBlackboardModal({ group: btn.dataset.openBlackboard, toast: (m, k) => ctx.toast(m, k) });
      };
    });
    box.querySelectorAll("[data-room-id]").forEach((el) => {
      el.onclick = () => selectRoom(el.dataset.roomId).catch((err) => ctx.toast(err.message, "err"));
    });
    box.querySelectorAll("[data-chat-act]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const act = btn.dataset.chatAct;
        const chatId = btn.dataset.chatId;
        const chat = allThreads().find((x) => x.name === chatId);
        if (!chat) return;
        if (act === "pin") togglePinChat(chat).catch((err) => ctx.toast(err.message, "err"));
        else if (act === "rename") renameChat(chat).catch((err) => ctx.toast(err.message, "err"));
        else if (act === "archive") toggleArchiveChat(chat).catch((err) => ctx.toast(err.message, "err"));
      };
    });
    box.querySelectorAll("[data-conv]").forEach((el) => {
      el.onclick = () => selectConversation(el.dataset.conv).catch((err) => ctx.toast(err.message, "err"));
    });
  }

  function renderSkillsWidgetHtml({ readOnly = false } = {}) {
    const items = Array.isArray(state.skills) ? state.skills : [];
    const ruleItems = Array.isArray(state.rules) ? state.rules : [];
    const totalCount = items.length;
    const enabledCount = items.filter((s) => s.enabled !== false).length;
    const countText = enabledCount === totalCount ? `${totalCount}` : `${enabledCount}/${totalCount}`;
    const wsSkills = items.filter((s) => s.scope === "workspace");
    const globalSkills = items.filter((s) => s.scope !== "workspace");
    const wsRules = ruleItems.filter((r) => r.scope === "workspace");
    const globalRules = ruleItems.filter((r) => r.scope !== "workspace");
    const activeTab = state.skillsTab === "rules" ? "rules" : "skills";

    const renderGroup = (title, list) => {
      if (!list.length) return "";
      return `
        <div class="wb-skills-section">
          <div class="wb-skills-section-title">${esc(title)} · ${list.length}</div>
          ${list
            .map((sk) => {
              const isEnabled = sk.enabled !== false;
              const cmd = sk.command || `/${sk.name}`;
              const invLabel = sk.invocation === "explicit" ? "仅显式" : "自动";
              return `
                <div class="wb-skill-row ${isEnabled ? "" : "is-disabled"}">
                  <label class="wb-skill-toggle" title="${readOnly ? "发送首条消息创建会话后可按会话开关" : (isEnabled ? "点击在本会话禁用" : "点击在本会话启用")}">
                    <input type="checkbox" data-skill-toggle="${esc(sk.name)}" ${isEnabled ? "checked" : ""} ${readOnly || state.skillsBusy ? "disabled" : ""} />
                  </label>
                  <div class="wb-skill-main" title="${esc(sk.source_path || "")}">
                    <div class="wb-skill-top">
                      <code class="mono wb-skill-name">${esc(cmd)}</code>
                      <span class="wb-skill-inv-pill">${esc(invLabel)}</span>
                    </div>
                    <div class="wb-skill-desc">${esc(sk.description || "")}</div>
                  </div>
                  <button class="btn btn-sm btn-ghost wb-skill-insert" data-skill-insert="${esc(cmd)}" type="button" ${isEnabled ? "" : "disabled"} title="在输入框插入或叠加 ${esc(cmd)}">插入</button>
                </div>
              `;
            })
            .join("")}
        </div>
      `;
    };

    const renderRulesGroup = (title, list) => {
      if (!list.length) return "";
      return `
        <div class="wb-skills-section">
          <div class="wb-skills-section-title">${esc(title)} · ${list.length}</div>
          ${list
            .map((r) => `
              <div class="wb-skill-row wb-rule-row" title="${esc(r.source_path || "")}">
                <div class="wb-skill-main">
                  <div class="wb-skill-top">
                    <code class="mono wb-skill-name">${esc(r.name || "")}</code>
                    <span class="wb-skill-inv-pill">always_on</span>
                  </div>
                  ${r.title && r.title !== r.name ? `<div style="font-size:12px; font-weight:500; color:var(--text-secondary);">${esc(r.title)}</div>` : ""}
                  <div class="wb-skill-desc">${esc(r.description || "")}</div>
                </div>
              </div>
            `)
            .join("")}
        </div>
      `;
    };

    const rootDirDisplay = activeTab === "rules" ? state.rulesGlobalDir : state.skillsGlobalDir;
    const popoverBodyHtml = activeTab === "rules"
      ? `
          ${renderRulesGroup("工作区规则", wsRules)}
          ${renderRulesGroup("全局规则", globalRules)}
          ${ruleItems.length === 0 ? `<div class="muted" style="padding:12px; text-align:center; font-size:12px;">当前作用域暂无生效常驻规则</div>` : ""}
        `
      : `
          ${renderGroup("工作区技能", wsSkills)}
          ${renderGroup("全局技能", globalSkills)}
          ${totalCount === 0 ? `<div class="muted" style="padding:12px; text-align:center; font-size:12px;">当前作用域暂无可用 SKILL.md</div>` : ""}
        `;

    const popoverHtml = state.skillsOpen
      ? `
        <div id="wb-skills-popover" class="wb-skills-popover" role="dialog" aria-label="跨 Harness 技能与规则">
          <div class="wb-skills-head">
            <div class="wb-skills-tabs" role="tablist">
              <button class="wb-skills-tab ${activeTab === "skills" ? "active" : ""}" data-skills-tab="skills" type="button" role="tab" aria-selected="${activeTab === "skills" ? "true" : "false"}">技能 (${enabledCount}/${totalCount})</button>
              <button class="wb-skills-tab ${activeTab === "rules" ? "active" : ""}" data-skills-tab="rules" type="button" role="tab" aria-selected="${activeTab === "rules" ? "true" : "false"}">生效规则 (${ruleItems.length})</button>
            </div>
            ${rootDirDisplay ? `<div class="muted mono wb-skills-root" title="${esc(rootDirDisplay)}">全局：${esc(rootDirDisplay)}</div>` : ""}
          </div>
          <div class="wb-skills-list">
            ${popoverBodyHtml}
          </div>
        </div>
      `
      : "";

    return `
      <div class="wb-skills-wrap">
        <button id="wb-skills-btn" class="btn btn-sm btn-ghost ${state.skillsOpen ? "active" : ""}" type="button" aria-expanded="${state.skillsOpen ? "true" : "false"}" title="查看与开关当前会话跨 Harness 技能及生效规则">
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" style="margin-right:4px; vertical-align:-2px;"><path d="M12 2l1.8 4.2L18 8l-4.2 1.8L12 14l-1.8-4.2L6 8l4.2-1.8z"/><path d="M5 16l.9 2.1L8 19l-2.1.9L5 22l-.9-2.1L2 19l2.1-.9z" opacity="0.7"/></svg>
          <span>Skills (${esc(countText)})</span>
        </button>
        ${popoverHtml}
      </div>
    `;
  }

  function bindSkillsWidgetEvents(hdr) {
    const btn = hdr.querySelector("#wb-skills-btn");
    if (btn) {
      btn.onclick = (e) => {
        e.stopPropagation();
        state.skillsOpen = !state.skillsOpen;
        renderHeader();
      };
    }
    const pop = hdr.querySelector("#wb-skills-popover");
    if (pop) {
      pop.onclick = (e) => e.stopPropagation();
    }
    hdr.querySelectorAll("[data-skills-tab]").forEach((tabBtn) => {
      tabBtn.onclick = (e) => {
        e.stopPropagation();
        const nextTab = tabBtn.dataset.skillsTab === "rules" ? "rules" : "skills";
        if (state.skillsTab !== nextTab) {
          state.skillsTab = nextTab;
          renderHeader();
        }
      };
    });
    hdr.querySelectorAll("[data-skill-toggle]").forEach((cb) => {
      cb.onchange = (e) => {
        e.stopPropagation();
        const name = cb.dataset.skillToggle;
        if (!name) return;
        toggleSessionSkill(name, cb.checked).catch((err) => ctx.toast(err.message, "err"));
      };
    });
    hdr.querySelectorAll("[data-skill-insert]").forEach((insBtn) => {
      insBtn.onclick = (e) => {
        e.stopPropagation();
        const cmd = insBtn.dataset.skillInsert;
        if (!cmd) return;
        const skillSet = new Set(
          (state.skills || []).map((s) => String(s.command || `/${s.name}`).toLowerCase())
        );
        let cur = String(state.draft || "").trimStart();
        const leadingTokens = [];
        while (leadingTokens.length < 4) {
          const mm = cur.match(/^(\/[A-Za-z0-9_.-]+)(?=\s|$)\s*/);
          if (!mm || !skillSet.has(mm[1].toLowerCase())) break;
          leadingTokens.push(mm[1]);
          cur = cur.slice(mm[0].length);
        }
        if (!leadingTokens.some((tok) => tok.toLowerCase() === cmd.toLowerCase())) {
          if (leadingTokens.length < 4) {
            leadingTokens.push(cmd);
          } else {
            leadingTokens[leadingTokens.length - 1] = cmd;
          }
        }
        const prefix = leadingTokens.join(" ");
        state.draft = cur ? `${prefix} ${cur}` : `${prefix} `;
        state.skillsOpen = false;
        state.paletteOpen = false;
        state.palettePrefix = "";
        saveDraftForCurrent();
        const ta = container.querySelector("#chat-input");
        if (ta) {
          ta.value = state.draft;
          autoResizeComposer();
          ta.focus();
          ta.setSelectionRange(ta.value.length, ta.value.length);
        }
        renderSlashPalette();
        renderHeader();
      };
    });
  }

  function toggleSidebar() {
    state.sidebarCollapsed = !state.sidebarCollapsed;
    saveUiPrefs();
    container.querySelector("#workbench-layout")?.classList.toggle("sidebar-collapsed", state.sidebarCollapsed);
    ctx.onSidebarStateChange?.(state.sidebarCollapsed);
    renderHeader();
  }

  function toggleAgentPanel() {
    state.agentPanelOpen = !state.agentPanelOpen;
    saveUiPrefs();
    renderHeader();
  }

  const renderRoomAgentPanel = createRoomAgentPanel();

  function renderAgentPanel() {
    const panel = container.querySelector("#wb-agent-panel");
    if (!panel) return;
    panel.classList.toggle("is-open", Boolean(state.agentPanelOpen));
    if (!state.agentPanelOpen) return;

    const room = state.roomBundle?.room;
    if (!room) {
      delete panel.dataset.agentRoom;
      delete panel.dataset.agentSignature;
      const thread = currentThread();
      panel.innerHTML = `<header class="wb-agent-panel-header"><div><strong>会话信息</strong><div class="muted">当前独立线程</div></div><button class="icon-btn" type="button" data-close-agent-panel aria-label="关闭">×</button></header><div class="wb-agent-panel-body"><div class="tool-card"><strong>${esc(thread?.name || state.selectedConvId || "新会话")}</strong><p class="muted">${esc(thread?.cwd || state.draftChatCwd || "尚未选择工作目录")}</p><div>Harness：${esc(activeHarness())}</div></div></div>`;
      panel.querySelector("[data-close-agent-panel]").onclick = toggleAgentPanel;
      return;
    }

    renderRoomAgentPanel(panel, {
      room, spec: state.roomBundle.spec, harnesses: availableHarnesses(), onClose: toggleAgentPanel,
      async onSave(payload) {
        try {
          const response = await apiFetch(`/api/rooms/${encodeURIComponent(room.room_id)}/agents`, { method: "PATCH", body: payload });
          if (state.roomBundle?.room?.room_id === room.room_id) {
            state.roomBundle.room = { ...state.roomBundle.room, ...response.room };
            renderHeader();
            renderComposerControls();
          }
          state.rooms = state.rooms.map((item) => item.room_id === room.room_id ? { ...item, ...response.room } : item);
          ctx.toast(payload.role ? `已更新全部 ${payload.role === "lead" ? "Lead" : "Owner"} 线程` : `已更新 ${payload.member}`, "ok");
          return true;
        } catch (error) {
          ctx.toast(error.message, "err");
          return false;
        }
      },
    });
  }

  function stepSidebarSelection(delta) {
    const listBox = container.querySelector("#wb-thread-list");
    if (!listBox) return;
    const items = Array.from(listBox.querySelectorAll(".list-item[data-room-id], .list-item[data-conv]"));
    if (items.length === 0) return;
    let idx = items.findIndex((el) => el.classList.contains("active"));
    if (idx < 0) {
      idx = delta > 0 ? 0 : items.length - 1;
    } else {
      idx = (idx + delta + items.length) % items.length;
    }
    const target = items[idx];
    if (!target) return;
    target.scrollIntoView({ block: "nearest" });
    if (target.dataset.roomId) {
      selectRoom(target.dataset.roomId).catch((err) => ctx.toast(err.message, "err"));
    } else if (target.dataset.conv) {
      selectConversation(target.dataset.conv).catch((err) => ctx.toast(err.message, "err"));
    }
  }

  function getActivePendingQuestionCard() {
    const dock = container.querySelector("#wb-pending-question-dock");
    if (!dock || dock.classList.contains("hidden") || state.pendingQuestionCollapsed) return null;
    const card = dock.querySelector(".ffa-q-card:not(.is-answered)");
    if (!card) return null;
    const qItems = Array.from(card.querySelectorAll(".ffa-q-item"));
    if (qItems.length === 0) return null;
    const curStep = Math.max(0, Math.min(qItems.length - 1, Number(card.dataset.activeStep || 0)));
    const qItem = card.querySelector(".ffa-q-item.is-active") || qItems[curStep] || qItems[0];
    if (!qItem) return null;
    const opts = Array.from(qItem.querySelectorAll(".ffa-q-opt"));
    const isMulti = qItem.dataset.multi === "1";
    return { card, qItem, opts, isMulti, qItems, curStep };
  }

  function renderHeader() {
    const hdr = container.querySelector("#chat-header");
    if (!hdr) return;
    renderAgentPanel();
    container.querySelector(".chat-main")?.classList.toggle("is-room-view", Boolean(state.selectedRoomId && !state.draftChatMode));
    const agentPanelButton = `<button id="wb-toggle-agent-panel" class="icon-btn ${state.agentPanelOpen ? "active" : ""}" type="button" title="${state.agentPanelOpen ? "关闭" : "打开"}会话信息面板" aria-label="切换会话信息面板">☷</button>`;
    const toggleBtnHtml = `
      ${agentPanelButton}
      <button id="wb-toggle-sidebar" class="icon-btn" type="button" title="${state.sidebarCollapsed ? "展开侧边栏 (Ctrl+B)" : "收起侧边栏 (Ctrl+B)"}" aria-label="切换线程侧边栏">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18"/></svg>
      </button>
    `;
    const bindToggleSidebar = () => {
      hdr.querySelector("#wb-toggle-sidebar").onclick = () => {
        toggleSidebar();
      };
      hdr.querySelector("#wb-toggle-agent-panel").onclick = toggleAgentPanel;
    };

    if (state.selectedRoomId && state.roomBundle?.room) {
      const r = state.roomBundle.room;
      const s = state.roomBundle.spec;
      const roomMonitorPill = renderMonitorPillHtml({ roomId: r.room_id, id: "wb-room-monitors-btn" });
      const nextRoomHdrHtml = renderRoomHeaderHtml(r, s, toggleBtnHtml, roomMonitorPill);
      if (hdr.__lastHtml === nextRoomHdrHtml) return;
      hdr.innerHTML = nextRoomHdrHtml;
      hdr.__lastHtml = nextRoomHdrHtml;
      hdr.querySelector("#wb-toggle-agent-panel").onclick = toggleAgentPanel;
      bindRoomHeaderEvents(hdr, {
        onToggleSidebar: () => {
          toggleSidebar();
        },
        onOpenMonitors: () => {
          const curRoom = state.roomBundle?.room || r;
          const allMembers = Array.from(
            new Set([curRoom.lead, ...(curRoom.co_leads || []), ...(curRoom.members || [])].filter(Boolean))
          );
          openMonitorsDrawer({
            roomId: curRoom.room_id,
            title: curRoom.title || curRoom.room_id,
            members: allMembers,
            defaultMember: curRoom.lead || allMembers[0] || "",
            toast: (m, k) => ctx.toast(m, k),
          });
        },
        onToggleClarify: async (enabled) => {
          try {
            const curRoom = state.roomBundle?.room || r;
            const res = await apiFetch(`/api/rooms/${encodeURIComponent(curRoom.room_id)}`, {
              method: "PATCH",
              body: { allow_peer_clarify: enabled },
            });
            state.roomBundle.room = res.room;
            renderHeader();
          } catch (err) {
            ctx.toast(err.message, "err");
          }
        },
        onOpenBlackboard: () => {
          const curRoom = state.roomBundle?.room || r;
          if (curRoom.group) openBlackboardModal({ group: curRoom.group, toast: (m, k) => ctx.toast(m, k) });
        },
        onOpenSettings: () => {
          openRoomSettingsModal({
            room: state.roomBundle?.room || r,
            threads: allThreads(),
            onSaved: async (updatedRoom) => {
              state.roomBundle.room = updatedRoom;
              await loadRooms();
              renderHeader();
              renderTimeline(false);
              renderComposerControls();
            },
            toast: (m, k) => ctx.toast(m, k),
          });
        },
        onOpenSpec: () => {
          openSpecEditorModal({
            room: state.roomBundle?.room || r,
            spec: state.roomBundle?.spec,
            getHarnessPrefs: currentHarnessPrefs,
            onSaved: (newSpec) => {
              state.roomBundle.spec = newSpec;
              renderTimeline(false);
            },
            toast: (m, k) => ctx.toast(m, k),
          });
        },
        onPause: async () => {
          try {
            const curRoom = state.roomBundle?.room || r;
            const res = await apiFetch(`/api/rooms/${encodeURIComponent(curRoom.room_id)}/pause`, { method: "POST", body: {} });
            state.roomBundle.room = res.room;
            renderHeader();
            renderComposerControls();
          } catch (err) {
            ctx.toast(err.message, "err");
          }
        },
        onResume: async () => {
          try {
            const curRoom = state.roomBundle?.room || r;
            await apiFetch(`/api/rooms/${encodeURIComponent(curRoom.room_id)}/resume`, {
              method: "POST",
              body: { ...currentHarnessPrefs() },
            });
          } catch (err) {
            ctx.toast(err.message, "err");
          }
        },
        onSync: () => {
          const curRoom = state.roomBundle?.room || r;
          openSyncRoomModal({
            room: curRoom,
            onSynced: async (res) => {
              if (res?.room && state.roomBundle) state.roomBundle.room = res.room;
              await loadRooms();
              if (state.selectedRoomId === curRoom.room_id) {
                try {
                  state.roomBundle = await apiFetch(`/api/rooms/${encodeURIComponent(curRoom.room_id)}`);
                } catch {}
              }
              renderHeader();
              renderTimeline(false);
              renderComposerControls();
            },
            toast: (m, k) => ctx.toast(m, k),
          });
        },
        onArchive: () => {
          const curRoom = state.roomBundle?.room || r;
          openArchiveRoomModal({
            room: curRoom,
            onArchived: async (res) => {
              if (res?.room) state.roomBundle.room = res.room;
              await loadRooms();
              renderHeader();
              renderTimeline(false);
              renderComposerControls();
            },
            toast: (m, k) => ctx.toast(m, k),
          });
        },
        onDelete: () => deleteRoomWithConfirm(state.roomBundle?.room || r),
      });
      return;
    }

    if (state.draftChatMode) {
      const nextDraftHdrHtml = `
        <div class="row" style="gap:8px; min-width:0; flex:1; flex-wrap:nowrap;">
          ${toggleBtnHtml}
          <h2 style="white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">新对话</h2>
          <span class="badge badge-unknown">草稿</span>
          ${harnessBadgeHtml(state.draftChatHarness || "agy")}
        </div>
        <div class="row" style="gap:6px;">
          <span class="muted" style="font-size:12px;">发送首条消息时自动创建会话与共享账本</span>
          ${renderSkillsWidgetHtml({ readOnly: true })}
        </div>
      `;
      if (hdr.__lastHtml === nextDraftHdrHtml) return;
      hdr.innerHTML = nextDraftHdrHtml;
      hdr.__lastHtml = nextDraftHdrHtml;
      bindToggleSidebar();
      bindSkillsWidgetEvents(hdr);
      return;
    }

    const t = currentThread();
    if (!t) {
      const nextEmptyHdrHtml = `<div class="row" style="gap:8px;">${toggleBtnHtml}<span class="muted">请从左侧选择对话或点击「新建对话」</span></div>`;
      if (hdr.__lastHtml === nextEmptyHdrHtml) return;
      hdr.innerHTML = nextEmptyHdrHtml;
      hdr.__lastHtml = nextEmptyHdrHtml;
      bindToggleSidebar();
      return;
    }
    const isChat = t.registry === "chat";
    const rt = effectiveRuntime();
    let rtPill = "";
    if (rt.active) {
      rtPill = `<span class="badge badge-running"><span class="status-dot busy" style="margin-right:5px;"></span>执行中</span>`;
    }

    const curH = t.active_harness || "agy";
    const lazyNote = curH === "agy" && t.pending_delta_from_seq != null
      ? `<span class="badge badge-paused" title="切回 AGY 后的跨平台历史将在下轮发送时自动带入">待惰性同步</span>`
      : "";
    const cwdChip = (isChat || t.registry === "build") && t.custom_cwd && t.cwd
      ? `<span class="badge badge-unknown mono" title="${esc(t.cwd)}" style="max-width:200px; overflow:hidden; text-overflow:ellipsis;">${esc(t.cwd)}</span>`
      : "";

    const nextThreadHdrHtml = `
      <div class="row" style="gap:8px; min-width:0; flex:1; flex-wrap:nowrap;">
        ${toggleBtnHtml}
        <h2 style="white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${esc(t.title || t.name)}</h2>
        ${t.group ? `<span class="badge badge-unknown">${esc(t.group)}</span>` : ""}
        ${cwdChip}
        ${harnessBadgeHtml(curH)}
        ${lazyNote}
        ${rtPill}
      </div>
      <div class="row" style="gap:6px; flex-wrap:wrap;">
        ${t.build ? '<button id="wb-open-build" class="btn btn-sm btn-ghost" type="button">打开 Build</button>' : ""}
        ${t.build_status && t.build_status !== "active" ? '<span class="badge">任务已结束 · 历史只读</span>' : ""}
        ${isChat ? `
          <button id="wb-chat-pin" class="btn btn-sm btn-ghost" type="button">${t.pinned ? "取消置顶" : "置顶"}</button>
          <button id="wb-chat-rename" class="btn btn-sm btn-ghost" type="button">重命名</button>
          <button id="wb-chat-archive" class="btn btn-sm btn-ghost" type="button">${t.archived ? "恢复" : "归档"}</button>
        ` : ""}
        ${renderSkillsWidgetHtml({ readOnly: false })}
        ${renderMonitorPillHtml({ chatId: t.name || t.conversation_id, convId: t.conversation_id, id: "wb-chat-monitors-btn" })}
        ${typeof window !== "undefined" && window.ffaDesktop?.isDesktop && t.cwd ? `
          <button id="wb-open-explorer" class="btn btn-sm btn-ghost" type="button" title="在 Windows 资源管理器中打开工作目录">目录</button>
          <button id="wb-open-vscode" class="btn btn-sm btn-ghost" type="button" title="在 VS Code (WSL) 中打开工作目录">VS Code</button>
        ` : ""}
        <button id="wb-copy-tui" class="btn btn-sm btn-ghost" type="button" title="${esc(t.conversation_id)} · 复制 TUI 命令">复制 TUI</button>
        <button id="wb-reload-turns" class="icon-btn" type="button" title="刷新历史对话" aria-label="刷新历史对话">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg>
        </button>
      </div>
    `;
    if (hdr.__lastHtml === nextThreadHdrHtml) {
      return;
    }
    hdr.innerHTML = nextThreadHdrHtml;
    hdr.__lastHtml = nextThreadHdrHtml;

    bindToggleSidebar();
    hdr.querySelector("#wb-open-build")?.addEventListener("click", () => ctx.openBuildProject(t.build.project_id).catch((e) => ctx.toast(e.message, "err")));
    hdr.querySelector("#wb-chat-pin")?.addEventListener("click", () => togglePinChat(currentThread() || t).catch((e) => ctx.toast(e.message, "err")));
    hdr.querySelector("#wb-chat-rename")?.addEventListener("click", () => renameChat(currentThread() || t).catch((e) => ctx.toast(e.message, "err")));
    hdr.querySelector("#wb-chat-archive")?.addEventListener("click", () => toggleArchiveChat(currentThread() || t).catch((e) => ctx.toast(e.message, "err")));
    hdr.querySelector("#wb-copy-tui").onclick = copyTuiCommand;
    hdr.querySelector("#wb-open-explorer")?.addEventListener("click", () => {
      const cur = currentThread() || t;
      if (cur?.cwd) window.ffaDesktop?.openInExplorer?.(cur.cwd).catch((e) => ctx.toast(e.message, "err"));
    });
    hdr.querySelector("#wb-open-vscode")?.addEventListener("click", () => {
      const cur = currentThread() || t;
      if (cur?.cwd) window.ffaDesktop?.openInVsCode?.(cur.cwd).catch((e) => ctx.toast(e.message, "err"));
    });
    hdr.querySelector("#wb-chat-monitors-btn")?.addEventListener("click", () => {
      const cur = currentThread() || t;
      openMonitorsDrawer({
        chatId: cur.name || cur.conversation_id,
        convId: cur.conversation_id,
        title: cur.title || cur.name || cur.conversation_id,
        toast: (m, k) => ctx.toast(m, k),
      });
    });
    bindSkillsWidgetEvents(hdr);
    hdr.querySelector("#wb-reload-turns").onclick = () => {
      const cur = currentThread() || t;
      loadTurnsAndSlash(cur.conversation_id).catch((e) => ctx.toast(e.message, "err"));
    };
  }

  function renderPendingQuestionDock(pending) {
    const dock = container.querySelector("#wb-pending-question-dock");
    if (!dock) return;
    const rt = effectiveRuntime();
    const mergedQuestions = (pending?.questionSets || []).flatMap((s) =>
      Array.isArray(s?.questions) ? s.questions : []
    );
    const chatDismissKey = !state.selectedRoomId && state.selectedConvId && pending
      ? `${state.selectedConvId}:${pending.turnIdx ?? 0}`
      : "";
    if (
      !pending ||
      mergedQuestions.length === 0 ||
      state.draftChatMode ||
      rt.active ||
      (chatDismissKey && state.dismissedChatQuestionKeys.has(chatDismissKey))
    ) {
      dock.classList.add("hidden");
      delete dock.dataset.dockKey;
      dock.innerHTML = "";
      return;
    }
    const dockKey = JSON.stringify({
      room: state.selectedRoomId || "",
      conv: state.selectedConvId || "",
      qid: pending.questionId || "",
      turn: pending.turnIdx ?? 0,
      collapsed: Boolean(state.pendingQuestionCollapsed),
      qs: mergedQuestions.map((q) => q.question),
    });
    dock.classList.remove("hidden");
    if (state.pendingQuestionCollapsed) {
      if (dock.dataset.dockKey === dockKey && dock.querySelector(".ffa-q-dock-collapsed")) return;
      dock.dataset.dockKey = dockKey;
      const countBadge = mergedQuestions.length > 1
        ? `<span class="ffa-q-collapsed-count">（${mergedQuestions.length} 题）</span>`
        : "";
      dock.innerHTML = `
        <div class="ffa-q-dock-collapsed">
          <div class="ffa-q-collapsed-left">
            <span class="ffa-q-qicon" aria-hidden="true">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
                <circle cx="12" cy="12" r="9.5"/>
                <path d="M9.4 9.3a2.7 2.7 0 0 1 5.1.9c0 1.7-2.5 2.3-2.5 3.6"/>
                <circle cx="12" cy="17.2" r="0.6" fill="currentColor" stroke="none"/>
              </svg>
            </span>
            <span class="ffa-q-collapsed-title">${esc(mergedQuestions[0].question)}</span>
            ${countBadge}
          </div>
          <button id="ffa-dock-expand-btn" class="ffa-q-expand-btn" type="button" title="展开选择">
            <span>展开</span>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="18 15 12 9 6 15"/></svg>
          </button>
        </div>
      `;
      return;
    }
    if (dock.dataset.dockKey === dockKey && dock.querySelector(".ffa-q-card")) return;
    dock.dataset.dockKey = dockKey;
    dock.innerHTML = renderQuestionCardHtml(
      { questions: mergedQuestions },
      {
        turnIdx: pending.turnIdx,
        cardIdx: 0,
        isInteractive: true,
        isAnswered: false,
        collapsible: true,
      }
    );
    const ta = container.querySelector("#chat-input");
    if (ta && document.activeElement === ta && !ta.value.trim()) {
      ta.blur();
    }
  }

  function renderRoomPendingDock() {
    const r = state.roomBundle?.room;
    let roomPendingDock = null;
    if (r && r.status === "waiting_user" && r.pending_question && state.roomLiveMembers.size === 0) {
      const parsedQ = parseFfaQuestionBlock(JSON.stringify(r.pending_question.questions || []));
      if (parsedQ && parsedQ.questions.length > 0) {
        roomPendingDock = {
          turnIdx: 0,
          questionId: r.pending_question.id || "",
          questionSets: [parsedQ],
        };
      }
    }
    state.lastPendingDock = roomPendingDock;
    renderPendingQuestionDock(roomPendingDock);
  }

  function renderRoomLiveMembers(forceScroll = false) {
    if (state.roomLiveRenderTimer) {
      clearTimeout(state.roomLiveRenderTimer);
      state.roomLiveRenderTimer = null;
    }
    const liveBox = container.querySelector("#live-turn-box");
    if (!liveBox) return;
    if (!state.selectedRoomId || !state.roomBundle?.room) {
      return;
    }
    const tl = container.querySelector("#chat-timeline");
    const stickBottom = forceScroll || isNearBottom(tl);
    const html = renderRoomLiveMembersHtml(state.roomBundle.room, state.roomLiveMembers, renderMarkdown);
    if (liveBox.__lastHtml !== html) {
      liveBox.innerHTML = html;
      liveBox.__lastHtml = html;
    }
    if (stickBottom) scrollToBottom(true);
    const composerShell = container.querySelector(".ag-composer-shell");
    const composerCard = container.querySelector(".ag-composer-card");
    if (composerShell || composerCard) {
      const r = state.roomBundle.room;
      const roomRunning = r.status !== "archived" && (r.status === "running" || state.roomLiveMembers.size > 0);
      if (composerShell) composerShell.classList.toggle("is-running", roomRunning);
      if (composerCard) composerCard.classList.toggle("is-running", roomRunning);
    }
  }

  function scheduleRoomLiveRender(forceScroll = false) {
    if (forceScroll) state.roomLivePendingScroll = true;
    if (state.roomLiveRenderTimer) return;
    state.roomLiveRenderTimer = setTimeout(() => {
      state.roomLiveRenderTimer = null;
      const shouldScroll = state.roomLivePendingScroll;
      state.roomLivePendingScroll = false;
      renderRoomLiveMembers(shouldScroll);
    }, 65);
  }

  function scheduleLiveTurnRender() {
    if (state.liveTurnRenderTimer) return;
    state.liveTurnRenderTimer = setTimeout(() => {
      state.liveTurnRenderTimer = null;
      renderLiveTurn();
    }, 55);
  }

  function renderTimeline(forceScroll = false) {
    const box = container.querySelector("#chat-turns-container");
    if (!box) return;
    const tlEl = container.querySelector("#chat-timeline");
    const shouldStickBottom = forceScroll || isNearBottom(tlEl);
    container.querySelector(".chat-main")?.classList.toggle("is-room-view", Boolean(state.selectedRoomId && !state.draftChatMode));
    const curRt = effectiveRuntime();
    if (state.draftChatMode) {
      state.lastPendingDock = null;
      box.innerHTML = `
        <div class="ag-new-chat-hero">
          <h3>开始新对话</h3>
          <p class="muted">支持在 agy / codex / claude / kimi 等引擎间无缝热切换并共享历史（与项目线程隔离）</p>
          <div class="ag-draft-cwd-box">
            <label for="wb-draft-cwd" class="muted" style="font-size:12px;">工作目录（可选）</label>
            <input id="wb-draft-cwd" class="input mono" type="text" placeholder="留空自动分配独立干净目录；也可填本地项目绝对路径" value="${esc(state.draftChatCwd)}" />
          </div>
        </div>
      `;
      const cwdInp = box.querySelector("#wb-draft-cwd");
      if (cwdInp) {
        cwdInp.oninput = (e) => {
          state.draftChatCwd = e.target.value;
          saveSelectedDraftState();
        };
        cwdInp.onchange = () => {
          loadDraftSkills();
        };
      }
      renderNotices();
      renderLiveTurn();
      renderPendingQuestionDock(null);
      return;
    }
    if (state.selectedRoomId && state.roomBundle?.room) {
      const r = state.roomBundle.room;
      const s = state.roomBundle.spec;
      const tl = state.roomBundle.timeline || [];
      box.innerHTML = `${renderRoomSpecBarHtml(r, s, state.roomSpecCollapsed)}${renderRoomTimelineHtml(r, s, tl, state.roomLiveMembers, renderMarkdown, {
        extractFfaQuestions,
        parseFfaQuestionBlock,
        renderQuestionCardHtml,
      }, { omitLive: true, visibleLimit: state.roomVisibleLimit })}`;
      const specToggle = box.querySelector("#wb-room-spec-toggle");
      if (specToggle) {
        specToggle.onclick = () => {
          state.roomSpecCollapsed = !state.roomSpecCollapsed;
          renderTimeline(false);
        };
      }
      renderNotices();
      renderRoomLiveMembers(false);
      renderRoomPendingDock();
      if (shouldStickBottom) scrollToBottom(true);
      return;
    }

    if (!state.selectedConvId) {
      state.lastPendingDock = null;
      box.innerHTML = '<div class="muted" style="padding:24px 0; text-align:center;">请从左侧选择对话或点击「新建对话」</div>';
      renderPendingQuestionDock(null);
      return;
    }
    let pendingDockData = null;
    if (state.turns.length === 0) {
      box.innerHTML = '<div class="muted" style="padding:36px 0; text-align:center;">该会话暂无历史对话记录，在下方输入内容即可开始。</div>';
    } else {
      const curT = currentThread();
      const parsedTurns = state.turns.map((turn, tIdx) => {
        const userTexts = (turn.inputs || []).map((i) => i.text || i.raw_content || "").filter(Boolean).join("\n\n");
        const parsedUser = parseUserAttachments(userTexts);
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

        if (turn.error && !errParts.includes(turn.error)) {
          errParts.push(turn.error);
        }

        const trace = turn.trace && typeof turn.trace === "object" ? turn.trace : null;
        const hasTrace = Boolean(trace && ((trace.steps && trace.steps.length) || (trace.checklist && trace.checklist.length)));
        const durSec = trace?.duration_seconds ?? computeTurnDurationSeconds(turn);
        let toolsHtml = "";
        if (hasTrace) {
          const summaryLabel = durSec != null
            ? `Worked for ${formatElapsedCompact(durSec)}`
            : `Completed ${trace.steps?.length || trace.checklist?.length || 0} steps`;
          const checklistHtml = renderChecklistCardHtml(trace.checklist);
          const stepsHtml = Array.isArray(trace.steps) && trace.steps.length
            ? `<div class="ag-work-list is-scrollable-hist">
                ${trace.steps.map((s) => formatTraceStepHtml(s, { isActive: false })).join("")}
              </div>`
            : "";
          toolsHtml = `<div class="ag-work-block">
            <details class="ag-work-details">
              <summary class="ag-work-summary">
                <span>${esc(summaryLabel)}</span>
                <svg class="ag-work-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>
              </summary>
              <div class="ag-hist-trace-body">
                ${checklistHtml}
                ${stepsHtml}
              </div>
            </details>
          </div>`;
        } else if (toolItems.length) {
          const summaryLabel = durSec != null
            ? `Worked for ${formatElapsedCompact(durSec)}`
            : `Completed ${toolItems.length} steps`;
          toolsHtml = `<div class="ag-work-block">
              <details class="ag-work-details">
                <summary class="ag-work-summary">
                  <span>${esc(summaryLabel)}</span>
                  <svg class="ag-work-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>
                </summary>
                <div class="ag-work-list">
                  ${toolItems.map((tc) => formatToolStepHtml(tc, { isActive: false })).join("")}
                </div>
              </details>
            </div>`;
        }

        const rawReply = responseParts.join("\n\n");
        const extractedQ = extractFfaQuestions(rawReply, { isStreaming: false });
        return {
          turn,
          tIdx,
          userTexts,
          parsedUser,
          toolsHtml,
          responseParts,
          errParts,
          lastModel,
          extractedQ,
          hasQuestions: extractedQ.questionSets.length > 0,
        };
      });

      const groups = [];
      for (const pt of parsedTurns) {
        const prev = groups.length > 0 ? groups[groups.length - 1][groups[groups.length - 1].length - 1] : null;
        if (prev && prev.hasQuestions && pt.parsedUser.images.length === 0) {
          groups[groups.length - 1].push(pt);
        } else {
          groups.push([pt]);
        }
      }

      const totalGroups = groups.length;
      const visibleGroups = state.chatVisibleLimit > 0 && totalGroups > state.chatVisibleLimit
        ? groups.slice(totalGroups - state.chatVisibleLimit)
        : groups;
      const hiddenGroups = totalGroups - visibleGroups.length;
      const loadOlderBarHtml = hiddenGroups > 0
        ? `<div class="ag-load-older-bar">
             <button class="btn btn-sm ag-load-older-btn" data-load-older="chat" type="button">显示更早对话（还有 ${hiddenGroups} 轮，点击加载 +40 轮）</button>
             <button class="btn btn-sm btn-ghost ag-load-all-btn" data-load-all="chat" type="button">全部展开 (${totalGroups} 轮)</button>
           </div>`
        : "";

      box.innerHTML = loadOlderBarHtml + visibleGroups
        .map((stages) => {
          const firstStage = stages[0];
          const lastStage = stages[stages.length - 1];
          let groupHasPendingDock = false;

          const stagesHtml = stages
            .map((st, sIdx) => {
              const replyHtml = st.extractedQ.cleanedText
                ? `<div class="ag-assistant-msg md-content">${renderMarkdown(st.extractedQ.cleanedText)}</div>`
                : "";
              const errHtml = st.errParts.length
                ? `<div class="turn-error-box alert alert-err" style="margin-top:8px;">${esc(st.errParts.join("; "))}</div>`
                : "";

              let cardsHtml = "";
              if (st.hasQuestions) {
                const isLastInAll = st.tIdx === parsedTurns.length - 1;
                let nextUserRaw = "";
                if (st.tIdx < parsedTurns.length - 1) {
                  nextUserRaw = parsedTurns[st.tIdx + 1].userTexts;
                } else if (curRt.active && state.liveTurn?.prompt) {
                  nextUserRaw = state.liveTurn.prompt;
                }
                const nextClean = nextUserRaw ? parseUserAttachments(nextUserRaw).cleanText.trim() : "";
                const hasAnswer = st.tIdx < parsedTurns.length - 1 || Boolean(curRt.active && nextClean);

                if (hasAnswer) {
                  const allowRechoose = Boolean(
                    curT &&
                    curT.registry === "chat" &&
                    !curRt.active &&
                    st.tIdx < parsedTurns.length - 1 &&
                    typeof parsedTurns[st.tIdx + 1].turn.seq === "number"
                  );
                  cardsHtml = st.extractedQ.questionSets
                    .map((qSet, cardIdx) =>
                      renderQuestionCardHtml(qSet, {
                        turnIdx: st.tIdx,
                        cardIdx,
                        isInteractive: false,
                        isAnswered: true,
                        answerText: nextClean,
                        allowRechoose,
                        answerTurnIdx: st.tIdx + 1,
                      })
                    )
                    .join("");
                } else if (isLastInAll && !curRt.active) {
                  pendingDockData = { turnIdx: st.tIdx, questionSets: st.extractedQ.questionSets };
                  groupHasPendingDock = true;
                } else {
                  cardsHtml = st.extractedQ.questionSets
                    .map((qSet, cardIdx) =>
                      renderQuestionCardHtml(qSet, {
                        turnIdx: st.tIdx,
                        cardIdx,
                        isInteractive: false,
                        isAnswered: false,
                      })
                    )
                    .join("");
                }
              }

              return `
                <div class="ag-turn-stage ${sIdx > 0 ? "is-continuation" : ""}" data-turn-anchor="${st.tIdx}">
                  ${st.toolsHtml}
                  ${replyHtml}
                  ${cardsHtml}
                  ${errHtml}
                </div>
              `;
            })
            .join("");

          const isWaitingLiveContinuation = Boolean(
            lastStage.tIdx === parsedTurns.length - 1 && curRt.active && lastStage.hasQuestions
          );
          let footerHtml = "";
          if (!groupHasPendingDock && !isWaitingLiveContinuation) {
            const tsNorm = String(lastStage.turn.turn_status || "").toLowerCase();
            let statusPill = "";
            if (tsNorm === "interrupted" || lastStage.turn.status === "CANCELED") {
              statusPill = `<span class="badge badge-interrupted">已中断</span>`;
            } else if (tsNorm === "failed" || tsNorm === "timed_out" || lastStage.turn.status === "ERROR") {
              statusPill = `<span class="badge badge-failed">${tsNorm === "timed_out" ? "超时" : "失败"}</span>`;
            } else if (lastStage.turn.status && lastStage.turn.status !== "DONE") {
              statusPill = `<span class="badge badge-pending">${esc(lastStage.turn.status)}</span>`;
            }
            const copyBtnHtml = lastStage.responseParts.length
              ? `<button class="ag-footer-btn copy-reply-btn" data-turn-idx="${lastStage.tIdx}" type="button" title="复制回复">
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                  <span>复制</span>
                </button>`
              : "";
            const showModelText = lastStage.lastModel && !getHarnessMeta(lastStage.lastModel);
            const allowRewindGroup = Boolean(curT && curT.registry === "chat" && !curRt.active && typeof firstStage.turn.seq === "number");
            const allowForkGroup = Boolean(curT && curT.registry === "chat" && !curRt.active && typeof lastStage.turn.seq === "number");
            const totalChanged = stages.reduce((sum, st) => sum + Number(st.turn.checkpoint?.changed_count || 0), 0);
            const cpPillHtml = totalChanged > 0
              ? `<span class="ag-cp-pill" title="该回合累计修改了 ${totalChanged} 个工作区文件">修改 ${totalChanged} 个文件</span>`
              : "";
            const chatActionsHtml = [
              allowRewindGroup
                ? `<button class="ag-footer-btn rewind-turn-btn" data-turn-idx="${firstStage.tIdx}" type="button" title="回撤此轮及之后对话（可选还原代码）">回撤并编辑</button>`
                : "",
              allowForkGroup
                ? `<button class="ag-footer-btn fork-turn-btn" data-turn-idx="${lastStage.tIdx}" type="button" title="保留到此轮后分叉新普通对话">从此分叉</button>`
                : "",
            ].join("");
            const turnNumLabel = stages.length > 1
              ? `#${firstStage.turn.turn_index + 1}–#${lastStage.turn.turn_index + 1}`
              : `#${firstStage.turn.turn_index + 1}`;

            footerHtml = `
              <div class="ag-turn-footer">
                ${copyBtnHtml}
                ${chatActionsHtml}
                ${cpPillHtml}
                ${sourceBadgeHtml(lastStage.turn.source)}
                ${statusPill}
                <span class="mono" style="font-size:11px;">${turnNumLabel}</span>
                ${showModelText ? `<span class="mono" style="font-size:11px;">${esc(lastStage.lastModel)}</span>` : ""}
                <span class="mono" style="font-size:11px;">${esc(formatTime(lastStage.turn.started_at))}</span>
              </div>
            `;
          }

          return `
            <article class="ag-turn">
              ${renderUserBubbleHtml(firstStage.userTexts)}
              ${stagesHtml}
              ${footerHtml}
            </article>
          `;
        })
        .join("");
    }
    state.lastPendingDock = pendingDockData;
    renderNotices();
    renderLiveTurn();
    renderPendingQuestionDock(pendingDockData);
    if (shouldStickBottom) scrollToBottom(true);
  }

  function renderNotices() {
    const box = container.querySelector("#chat-notices-container");
    if (!box) return;
    box.innerHTML = state.localNotices
      .map(
        (n) => `
          <div class="notice-card ${n.kind === "err" ? "notice-err" : (n.kind === "warn" ? "notice-warn" : "")}">
            <div class="row" style="justify-content:space-between; margin-bottom:6px;">
              <strong style="font-size:13px;">${esc(n.title)}</strong>
              <span class="muted mono">${esc(n.ts)}</span>
            </div>
            <div>${n.bodyHtml}</div>
          </div>
        `
      )
      .join("");
  }

  function stopElapsedTimer() {
    if (state.elapsedTimer) {
      clearInterval(state.elapsedTimer);
      state.elapsedTimer = null;
    }
  }

  function syncElapsedTimer() {
    const hasSingle = Boolean(state.liveTurn && !state.liveTurn.finished);
    const hasRoom = Boolean(state.selectedRoomId && state.roomLiveMembers.size > 0);
    if ((!hasSingle && !hasRoom) || !state.isVisible) {
      stopElapsedTimer();
      return;
    }
    if (!state.elapsedTimer) {
      state.elapsedTimer = setInterval(() => {
        const activeSingle = Boolean(state.liveTurn && !state.liveTurn.finished);
        const activeRoom = Boolean(state.selectedRoomId && state.roomLiveMembers.size > 0);
        if (!activeSingle && !activeRoom) {
          stopElapsedTimer();
          return;
        }
        if (activeSingle) {
          const el = container.querySelector("#live-elapsed-text");
          if (el) {
            const secs = Math.max(0, (Date.now() - (state.liveTurn.startedAtMs || Date.now())) / 1000);
            el.textContent = formatElapsedCompact(secs);
          }
        }
        if (activeRoom) {
          container.querySelectorAll(".room-live-elapsed[data-member]").forEach((el) => {
            const live = state.roomLiveMembers.get(el.dataset.member);
            if (live) {
              const secs = Math.max(0, (Date.now() - (live.startedAtMs || Date.now())) / 1000);
              el.textContent = formatElapsedCompact(secs);
            }
          });
        }
      }, 1000);
    }
  }

  function renderLiveTurn() {
    if (state.liveTurnRenderTimer) {
      clearTimeout(state.liveTurnRenderTimer);
      state.liveTurnRenderTimer = null;
    }
    const box = container.querySelector("#live-turn-box");
    if (!box) return;
    const live = state.liveTurn;
    if (!live) {
      stopElapsedTimer();
      if (box.__lastHtml !== "") {
        box.innerHTML = "";
        box.__lastHtml = "";
      }
      return;
    }
    box.__lastHtml = "__single_live__";

    const prevListEl = box.querySelector("#live-work-list");
    const prevScrollTop = prevListEl ? prevListEl.scrollTop : 0;

    const elapsedSecs = Math.max(0, (Date.now() - (live.startedAtMs || Date.now())) / 1000);
    const headline = summarizeActiveHeadline(live);
    const chevSvg = `<svg class="ag-work-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>`;
    const stillRunning = Boolean(effectiveRuntime().active) && !live.error && !live.finished;
    const checklistHtml = renderChecklistCardHtml(live.checklist);
    const traceItems = Array.isArray(live.traceItems) ? live.traceItems : [];

    let activityHtml = "";
    if (traceItems.length > 0 || checklistHtml) {
      const stepsBlockHtml = traceItems.length > 0
        ? `<details id="live-work-details" class="ag-work-details" ${live.stepsOpen !== false ? "open" : ""}>
            <summary class="ag-work-summary">
              <span>${esc(headline)}</span>
              <span id="live-elapsed-text" class="ag-live-elapsed">${esc(formatElapsedCompact(elapsedSecs))}</span>
              ${chevSvg}
            </summary>
            <div id="live-work-list" class="ag-work-list is-scrollable">
              ${traceItems.map((it) => formatTraceStepHtml(it, { isActive: it.kind === "tool" && it.state !== "DONE" && it.state !== "ERROR" })).join("")}
            </div>
          </details>`
        : `<div class="ag-work-summary" style="cursor:default;">
            <span>${esc(headline)}</span>
            <span id="live-elapsed-text" class="ag-live-elapsed">${esc(formatElapsedCompact(elapsedSecs))}</span>
          </div>`;

      activityHtml = `<div class="ag-work-block">
        ${checklistHtml}
        ${stepsBlockHtml}
        ${stillRunning && !live.text ? `<div class="ag-working-shimmer">Working</div>` : ""}
      </div>`;
    } else if (!(live.finished && live.failed)) {
      activityHtml = `<div class="ag-work-block">
        <div class="ag-work-summary" style="cursor:default;">
          <span class="ag-working-shimmer" style="margin-top:0;">${esc(headline)}</span>
          <span id="live-elapsed-text" class="ag-live-elapsed">${esc(formatElapsedCompact(elapsedSecs))}</span>
        </div>
      </div>`;
    }

    const errorCardHtml = live.error
      ? `<div class="alert alert-err ag-live-error-card">
          <div class="ag-live-error-head">
            <strong>本轮执行失败</strong>
            <div class="ag-live-error-actions">
              ${live.prompt ? `<button id="live-restore-prompt-btn" class="btn btn-sm btn-ghost" type="button">放回输入框</button>` : ""}
              <button id="live-dismiss-err-btn" class="btn btn-sm btn-ghost" type="button">关闭</button>
            </div>
          </div>
          <div class="ag-live-error-msg mono">${esc(live.error)}</div>
        </div>`
      : "";

    const liveQ = live.text ? extractFfaQuestions(live.text, { isStreaming: stillRunning }) : { cleanedText: "", questionSets: [], isGeneratingCard: false };
    const liveReplyHtml = liveQ.cleanedText
      ? `<div class="ag-assistant-msg md-content">${renderMarkdown(liveQ.cleanedText)}</div>`
      : "";
    const liveCardsHtml = liveQ.questionSets
      .map((qSet, cardIdx) =>
        renderQuestionCardHtml(qSet, {
          turnIdx: -1,
          cardIdx,
          isInteractive: false,
          isAnswered: false,
        })
      )
      .join("");
    const liveGeneratingHtml = liveQ.isGeneratingCard
      ? `<div class="ffa-q-generating">正在生成交互式选项卡片...</div>`
      : "";

    const prevTurn = state.turns.length > 0 ? state.turns[state.turns.length - 1] : null;
    const prevReply = (prevTurn?.outputs || [])
      .filter((o) => o.text && (o.step_type === "PLANNER_RESPONSE" || o.step_type === "ERROR_MESSAGE"))
      .map((o) => o.text)
      .join("\n\n");
    const prevHasQ = extractFfaQuestions(prevReply, { isStreaming: false }).questionSets.length > 0;
    const liveParsedUser = parseUserAttachments(live.prompt || "");
    const suppressLiveUserBubble = Boolean(prevHasQ && liveParsedUser.images.length === 0);

    box.innerHTML = `
      <article class="ag-turn ag-live-seamless">
        ${suppressLiveUserBubble ? "" : renderUserBubbleHtml(live.prompt)}
        ${activityHtml}
        ${liveReplyHtml}
        ${liveCardsHtml}
        ${liveGeneratingHtml}
        ${errorCardHtml}
      </article>
    `;

    const dismissErrBtn = box.querySelector("#live-dismiss-err-btn");
    if (dismissErrBtn) {
      dismissErrBtn.onclick = () => {
        state.liveTurn = null;
        renderLiveTurn();
      };
    }
    const restorePromptBtn = box.querySelector("#live-restore-prompt-btn");
    if (restorePromptBtn) {
      restorePromptBtn.onclick = () => {
        const { cleanText } = parseUserAttachments(live.prompt || "");
        if (cleanText) {
          state.draft = cleanText;
          saveDraftForCurrent();
          const ta = container.querySelector("#chat-input");
          if (ta) {
            ta.value = cleanText;
            autoResizeComposer();
            ta.focus();
          }
        }
        state.liveTurn = null;
        renderLiveTurn();
      };
    }

    const detailsEl = box.querySelector("#live-work-details");
    if (detailsEl) {
      detailsEl.ontoggle = () => {
        if (state.liveTurn) {
          state.liveTurn.stepsOpen = detailsEl.open;
        }
        const listEl = box.querySelector("#live-work-list");
        if (listEl && detailsEl.open) {
          if (!state.liveTurn?.userScrolledSteps) {
            listEl.scrollTop = listEl.scrollHeight;
          }
          syncScrollFade(listEl);
        }
      };
    }

    const listEl = box.querySelector("#live-work-list");
    if (listEl) {
      if (live.userScrolledSteps) {
        listEl.scrollTop = prevScrollTop;
      } else {
        listEl.scrollTop = listEl.scrollHeight;
      }
      syncScrollFade(listEl);
      listEl.onscroll = () => {
        const nearBottom = listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight <= 18;
        if (state.liveTurn) {
          state.liveTurn.userScrolledSteps = !nearBottom;
        }
        syncScrollFade(listEl);
      };
    }

    syncElapsedTimer();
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
              ${categoryLabel(item)}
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
    const composerShell = container.querySelector(".ag-composer-shell");
    const composerCard = container.querySelector(".ag-composer-card");
    const ta = container.querySelector("#chat-input");
    if (!bar) return;

    const setComposerRunning = (active) => {
      if (composerShell) composerShell.classList.toggle("is-running", active);
      if (composerCard) composerCard.classList.toggle("is-running", active);
    };

    const rt = effectiveRuntime();
    const isBusy = Boolean(rt.active);
    setComposerRunning(isBusy);
    if (banner) {
      if (isBusy && rt.kind === "plan_run") {
        banner.classList.remove("hidden");
        banner.textContent = `当前会话正在执行 FFa 计划 (${rt.id})，发送框已锁定以防双进程写冲突；可直接观战或点击下方停止按钮。`;
      } else {
        banner.classList.add("hidden");
      }
    }
    if (state.selectedRoomId && state.roomBundle?.room) {
      const roomObj = state.roomBundle.room;
      const roomArchived = roomObj.status === "archived";
      const roomRunning = !roomArchived && (roomObj.status === "running" || state.roomLiveMembers.size > 0);
      setComposerRunning(roomRunning);
      if (banner) {
        if (roomArchived) {
          banner.classList.remove("hidden");
          banner.textContent = "该作战群已归档并完成 Squash Merge，当前为只读状态。";
        } else {
          banner.classList.add("hidden");
        }
      }
      if (ta) {
        ta.disabled = roomArchived;
        const coLeads = Array.isArray(roomObj.co_leads) ? roomObj.co_leads : [];
        const coHint = coLeads.length ? `，协作 Lead: ${coLeads.join(" / ")}` : "";
        ta.placeholder = roomArchived
          ? "作战群已归档（只读）"
          : `向作战群下达指令（默认路由给主责 Lead: ${roomObj.lead}${coHint}，空框按 ↑/↓ 切换历史，输入 @ 点名，Enter 发送）`;
      }
      const mMap = readPrefMap(MODEL_PREF_KEY);
      const eMap = readPrefMap(EFFORT_PREF_KEY);
      const threadMap = new Map(allThreads().map((t) => [t.name, t]));
      const roomHarnesses = Array.from(new Set(
        (roomObj.members || []).map((m) => String(threadMap.get(m)?.active_harness || "").trim()).filter(Boolean)
      ));
      const routeHints = roomHarnesses
        .filter((h) => mMap[h] || roomObj.model_by_harness?.[h])
        .map((h) => {
          const effModel = mMap[h] || roomObj.model_by_harness?.[h];
          const effEff = Object.prototype.hasOwnProperty.call(eMap, h) ? eMap[h] : (roomObj.effort_by_harness?.[h] || "");
          return `${h}: ${effModel}${effEff ? ` (${effEff})` : ""}`;
        });
      const nextRoomBarHtml = `
        <div class="ag-composer-left">
          <button id="wb-attach-img-btn" class="ag-plus-btn" type="button" title="上传或粘贴图片" aria-label="上传图片" ${roomArchived || state.uploadingImages ? "disabled" : ""}>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
          </button>
          <span class="muted" style="font-size:12px;">群聊成员：${(roomObj.members || []).map((m) => `<code>${esc(m)}</code>`).join(" · ")}</span>
          ${routeHints.length ? `<span class="badge badge-unknown mono" title="当前各引擎模型偏好（发送时自动同步到作战群）">${esc(routeHints.join(" · "))}</span>` : ""}
        </div>
        <div class="ag-composer-right">
          <button id="wb-send-btn" class="ag-send-btn" type="button" title="发送群消息 (Enter)" aria-label="发送群消息" ${roomArchived || state.uploadingImages ? "disabled" : ""}>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>
          </button>
        </div>
      `;
      if (bar.__lastHtml === nextRoomBarHtml) {
        return;
      }
      bar.innerHTML = nextRoomBarHtml;
      bar.__lastHtml = nextRoomBarHtml;
      bar.querySelector("#wb-attach-img-btn").onclick = () => {
        container.querySelector("#wb-image-input")?.click();
      };
      bar.querySelector("#wb-send-btn").onclick = sendPrompt;
      return;
    }

    const t = currentThread();
    const closedBuildTask = Boolean(t?.build_status && t.build_status !== "active");
    if (ta) {
      ta.disabled = closedBuildTask || (!state.selectedConvId && !state.draftChatMode);
      ta.placeholder = closedBuildTask ? "此任务已结束，可从项目主线继续" : "向项目线程提问，空框按 ↑/↓ 切换历史，粘贴截图或输入 / 触发命令（Enter 发送，Shift+Enter 换行）";
    }
    const curH = activeHarness();
    const curHMeta = getHarnessMeta(curH);
    const raReady = Boolean(state.draftChatMode || (state.registry.ra_enabled && t && t.registered));
    const canPickHarness = Boolean(state.draftChatMode || (t && t.registered));
    const hList = availableHarnesses();

    const grouped = groupHarnessModels(state.models, state.supportedEfforts);
    const sel = resolveModelSelection(grouped, state.model, state.effort);
    const defResolved = resDefaultLabel(grouped);
    const modelTriggerLabel = sel.group
      ? sel.group.label
      : (state.model || (defResolved ? `默认 (${defResolved})` : "默认模型"));

    const EFFORT_RANK = { low: 0, medium: 1, high: 2, xhigh: 3 };
    const agyAggregatedEfforts = (!sel.groupKey && grouped.hasVariantSlugs)
      ? Array.from(new Set(grouped.groups.flatMap((g) => g.efforts || [])))
          .sort((a, b) => (EFFORT_RANK[a] ?? 99) - (EFFORT_RANK[b] ?? 99))
      : [];
    const availableEfforts = sel.group?.kind === "variant_slug"
      ? sel.group.efforts
      : (grouped.separateEfforts.length > 0 ? grouped.separateEfforts : agyAggregatedEfforts);
    const hasEffortSlider = availableEfforts.length > 0;

    const chevronSvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.65; flex-shrink:0;"><polyline points="6 9 12 15 18 9"/></svg>`;
    const checkSvg = `<svg class="ag-picker-check" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`;

    const harnessPopoverHtml = state.openPicker === "harness" && canPickHarness
      ? `<div id="wb-harness-popover" class="ag-picker-popover compact" role="listbox" aria-label="切换执行引擎">
          <div class="ag-picker-title">执行引擎</div>
          <div class="ag-picker-list">
            ${hList.map((h) => {
              const meta = getHarnessMeta(h);
              const iconHtml = harnessIconHtml(h, { size: 16 });
              const label = meta ? meta.label : h;
              return `<button class="ag-picker-item ${h === curH ? "active" : ""}" data-harness-val="${esc(h)}" type="button">
                ${iconHtml}
                <span class="ag-picker-item-main">
                  <span class="ag-picker-item-title">${esc(label)}</span>
                </span>
                ${checkSvg}
              </button>`;
            }).join("")}
          </div>
        </div>`
      : "";

    const q = state.modelSearch.trim().toLowerCase();
    const filteredGroups = grouped.groups.filter((g) => {
      if (!q) return true;
      return g.label.toLowerCase().includes(q) || g.key.toLowerCase().includes(q);
    });
    const showSearch = grouped.groups.length > 8;

    const modelPopoverHtml = (() => {
      if (state.openPicker !== "model") return "";
      const rightArrow = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.55;"><polyline points="9 18 15 12 9 6"/></svg>`;
      const brandIcon = (g) => modelBrandIconHtml(g?.key || "", { size: 15 });

      if (showSearch) {
        return `<div id="wb-model-popover" class="ag-picker-popover" role="listbox" aria-label="选择模型">
          <div class="ag-picker-title" style="display:flex; align-items:center; gap:6px;">${harnessIconHtml(curH, { size: 13 })}<span>Model</span></div>
          <input id="wb-model-search" class="ag-picker-search" type="text" placeholder="搜索模型..." value="${esc(state.modelSearch)}" />
          <div class="ag-picker-list">
            ${!q ? `<button class="ag-picker-item ${!sel.groupKey ? "active" : ""}" data-model-key="" type="button">
              <span class="ag-picker-item-main">
                <span class="ag-picker-item-title">默认模型${defResolved ? ` (${esc(defResolved)})` : ""}</span>
              </span>
              ${checkSvg}
            </button><div class="ag-picker-divider"></div>` : ""}
            ${filteredGroups.map((g) => `
              <button class="ag-picker-item ${sel.groupKey === g.key ? "active" : ""}" data-model-key="${esc(g.key)}" type="button">
                ${brandIcon(g)}
                <span class="ag-picker-item-main">
                  <span class="ag-picker-item-title">${esc(g.label)}</span>
                </span>
                ${checkSvg}
              </button>
            `).join("")}
            ${filteredGroups.length === 0 ? `<div class="muted" style="padding:10px; text-align:center;">未匹配到模型</div>` : ""}
          </div>
        </div>`;
      }

      // Antigravity Model Menu (compact catalogs such as agy; effort adjusted via inline slider)
      const orchGroups = filteredGroups.filter((g) => g.label.startsWith("Orchestrator"));
      const renderRows = [];
      let orchEmitted = false;
      for (const g of filteredGroups) {
        if (g.label.startsWith("Orchestrator") && orchGroups.length > 1) {
          if (orchEmitted) continue;
          orchEmitted = true;
          const activeOrch = orchGroups.find((x) => x.key === sel.groupKey) || null;
          const activeOrchTag = activeOrch
            ? activeOrch.label.replace(/^Orchestrator\s*\(([^)]+)\)$/, "$1")
            : "";
          renderRows.push(`
            <div class="ag-cascade-row">
              <button class="ag-picker-item ${activeOrch ? "active" : ""}" data-model-key="${esc(activeOrch ? activeOrch.key : orchGroups[0].key)}" type="button">
                ${brandIcon(orchGroups[0])}
                <span class="ag-picker-item-main">
                  <span class="ag-picker-item-title">Orchestrator${activeOrchTag ? `<span class="ag-model-effort-tag">${esc(activeOrchTag)}</span>` : ""}</span>
                </span>
                <span class="ag-row-tail">${activeOrch ? checkSvg : ""}${rightArrow}</span>
              </button>
              <div class="ag-submenu" role="menu">
                ${orchGroups.map((og) => {
                  const isSel = sel.groupKey === og.key;
                  const shortVariant = og.label.replace(/^Orchestrator\s*\(([^)]+)\)$/, "$1");
                  return `<button class="ag-picker-item ${isSel ? "active" : ""}" data-model-key="${esc(og.key)}" type="button">
                    <span class="ag-picker-item-main">
                      <span class="ag-picker-item-title">${esc(shortVariant)}</span>
                    </span>
                    <span class="ag-row-tail">${isSel ? checkSvg : ""}</span>
                  </button>`;
                }).join("")}
              </div>
            </div>
          `);
          continue;
        }

        const isSel = sel.groupKey === g.key;
        renderRows.push(`
          <button class="ag-picker-item ${isSel ? "active" : ""}" data-model-key="${esc(g.key)}" type="button">
            ${brandIcon(g)}
            <span class="ag-picker-item-main">
              <span class="ag-picker-item-title">${esc(g.label)}</span>
            </span>
            <span class="ag-row-tail">${isSel ? checkSvg : ""}</span>
          </button>
        `);
      }

      return `<div id="wb-model-popover" class="ag-picker-popover has-cascade" role="listbox" aria-label="选择模型">
        <div class="ag-picker-title">Model</div>
        <div class="ag-picker-list">
          ${renderRows.join("")}
          <div class="ag-picker-divider"></div>
          <button class="ag-picker-item ${!sel.groupKey ? "active" : ""}" data-model-key="" type="button">
            <span class="ag-picker-item-main">
              <span class="ag-picker-item-title">默认模型${defResolved ? `<span class="ag-model-effort-tag">${esc(defResolved)}</span>` : ""}</span>
            </span>
            ${checkSvg}
          </button>
        </div>
      </div>`;
    })();

    const EFFORT_ZH = {
      "": "默认",
      low: "低",
      medium: "中",
      high: "高",
      xhigh: "极高",
    };
    const effortStops = (() => {
      if (!hasEffortSlider) return [];
      const list = sel.group?.kind === "variant_slug"
        ? availableEfforts
        : ["", ...availableEfforts];
      return list.map((lv) => ({
        val: lv,
        label: EFFORT_ZH[lv] || formatEffortLabel(lv) || "默认",
      }));
    })();
    const isDefaultVariantCatalog = !sel.groupKey && grouped.hasVariantSlugs;
    const curEffortVal = isDefaultVariantCatalog ? (state.effort || "") : (sel.effort || "");
    let curEffortIdx = effortStops.findIndex((s) => s.val === curEffortVal);
    if (curEffortIdx < 0) curEffortIdx = 0;
    const curEffortZhLabel = effortStops[curEffortIdx]?.label || "默认";
    const curEffortFrac = effortStops.length > 1 ? curEffortIdx / (effortStops.length - 1) : 1;
    const sliderWidthPx = effortStops.length <= 3 ? 78 : (effortStops.length === 4 ? 96 : 112);

    const effortInlineHtml = hasEffortSlider
      ? `<div id="wb-effort-inline" class="ag-effort-inline" title="拖拽或点击刻度调整推理强度（双击档位文字恢复默认）">
          <div id="wb-effort-slider" class="ag-effort-inline-slider" style="width:${sliderWidthPx}px;" role="slider" tabindex="0" aria-label="推理强度滑块" aria-valuemin="0" aria-valuemax="${Math.max(0, effortStops.length - 1)}" aria-valuenow="${curEffortIdx}" aria-valuetext="${esc(curEffortZhLabel)}">
            <div class="ag-effort-track">
              <div id="wb-effort-fill" class="ag-effort-fill" style="width:calc(10px + (100% - 20px) * ${curEffortFrac});"></div>
            </div>
            <div class="ag-effort-inline-inner">
              ${effortStops.map((stItem, idx) => {
                const posPct = effortStops.length > 1 ? (idx / (effortStops.length - 1)) * 100 : 50;
                const passedCls = idx < curEffortIdx ? "is-passed" : "";
                return `<span class="ag-effort-dot ${passedCls}" data-effort-idx="${idx}" style="left:${posPct}%;" title="${esc(stItem.label)}"></span>`;
              }).join("")}
              <div id="wb-effort-thumb" class="ag-effort-inline-thumb" style="left:${curEffortFrac * 100}%;"></div>
            </div>
          </div>
          <span id="wb-effort-cur-label" class="ag-effort-inline-label" title="双击恢复默认推理强度">${esc(curEffortZhLabel)}</span>
        </div>`
      : "";

    const MODE_OPTIONS = [
      { val: "", label: "默认模式", desc: "跟随 CLI 默认权限" },
      { val: "plan", label: "Plan (只读)", desc: "仅分析规划，不改动文件" },
      { val: "auto", label: "Auto", desc: "自动批准常规读写操作" },
      { val: "accept-edits", label: "Accept Edits", desc: "自动接受代码与文件编辑" },
    ];
    const curModeOpt = MODE_OPTIONS.find((m) => m.val === (state.mode || "")) || MODE_OPTIONS[0];
    const shieldSvg = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.75; flex-shrink:0;"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>`;
    const modePopoverHtml = state.openPicker === "mode"
      ? `<div id="wb-mode-popover" class="ag-picker-popover compact align-right" role="listbox" aria-label="选择执行权限模式">
          <div class="ag-picker-title">执行权限</div>
          <div class="ag-picker-list">
            ${MODE_OPTIONS.map((m) => `
              <button class="ag-picker-item ${(state.mode || "") === m.val ? "active" : ""}" data-mode-val="${esc(m.val)}" type="button">
                <span class="ag-picker-item-main">
                  <span class="ag-picker-item-title">${esc(m.label)}</span>
                  <span class="ag-picker-item-sub">${esc(m.desc)}</span>
                </span>
                ${checkSvg}
              </button>
            `).join("")}
          </div>
        </div>`
      : "";

    const nextBarHtml = `
      <div class="ag-composer-left">
        <button id="wb-attach-img-btn" class="ag-plus-btn" type="button" title="上传或粘贴图片" aria-label="上传图片" ${(!state.selectedConvId && !state.draftChatMode) || state.uploadingImages ? "disabled" : ""}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
        </button>
        ${canPickHarness ? `
        <div class="ag-picker-wrap">
          <button id="wb-harness-trigger" class="ag-picker-trigger ag-harness-trigger" type="button" aria-expanded="${state.openPicker === "harness" ? "true" : "false"}" ${isBusy || state.switching || !raReady ? "disabled" : ""} title="${raReady ? `切换执行引擎：${curHMeta ? curHMeta.label : curH}` : "未启用多引擎配置"}" aria-label="切换执行引擎">
            ${harnessIconHtml(curH, { size: 16 }) || esc(curH)}
            ${chevronSvg}
          </button>
          ${harnessPopoverHtml}
        </div>
        ` : ""}
        <div class="ag-picker-wrap">
          <button id="wb-model-trigger" class="ag-picker-trigger" type="button" aria-expanded="${state.openPicker === "model" ? "true" : "false"}" title="选择模型">
            <span class="ag-picker-trigger-label">${esc(modelTriggerLabel)}</span>
            ${chevronSvg}
          </button>
          ${modelPopoverHtml}
        </div>
        ${effortInlineHtml}
      </div>
      <div class="ag-composer-right">
        <div class="ag-picker-wrap">
          <button id="wb-mode-trigger" class="ag-picker-trigger" type="button" aria-expanded="${state.openPicker === "mode" ? "true" : "false"}" title="选择执行权限模式">
            ${shieldSvg}
            <span class="ag-picker-trigger-label">${esc(curModeOpt.label)}</span>
            ${chevronSvg}
          </button>
          ${modePopoverHtml}
        </div>
        <label class="ag-perm-chip" title="headless 模式无交互弹窗；plan 只读模式一般无需勾选，授权执行读写或 SSH 任务时按需勾选">
          <input id="wb-skip-perms" type="checkbox" ${state.dangerouslySkipPermissions ? "checked" : ""} />
          <span>跳过权限</span>
        </label>
        <button id="wb-help-btn" class="btn btn-sm btn-ghost" type="button" title="查看命令与技能">/help</button>
        ${isBusy ? `<button id="wb-stop-btn" class="ag-stop-btn" type="button" title="发送 SIGINT 中断当前执行（4.5s 未退自动升级 SIGTERM/SIGKILL）"><svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>停止</button>` : ""}
        <button id="wb-send-btn" class="ag-send-btn" type="button" title="${isBusy ? "加入待发送队列 (Enter)" : "发送消息 (Enter)"}" aria-label="${isBusy ? "加入待发送队列" : "发送消息"}" ${closedBuildTask || (!state.selectedConvId && !state.draftChatMode) || state.uploadingImages || state.switching ? "disabled" : ""}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>
        </button>
      </div>
    `;
    if (!state.openPicker && bar.__lastHtml === nextBarHtml) {
      return;
    }
    bar.innerHTML = nextBarHtml;
    bar.__lastHtml = state.openPicker ? "" : nextBarHtml;

    bar.querySelector("#wb-attach-img-btn").onclick = () => {
      container.querySelector("#wb-image-input")?.click();
    };

    const hTrig = bar.querySelector("#wb-harness-trigger");
    if (hTrig) {
      hTrig.onclick = (e) => {
        e.stopPropagation();
        state.openPicker = state.openPicker === "harness" ? null : "harness";
        renderComposerControls();
      };
    }

    bar.querySelectorAll("[data-harness-val]").forEach((itemBtn) => {
      itemBtn.onclick = (e) => {
        e.stopPropagation();
        const nextH = itemBtn.dataset.harnessVal || "agy";
        state.openPicker = null;
        if (state.draftChatMode) {
          state.draftChatHarness = nextH;
          saveSelectedDraftState();
          loadModels(nextH).catch(() => {});
          loadDraftSkills().catch(() => {});
          renderHeader();
          renderComposerControls();
          return;
        }
        switchThreadHarness(nextH).catch((err) => {
          ctx.toast(err.message, "err");
          renderComposerControls();
        });
      };
    });

    const modeTrig = bar.querySelector("#wb-mode-trigger");
    if (modeTrig) {
      modeTrig.onclick = (e) => {
        e.stopPropagation();
        state.openPicker = state.openPicker === "mode" ? null : "mode";
        renderComposerControls();
      };
    }

    bar.querySelectorAll("[data-mode-val]").forEach((itemBtn) => {
      itemBtn.onclick = (e) => {
        e.stopPropagation();
        state.mode = itemBtn.dataset.modeVal || "";
        state.openPicker = null;
        if (state.mode === "plan") {
          state.dangerouslySkipPermissions = false;
        }
        saveUiPrefs();
        renderComposerControls();
      };
    });

    const modelTrig = bar.querySelector("#wb-model-trigger");
    if (modelTrig) {
      modelTrig.onclick = (e) => {
        e.stopPropagation();
        state.openPicker = state.openPicker === "model" ? null : "model";
        state.modelSearch = "";
        renderComposerControls();
        if (state.openPicker === "model") {
          const srch = bar.querySelector("#wb-model-search");
          if (srch) srch.focus();
        }
      };
    }

    const modelSearchInp = bar.querySelector("#wb-model-search");
    if (modelSearchInp) {
      modelSearchInp.onclick = (e) => e.stopPropagation();
      modelSearchInp.oninput = (e) => {
        const pos = e.target.selectionStart;
        state.modelSearch = e.target.value;
        renderComposerControls();
        const nextInp = bar.querySelector("#wb-model-search");
        if (nextInp) {
          nextInp.focus();
          if (pos != null) nextInp.setSelectionRange(pos, pos);
        }
      };
    }

    bar.querySelectorAll("[data-model-key]").forEach((itemBtn) => {
      itemBtn.onclick = (e) => {
        e.stopPropagation();
        const key = itemBtn.dataset.modelKey || "";
        const desiredEff = sel.effort || state.effort || "";
        const composed = composeModelSelection(grouped, key, desiredEff);
        state.model = composed.model;
        state.effort = composed.effort;
        state.openPicker = null;
        state.modelSearch = "";
        writePref(MODEL_PREF_KEY, curH, state.model);
        if (grouped.separateEfforts.length > 0) {
          writePref(EFFORT_PREF_KEY, curH, state.effort);
        }
        renderComposerControls();
      };
    });

    const commitEffortIdx = (nextIdx) => {
      if (!effortStops.length) return;
      const idx = Math.max(0, Math.min(effortStops.length - 1, nextIdx));
      const stop = effortStops[idx];
      if (isDefaultVariantCatalog) {
        state.model = "";
        state.effort = stop.val;
        writePref(MODEL_PREF_KEY, curH, "");
        writePref(EFFORT_PREF_KEY, curH, state.effort);
      } else {
        const composed = composeModelSelection(grouped, sel.groupKey, stop.val);
        state.model = composed.model;
        state.effort = composed.effort;
        writePref(MODEL_PREF_KEY, curH, state.model);
        if (grouped.separateEfforts.length > 0) {
          writePref(EFFORT_PREF_KEY, curH, state.effort);
        }
      }
      bar.__lastHtml = "";

      const inlineEl = bar.querySelector("#wb-effort-inline");
      if (inlineEl) {
        const frac = effortStops.length > 1 ? idx / (effortStops.length - 1) : 1;
        const lblEl = inlineEl.querySelector("#wb-effort-cur-label");
        if (lblEl) lblEl.textContent = stop.label;
        const fillEl = inlineEl.querySelector("#wb-effort-fill");
        if (fillEl) fillEl.style.width = `calc(10px + (100% - 20px) * ${frac})`;
        const thumbEl = inlineEl.querySelector("#wb-effort-thumb");
        if (thumbEl) thumbEl.style.left = `${frac * 100}%`;
        inlineEl.querySelectorAll(".ag-effort-dot").forEach((dotEl) => {
          const dIdx = Number(dotEl.dataset.effortIdx);
          dotEl.classList.toggle("is-passed", dIdx < idx);
        });
        const sl = inlineEl.querySelector("#wb-effort-slider");
        if (sl) {
          sl.setAttribute("aria-valuenow", String(idx));
          sl.setAttribute("aria-valuetext", stop.label);
        }
        curEffortIdx = idx;
      }
    };

    const effortInlineEl = bar.querySelector("#wb-effort-inline");
    if (effortInlineEl) {
      let lastWheelTs = 0;
      effortInlineEl.addEventListener("wheel", (e) => {
        if (!effortStops.length || Math.abs(e.deltaY) < 1) return;
        e.preventDefault();
        e.stopPropagation();
        const now = Date.now();
        if (now - lastWheelTs < 80) return;
        lastWheelTs = now;
        const delta = e.deltaY < 0 ? 1 : -1;
        commitEffortIdx(curEffortIdx + delta);
      }, { passive: false });
      const lblEl = effortInlineEl.querySelector("#wb-effort-cur-label");
      if (lblEl) {
        lblEl.ondblclick = (e) => {
          e.stopPropagation();
          const defVal = sel.group?.kind === "variant_slug"
            ? (sel.group.defaultEffort || availableEfforts[0] || "")
            : "";
          const defIdx = Math.max(0, effortStops.findIndex((s) => s.val === defVal));
          commitEffortIdx(defIdx);
        };
      }
      const sliderEl = effortInlineEl.querySelector("#wb-effort-slider");
      if (sliderEl) {
        const innerEl = sliderEl.querySelector(".ag-effort-inline-inner") || sliderEl;
        const idxFromClientX = (clientX) => {
          if (effortStops.length <= 1) return 0;
          const rect = innerEl.getBoundingClientRect();
          const ratio = rect.width > 0 ? Math.max(0, Math.min(1, (clientX - rect.left) / rect.width)) : 0;
          return Math.round(ratio * (effortStops.length - 1));
        };
        let dragging = false;
        sliderEl.addEventListener("pointerdown", (e) => {
          if (e.button !== 0) return;
          e.preventDefault();
          e.stopPropagation();
          dragging = true;
          sliderEl.focus();
          try { sliderEl.setPointerCapture(e.pointerId); } catch {}
          commitEffortIdx(idxFromClientX(e.clientX));
        });
        sliderEl.addEventListener("pointermove", (e) => {
          if (!dragging) return;
          e.preventDefault();
          commitEffortIdx(idxFromClientX(e.clientX));
        });
        const endDrag = (e) => {
          if (!dragging) return;
          dragging = false;
          state.suppressPickerCloseUntil = Date.now() + 200;
          try { sliderEl.releasePointerCapture(e.pointerId); } catch {}
        };
        sliderEl.addEventListener("pointerup", endDrag);
        sliderEl.addEventListener("pointercancel", endDrag);
        sliderEl.addEventListener("keydown", (e) => {
          if (e.key === "ArrowLeft" || e.key === "ArrowDown") {
            e.preventDefault();
            e.stopPropagation();
            commitEffortIdx(curEffortIdx - 1);
          } else if (e.key === "ArrowRight" || e.key === "ArrowUp") {
            e.preventDefault();
            e.stopPropagation();
            commitEffortIdx(curEffortIdx + 1);
          } else if (e.key === "Home") {
            e.preventDefault();
            e.stopPropagation();
            commitEffortIdx(0);
          } else if (e.key === "End") {
            e.preventDefault();
            e.stopPropagation();
            commitEffortIdx(effortStops.length - 1);
          }
        });
      }
    }
    bar.querySelector("#wb-skip-perms").onchange = (e) => {
      state.dangerouslySkipPermissions = e.target.checked;
      saveUiPrefs();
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
          const msg = res.notice || (res.signal_sent ? "已发送 SIGINT 中断当前执行" : "当前无活动子进程可中断");
          ctx.toast(msg, res.signal_sent ? (res.ssh_detected ? "warn" : "ok") : "err");
        } catch (err) {
          ctx.toast(err.message, "err");
        }
      };
    }
    bar.querySelector("#wb-send-btn").onclick = sendPrompt;
  }

  function resDefaultLabel(grouped) {
    const defSlug = state.modelsByHarness[activeHarness()]?.default_model || "";
    if (!defSlug) return "";
    const r = resolveModelSelection(grouped, defSlug, "");
    return r.group ? r.group.label : defSlug;
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(() => {
      if (state.isVisible && document.visibilityState === "visible") {
        loadThreads().catch(() => {});
        loadRooms().catch(() => {});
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
      if (!state._pagehideBound && typeof window !== "undefined") {
        state._pagehideBound = true;
        window.addEventListener("pagehide", () => {
          closeStream();
          closeRoomStream();
        });
      }
      loadModels().catch(() => {});
      await Promise.all([loadThreads({ autoSelect: true }), loadRooms()]);
      startPolling();
    },
    onActivate() {
      state.isVisible = true;
      loadThreads().catch(() => {});
      loadRooms().catch(() => {});
      if (state.selectedRoomId) {
        refreshSelectedRoom({ rebindStream: true }).catch(() => {});
      }
      startPolling();
      syncElapsedTimer();
    },
    onDeactivate() {
      state.isVisible = false;
      stopPolling();
      stopElapsedTimer();
    },
    selectConversation,
    refreshThreads: loadThreads,
    selectRoom,
  };
}
