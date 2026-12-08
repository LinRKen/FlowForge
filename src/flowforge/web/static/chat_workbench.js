import {
  EFFORT_HINTS,
  apiFetch,
  composeModelSelection,
  connectConversationStream,
  esc,
  formatEffortLabel,
  getHarnessMeta,
  groupHarnessModels,
  harnessBadgeHtml,
  harnessIconHtml,
  modelBrandIconHtml,
  resolveModelSelection,
} from "./api.js";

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
  const thumbsHtml = images.length
    ? `<div class="ag-user-attachments">${images
        .map(
          (img) =>
            `<img class="msg-thumb chat-zoomable" src="${esc(img.url)}" alt="${esc(img.name)}" data-path="${esc(img.path)}" title="点击放大查看" loading="lazy" />`
        )
        .join("")}</div>`
    : "";
  const textHtml = cleanText
    ? `<div class="ag-user-msg"><pre class="msg-user-pre">${esc(cleanText)}</pre></div>`
    : "";
  return `<div class="ag-user-row">${thumbsHtml}${textHtml}</div>`;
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
          <div class="ag-step-inline-body">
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

  function stableThreadKey(thread, convId) {
    if (thread && thread.registered && thread.name) return `name:${thread.name}`;
    if (convId) return `id:${convId}`;
    return "";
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

  function saveUiPrefs() {
    try {
      localStorage.setItem(
        UI_PREFS_KEY,
        JSON.stringify({
          sidebarCollapsed: Boolean(state.sidebarCollapsed),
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
    registry: { path: null, exists: false, updated_at: null, threads: [], available_harnesses: ["agy"], ra_enabled: false, error: null },
    adhocThreads: [],
    filterText: typeof savedUiPrefs.filterText === "string" ? savedUiPrefs.filterText : "",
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
    liveTurn: null, // { id, kind, source, prompt, text, focus, checklist: [], traceItems: [], statusText, startedAtMs, stepsOpen, userScrolledSteps }
    elapsedTimer: null,
    streamClose: null,
    replayDone: false,
    activeSnapshotId: null,
    pollTimer: null,
    mode: typeof savedUiPrefs.mode === "string" ? savedUiPrefs.mode : (ctx.meta?.agy?.mode || ""),
    model: ctx.meta?.agy?.model || "",
    effort: "",
    dangerouslySkipPermissions: typeof savedUiPrefs.dangerouslySkipPermissions === "boolean"
      ? savedUiPrefs.dangerouslySkipPermissions
      : Boolean(ctx.meta?.agy?.dangerously_skip_permissions),
    switching: false,
    openPicker: null, // "model" | "effort" | null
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
      const saved = readSelectedThread();
      let initial = null;
      if (saved) {
        if (saved.threadName) {
          initial = list.find((t) => t.name === saved.threadName) || null;
        }
        if (!initial && saved.conversationId) {
          initial = list.find((t) => t.conversation_id === saved.conversationId) || null;
        }
      }
      await selectConversation((initial || list[0]).conversation_id);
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
          }
          return;
        }

        if (type === "chat_end" || type === "unit_end") {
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
            const endedId = state.liveTurn?.id;
            Promise.all([loadTurnsAndSlash(convId), loadThreads()]).then(() => {
              if (!isFailed && state.liveTurn && state.liveTurn.id === endedId && !state.liveTurn.failed) {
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
    if (state.selectedConvId && state.selectedConvId !== convId) {
      saveDraftForCurrent();
      saveAttachmentsForCurrent();
    }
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
    saveSelectedThread(matched);
    state.liveTurn = null;
    state.localNotices = [];
    resetInputHistory();
    restoreDraftForThread(matched, convId);
    restoreAttachmentsForThread(matched, convId);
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
      saveAttachmentsForCurrent();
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
          saveDraftForCurrent();
          const ta = container.querySelector("#chat-input");
          if (ta) {
            ta.value = "";
            autoResizeComposer();
          }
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
    if (executeIfNoArg && item.category === "workbench" && noArgWorkbenchCmd(item.command)) {
      state.draft = item.command;
      state.paletteOpen = false;
      renderSlashPalette();
      sendPrompt();
      return;
    }
    state.draft = `${item.command} `;
    state.paletteOpen = false;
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
            <h3>项目线程</h3>
            <button id="wb-refresh-threads" class="icon-btn" type="button" title="刷新线程列表" aria-label="刷新线程列表">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg>
            </button>
          </div>
          <div class="panel-body stack" style="gap:8px;">
            <input id="wb-thread-filter" class="input" type="text" placeholder="搜索项目名 / 群 / ID..." value="${esc(state.filterText)}" />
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
        </aside>

        <section class="chat-main">
          <div id="chat-header" class="panel-header chat-header"></div>
          <div id="chat-timeline" class="chat-timeline">
            <div class="ag-chat-stream">
              <div id="chat-turns-container"></div>
              <div id="chat-notices-container" class="stack" style="gap:8px; margin-top:10px;"></div>
              <div id="live-turn-box"></div>
            </div>
          </div>
          <div class="ag-composer-wrap">
            <div id="slash-palette" class="slash-palette hidden"></div>
            <div id="composer-busy-banner" class="alert alert-warn hidden" style="margin-bottom:8px;"></div>
            <div class="ag-composer-card">
              <div id="composer-attachments" class="composer-attachments hidden"></div>
              <input id="wb-image-input" type="file" accept="image/png,image/jpeg,image/gif,image/webp,image/bmp" multiple class="hidden" />
              <textarea id="chat-input" rows="1" class="ag-composer-textarea" placeholder="向项目线程提问，空框按 ↑/↓ 切换历史，粘贴截图或输入 / 触发命令（Enter 发送，Shift+Enter 换行）"></textarea>
              <div id="composer-controls" class="ag-composer-bar"></div>
            </div>
          </div>
        </section>
      </div>
    `;

    container.querySelector("#wb-refresh-threads").onclick = () => {
      loadThreads().catch((e) => ctx.toast(e.message, "err"));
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
        if (!state.openPicker) return;
        if (!e.target.closest(".ag-picker-wrap")) {
          state.openPicker = null;
          renderComposerControls();
        }
      });
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && state.openPicker) {
          state.openPicker = null;
          renderComposerControls();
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
      box.innerHTML = `<div class="muted" style="padding:8px;">${state.registry.error ? esc(state.registry.error) : "未找到线程"}</div>`;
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
      html += `<div class="thread-group-label">${esc(gName)} · ${items.length}</div>`;
      for (const item of items) {
        const active = state.selectedThreadName ? item.name === state.selectedThreadName : item.conversation_id === state.selectedConvId;
        const rt = (item.conversation_id === state.selectedConvId ? effectiveRuntime() : item.runtime) || {};
        const isBusy = Boolean(rt.active);
        const dotCls = isBusy ? "status-dot busy" : "status-dot idle";
        const hBadge = item.registered ? harnessBadgeHtml(item.active_harness || "agy") : "";
        const busyTag = isBusy ? `<span class="badge badge-running">${rt.kind === "plan_run" ? "计划中" : "运行"}</span>` : "";
        html += `
          <div class="list-item ${active ? "active" : ""}" data-conv="${esc(item.conversation_id)}" title="${esc(item.conversation_id)}">
            <div style="min-width:0; flex:1;">
              <div class="row" style="gap:6px; flex-wrap:nowrap;">
                <span class="${dotCls}"></span>
                <span style="font-weight:${active ? 600 : 500}; font-size:13px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(item.name)}</span>
              </div>
            </div>
            <div class="row" style="gap:4px; flex-shrink:0;">
              ${busyTag}
              ${hBadge}
            </div>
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
    const toggleBtnHtml = `
      <button id="wb-toggle-sidebar" class="icon-btn" type="button" title="${state.sidebarCollapsed ? "展开侧边栏" : "收起侧边栏"}" aria-label="切换线程侧边栏">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18"/></svg>
      </button>
    `;
    const t = currentThread();
    if (!t) {
      hdr.innerHTML = `<div class="row" style="gap:8px;">${toggleBtnHtml}<span class="muted">请从左侧选择一个项目线程开始对话</span></div>`;
      hdr.querySelector("#wb-toggle-sidebar").onclick = () => {
        state.sidebarCollapsed = !state.sidebarCollapsed;
        saveUiPrefs();
        container.querySelector("#workbench-layout")?.classList.toggle("sidebar-collapsed", state.sidebarCollapsed);
      };
      return;
    }
    const rt = effectiveRuntime();
    let rtPill = "";
    if (rt.active) {
      const label = rt.kind === "plan_run"
        ? `计划执行中${rt.unit_id != null ? ` #${rt.unit_id}` : ""}`
        : `执行中`;
      rtPill = `<span class="badge badge-running"><span class="status-dot busy" style="margin-right:5px;"></span>${esc(label)}</span>`;
    }

    const snap = t.plans_md ? state.projectPlanSnapshots.get(t.plans_md) : null;
    const planBtnLabel = snap && snap.state === "ready"
      ? `PLANS.md (${snap.unit_count})`
      : "PLANS.md";

    const curH = t.active_harness || "agy";
    const lazyNote = curH === "agy" && t.pending_delta_from_seq != null
      ? `<span class="badge badge-paused" title="切回 AGY 后的跨平台历史将在下轮发送时自动带入">待惰性同步</span>`
      : "";

    hdr.innerHTML = `
      <div class="row" style="gap:8px; min-width:0; flex:1; flex-wrap:nowrap;">
        ${toggleBtnHtml}
        <h2 style="white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${esc(t.name)}</h2>
        ${t.group ? `<span class="badge badge-unknown">${esc(t.group)}</span>` : ""}
        ${harnessBadgeHtml(curH)}
        ${lazyNote}
        ${rtPill}
      </div>
      <div class="row" style="gap:6px; flex-wrap:wrap;">
        ${rt.active && rt.kind === "plan_run" && rt.id ? `<button id="wb-jump-run" class="btn btn-sm btn-primary" type="button">查看控制台</button>` : ""}
        ${t.plans_md ? `<button id="wb-import-plans" class="btn btn-sm" type="button">${esc(planBtnLabel)}</button>` : ""}
        <button id="wb-copy-tui" class="btn btn-sm btn-ghost" type="button" title="${esc(t.conversation_id)} · 复制 TUI 命令">复制 TUI</button>
        <button id="wb-reload-turns" class="icon-btn" type="button" title="刷新历史对话" aria-label="刷新历史对话">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg>
        </button>
      </div>
    `;

    hdr.querySelector("#wb-toggle-sidebar").onclick = () => {
      state.sidebarCollapsed = !state.sidebarCollapsed;
      saveUiPrefs();
      container.querySelector("#workbench-layout")?.classList.toggle("sidebar-collapsed", state.sidebarCollapsed);
      renderHeader();
    };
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
      box.innerHTML = '<div class="muted" style="padding:24px 0; text-align:center;">请从左侧选择一个项目线程</div>';
      return;
    }
    if (state.turns.length === 0) {
      box.innerHTML = '<div class="muted" style="padding:36px 0; text-align:center;">该会话暂无历史对话记录，在下方输入内容即可开始。</div>';
    } else {
      box.innerHTML = state.turns
        .map((turn, tIdx) => {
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

          const replyHtml = responseParts.length
            ? `<div class="ag-assistant-msg md-content">${renderMarkdown(responseParts.join("\n\n"))}</div>`
            : "";

          const errHtml = errParts.length
            ? `<div class="alert alert-err" style="margin-top:8px;">${esc(errParts.join("; "))}</div>`
            : "";

          const statusPill = turn.status && turn.status !== "DONE"
            ? `<span class="badge ${turn.status === "ERROR" || turn.status === "CANCELED" ? "badge-failed" : "badge-pending"}">${esc(turn.status)}</span>`
            : "";

          const copyBtnHtml = responseParts.length
            ? `<button class="ag-footer-btn copy-reply-btn" data-turn-idx="${tIdx}" type="button" title="复制回复">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                <span>复制</span>
              </button>`
            : "";

          const showModelText = lastModel && !getHarnessMeta(lastModel);

          return `
            <article class="ag-turn">
              ${renderUserBubbleHtml(userTexts)}
              ${toolsHtml}
              ${replyHtml}
              ${errHtml}
              <div class="ag-turn-footer">
                ${copyBtnHtml}
                ${sourceBadgeHtml(turn.source)}
                ${statusPill}
                <span class="mono" style="font-size:11px;">#${turn.turn_index + 1}</span>
                ${showModelText ? `<span class="mono" style="font-size:11px;">${esc(lastModel)}</span>` : ""}
                <span class="mono" style="font-size:11px;">${esc(formatTime(turn.started_at))}</span>
              </div>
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
    if (!state.liveTurn || state.liveTurn.finished || !state.isVisible) {
      stopElapsedTimer();
      return;
    }
    if (!state.elapsedTimer) {
      state.elapsedTimer = setInterval(() => {
        if (!state.liveTurn || state.liveTurn.finished) {
          stopElapsedTimer();
          return;
        }
        const el = container.querySelector("#live-elapsed-text");
        if (el) {
          const secs = Math.max(0, (Date.now() - (state.liveTurn.startedAtMs || Date.now())) / 1000);
          el.textContent = formatElapsedCompact(secs);
        }
      }, 1000);
    }
  }

  function renderLiveTurn() {
    const box = container.querySelector("#live-turn-box");
    if (!box) return;
    const live = state.liveTurn;
    if (!live) {
      stopElapsedTimer();
      box.innerHTML = "";
      return;
    }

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

    box.innerHTML = `
      <article class="ag-turn ag-live-seamless">
        ${renderUserBubbleHtml(live.prompt)}
        ${activityHtml}
        ${live.text ? `<div class="ag-assistant-msg md-content">${renderMarkdown(live.text)}</div>` : ""}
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
          ? `当前会话正在执行 FFa 计划 (${rt.id})，发送框已锁定以防双进程写冲突；可直接观战或点击下方停止按钮。`
          : `当前对话正在运行中 (${rt.id})，请等待本轮结束或点击下方停止按钮中断。`;
      } else {
        banner.classList.add("hidden");
      }
    }
    if (ta) {
      ta.disabled = !state.selectedConvId;
    }

    const t = currentThread();
    const curH = activeHarness();
    const curHMeta = getHarnessMeta(curH);
    const raReady = Boolean(state.registry.ra_enabled && t && t.registered);
    const hList = availableHarnesses();

    const grouped = groupHarnessModels(state.models, state.supportedEfforts);
    const sel = resolveModelSelection(grouped, state.model, state.effort);
    const defResolved = resDefaultLabel(grouped);
    const modelTriggerLabel = sel.group
      ? sel.group.label
      : (state.model || (defResolved ? `默认 (${defResolved})` : "默认模型"));

    const availableEfforts = sel.group?.kind === "variant_slug"
      ? sel.group.efforts
      : grouped.separateEfforts;
    const hasEffortPicker = availableEfforts.length > 0;
    const effortTriggerLabel = sel.effort ? formatEffortLabel(sel.effort) : "推理: 默认";

    const chevronSvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.65; flex-shrink:0;"><polyline points="6 9 12 15 18 9"/></svg>`;
    const checkSvg = `<svg class="ag-picker-check" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`;

    const harnessPopoverHtml = state.openPicker === "harness" && t && t.registered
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

      const renderEffortSubmenu = (g, isGroupSelected) => {
        const effs = g.efforts || [];
        if (!effs.length) return "";
        const allowDefaultOpt = g.kind !== "variant_slug";
        return `<div class="ag-submenu" role="menu">
          ${allowDefaultOpt ? `<button class="ag-picker-item ${isGroupSelected && !sel.effort ? "active" : ""}" data-model-key="${esc(g.key)}" data-effort-choice="" type="button">
            <span class="ag-picker-item-main"><span class="ag-picker-item-title">默认</span></span>
            ${checkSvg}
          </button>` : ""}
          ${effs.map((lv) => `
            <button class="ag-picker-item ${isGroupSelected && sel.effort === lv ? "active" : ""}" data-model-key="${esc(g.key)}" data-effort-choice="${esc(lv)}" type="button">
              <span class="ag-picker-item-main">
                <span class="ag-picker-item-title">${esc(formatEffortLabel(lv))}</span>
              </span>
              ${checkSvg}
            </button>
          `).join("")}
        </div>`;
      };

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

      // Cascading Antigravity Model Menu (compact catalogs such as agy)
      const orchGroups = filteredGroups.filter((g) => g.label.startsWith("Orchestrator"));
      const renderRows = [];
      let orchEmitted = false;
      for (const g of filteredGroups) {
        if (g.label.startsWith("Orchestrator") && orchGroups.length > 1) {
          if (orchEmitted) continue;
          orchEmitted = true;
          const activeOrch = orchGroups.find((x) => x.key === sel.groupKey) || null;
          const activeOrchTag = activeOrch
            ? `${activeOrch.label.replace(/^Orchestrator\s*\(([^)]+)\)$/, "$1")}${sel.effort ? ` ${formatEffortLabel(sel.effort)}` : ""}`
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
                  return `<div class="ag-cascade-row">
                    <button class="ag-picker-item ${isSel ? "active" : ""}" data-model-key="${esc(og.key)}" type="button">
                      <span class="ag-picker-item-main">
                        <span class="ag-picker-item-title">${esc(shortVariant)}${isSel && sel.effort ? `<span class="ag-model-effort-tag">${esc(formatEffortLabel(sel.effort))}</span>` : ""}</span>
                      </span>
                      <span class="ag-row-tail">${isSel ? checkSvg : ""}${og.efforts.length ? rightArrow : ""}</span>
                    </button>
                    ${renderEffortSubmenu(og, isSel)}
                  </div>`;
                }).join("")}
              </div>
            </div>
          `);
          continue;
        }

        const isSel = sel.groupKey === g.key;
        const shownEff = isSel ? sel.effort : (g.kind === "variant_slug" ? (g.efforts.includes("medium") ? "medium" : g.defaultEffort) : "");
        renderRows.push(`
          <div class="ag-cascade-row">
            <button class="ag-picker-item ${isSel ? "active" : ""}" data-model-key="${esc(g.key)}" type="button">
              ${brandIcon(g)}
              <span class="ag-picker-item-main">
                <span class="ag-picker-item-title">${esc(g.label)}${shownEff ? `<span class="ag-model-effort-tag">${esc(formatEffortLabel(shownEff))}</span>` : ""}</span>
              </span>
              <span class="ag-row-tail">${isSel ? checkSvg : ""}${g.efforts.length ? rightArrow : ""}</span>
            </button>
            ${renderEffortSubmenu(g, isSel)}
          </div>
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

    const effortPopoverHtml = state.openPicker === "effort" && hasEffortPicker
      ? `<div id="wb-effort-popover" class="ag-picker-popover compact" role="listbox" aria-label="选择推理强度">
          <div class="ag-picker-title">推理强度</div>
          <div class="ag-picker-list">
            ${sel.group?.kind !== "variant_slug" ? `<button class="ag-picker-item ${!sel.effort ? "active" : ""}" data-effort-val="" type="button">
              <span class="ag-picker-item-main">
                <span class="ag-picker-item-title">默认</span>
                <span class="ag-picker-item-sub">跟随 CLI 默认配置</span>
              </span>
              ${checkSvg}
            </button>` : ""}
            ${availableEfforts.map((lv) => `
              <button class="ag-picker-item ${sel.effort === lv ? "active" : ""}" data-effort-val="${esc(lv)}" type="button">
                <span class="ag-picker-item-main">
                  <span class="ag-picker-item-title">${esc(formatEffortLabel(lv))}</span>
                  ${EFFORT_HINTS[lv] ? `<span class="ag-picker-item-sub">${esc(EFFORT_HINTS[lv])}</span>` : ""}
                </span>
                ${checkSvg}
              </button>
            `).join("")}
          </div>
        </div>`
      : "";

    bar.innerHTML = `
      <div class="ag-composer-left">
        <button id="wb-attach-img-btn" class="ag-plus-btn" type="button" title="上传或粘贴图片" aria-label="上传图片" ${!state.selectedConvId || state.uploadingImages ? "disabled" : ""}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
        </button>
        ${t && t.registered ? `
        <div class="ag-picker-wrap">
          <button id="wb-harness-trigger" class="ag-picker-trigger ag-harness-trigger" type="button" aria-expanded="${state.openPicker === "harness" ? "true" : "false"}" ${isBusy || state.switching || !raReady ? "disabled" : ""} title="${raReady ? `切换执行引擎：${curHMeta ? curHMeta.label : curH}` : "未启用 Ra 多 Harness 配置"}" aria-label="切换执行引擎">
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
        ${hasEffortPicker ? `
        <div class="ag-picker-wrap">
          <button id="wb-effort-trigger" class="ag-picker-trigger" type="button" aria-expanded="${state.openPicker === "effort" ? "true" : "false"}" title="选择推理强度">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.7; flex-shrink:0;"><path d="M12 3l1.6 4.1L18 8.7l-4.4 1.6L12 14.4l-1.6-4.1L6 8.7l4.4-1.6z"/></svg>
            <span class="ag-picker-trigger-label">${esc(effortTriggerLabel)}</span>
            ${chevronSvg}
          </button>
          ${effortPopoverHtml}
        </div>
        ` : ""}
      </div>
      <div class="ag-composer-right">
        <select id="wb-mode-select" class="ag-pill-select" title="执行模式">
          <option value="" ${state.mode === "" ? "selected" : ""}>默认模式</option>
          <option value="plan" ${state.mode === "plan" ? "selected" : ""}>Plan (只读)</option>
          <option value="auto" ${state.mode === "auto" ? "selected" : ""}>Auto</option>
          <option value="accept-edits" ${state.mode === "accept-edits" ? "selected" : ""}>Accept Edits</option>
        </select>
        <label class="ag-perm-chip" title="headless 模式无交互弹窗；plan 只读模式一般无需勾选，授权执行读写或 SSH 任务时按需勾选">
          <input id="wb-skip-perms" type="checkbox" ${state.dangerouslySkipPermissions ? "checked" : ""} />
          <span>跳过权限</span>
        </label>
        <button id="wb-help-btn" class="btn btn-sm btn-ghost" type="button" title="查看命令与技能">/help</button>
        ${isBusy ? `<button id="wb-stop-btn" class="ag-stop-btn" type="button" title="发送 SIGINT 中断当前执行"><svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>停止</button>` : ""}
        <button id="wb-send-btn" class="ag-send-btn" type="button" title="发送消息 (Enter)" aria-label="发送消息" ${!state.selectedConvId || isBusy || state.uploadingImages || state.switching ? "disabled" : ""}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>
        </button>
      </div>
    `;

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
        switchThreadHarness(nextH).catch((err) => {
          ctx.toast(err.message, "err");
          renderComposerControls();
        });
      };
    });

    bar.querySelector("#wb-mode-select").onchange = (e) => {
      state.mode = e.target.value;
      if (state.mode === "plan") {
        state.dangerouslySkipPermissions = false;
        saveUiPrefs();
        renderComposerControls();
      } else {
        saveUiPrefs();
      }
    };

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

    const effTrig = bar.querySelector("#wb-effort-trigger");
    if (effTrig) {
      effTrig.onclick = (e) => {
        e.stopPropagation();
        state.openPicker = state.openPicker === "effort" ? null : "effort";
        renderComposerControls();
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
        const hasExplicitEff = Object.prototype.hasOwnProperty.call(itemBtn.dataset, "effortChoice");
        const desiredEff = hasExplicitEff
          ? (itemBtn.dataset.effortChoice || "")
          : (sel.effort || state.effort || "");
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

    bar.querySelectorAll("[data-effort-val]").forEach((itemBtn) => {
      itemBtn.onclick = (e) => {
        e.stopPropagation();
        const nextEff = itemBtn.dataset.effortVal || "";
        const composed = composeModelSelection(grouped, sel.groupKey, nextEff);
        state.model = composed.model;
        state.effort = composed.effort;
        state.openPicker = null;
        writePref(MODEL_PREF_KEY, curH, state.model);
        if (grouped.separateEfforts.length > 0) {
          writePref(EFFORT_PREF_KEY, curH, state.effort);
        }
        renderComposerControls();
      };
    });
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
          ctx.toast(res.signal_sent ? "已发送 SIGINT 中断当前执行" : "当前无活动子进程可中断", res.signal_sent ? "ok" : "err");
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
      syncElapsedTimer();
    },
    onDeactivate() {
      state.isVisible = false;
      stopPolling();
      stopElapsedTimer();
    },
    selectConversation,
  };
}
