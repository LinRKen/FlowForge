export async function apiFetch(url, options = {}) {
  const opts = {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  };
  if (opts.body && typeof opts.body !== "string") {
    opts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(url, opts);
  const text = await resp.text();
  let data = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { raw: text };
    }
  }
  if (!resp.ok) {
    const err = new Error(data.error || `${resp.status} ${resp.statusText}`);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

export function connectRunStream(runId, { onEvent, onError }) {
  const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/stream`);
  es.onmessage = (msg) => {
    try {
      const parsed = JSON.parse(msg.data);
      onEvent(parsed);
    } catch {
      // ignore unparseable frame
    }
  };
  es.onerror = (err) => {
    if (onError) onError(err);
  };
  return () => es.close();
}

export function connectConversationStream(convId, { onEvent, onError }) {
  const es = new EventSource(`/api/conversations/${encodeURIComponent(convId)}/stream`);
  es.onmessage = (msg) => {
    try {
      const parsed = JSON.parse(msg.data);
      onEvent(parsed);
    } catch {
      // ignore unparseable frame
    }
  };
  es.onerror = (err) => {
    if (onError) onError(err);
  };
  return () => es.close();
}

export function connectRoomStream(roomId, { onEvent, onError }) {
  const es = new EventSource(`/api/rooms/${encodeURIComponent(roomId)}/stream`);
  es.onmessage = (msg) => {
    try {
      const parsed = JSON.parse(msg.data);
      onEvent(parsed);
    } catch {
      // ignore unparseable frame
    }
  };
  es.onerror = (err) => {
    if (onError) onError(err);
  };
  return () => es.close();
}

export function esc(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export const MODEL_PREF_KEY = "ffa_model_by_harness_v1";
export const EFFORT_PREF_KEY = "ffa_effort_by_harness_v1";

export function readPrefMap(key) {
  try {
    const raw = localStorage.getItem(key);
    const obj = raw ? JSON.parse(raw) : {};
    return obj && typeof obj === "object" ? obj : {};
  } catch {
    return {};
  }
}

export function writePrefEntry(key, harness, value) {
  const h = String(harness || "").trim().toLowerCase();
  if (!h) return;
  try {
    const cur = readPrefMap(key);
    if (value) cur[h] = value;
    else delete cur[h];
    localStorage.setItem(key, JSON.stringify(cur));
  } catch {
    // ignore storage quota errors
  }
}

export const HARNESS_META = {
  agy: { key: "agy", label: "Antigravity", icon: "/static/icons/antigravity.svg", invertDark: false },
  codex: { key: "codex", label: "Codex (OpenAI)", icon: "/static/icons/openai.svg", invertDark: true },
  claude: { key: "claude", label: "Claude Code", icon: "/static/icons/claude.svg", invertDark: false },
  kimi: { key: "kimi", label: "Kimi", icon: "/static/icons/kimi.svg", invertDark: true },
  deepseek: { key: "deepseek", label: "DeepSeek", icon: "/static/icons/deepseek.svg", invertDark: false },
};

const HARNESS_ALIASES = {
  agy: "agy",
  codex: "codex",
  "deepseek-codex": "codex",
  claude: "claude",
  claude_code: "claude",
  "deepseek-cc": "claude",
  kimi: "kimi",
  deepseek: "deepseek",
  deepseek_dsh: "deepseek",
  dsh: "deepseek",
};

export function getHarnessMeta(harness) {
  const norm = String(harness || "").trim().toLowerCase();
  if (!norm) return null;
  const canonical = HARNESS_ALIASES[norm];
  return canonical ? HARNESS_META[canonical] : null;
}

export function harnessIconHtml(harness, { size = 15, className = "" } = {}) {
  const meta = getHarnessMeta(harness);
  if (!meta) return "";
  const invCls = meta.invertDark ? "harness-icon-invert-dark" : "";
  const extraCls = className ? ` ${className}` : "";
  return `<img class="harness-icon ${invCls}${extraCls}" src="${meta.icon}" width="${size}" height="${size}" alt="${esc(meta.label)}" title="${esc(meta.label)}" loading="lazy" />`;
}

export function harnessBadgeHtml(harness, fallback = "") {
  const raw = String(harness || fallback || "").trim();
  if (!raw) return "";
  const meta = getHarnessMeta(raw);
  if (meta) {
    return `<span class="harness-icon-badge" title="${esc(meta.label)} (${esc(raw)})" aria-label="${esc(meta.label)}">${harnessIconHtml(raw, { size: 15 })}</span>`;
  }
  return `<span class="badge badge-unknown">${esc(raw)}</span>`;
}

export function modelBrandIconHtml(modelKey, { size = 15 } = {}) {
  const k = String(modelKey || "").trim().toLowerCase();
  let src = "";
  let alt = "";
  let inv = false;
  if (k.includes("orchestrator")) {
    src = "/static/icons/antigravity.svg";
    alt = "Antigravity";
  } else if (k.includes("claude")) {
    src = "/static/icons/claude.svg";
    alt = "Claude";
  } else if (k.includes("gemini")) {
    src = "/static/icons/gemini.svg";
    alt = "Gemini";
  } else if (k.includes("deepseek") || k.includes("dsh")) {
    src = "/static/icons/deepseek.svg";
    alt = "DeepSeek";
  } else if (k.includes("kimi")) {
    src = "/static/icons/kimi.svg";
    alt = "Kimi";
    inv = true;
  } else if (k.includes("gpt") || k.includes("codex") || /\bo[134]\b/.test(k)) {
    src = "/static/icons/openai.svg";
    alt = "OpenAI";
    inv = true;
  }
  if (!src) return `<span class="ag-model-icon"></span>`;
  return `<span class="ag-model-icon"><img class="harness-icon ${inv ? "harness-icon-invert-dark" : ""}" src="${src}" width="${size}" height="${size}" alt="${esc(alt)}" /></span>`;
}

export function allThreadSessionIds(thread) {
  const ids = new Set();
  if (!thread || typeof thread !== "object") return ids;
  if (thread.conversation_id) ids.add(String(thread.conversation_id));
  const bindings = thread.bindings && typeof thread.bindings === "object" ? thread.bindings : {};
  for (const b of Object.values(bindings)) {
    if (b && typeof b === "object" && b.session_id) {
      ids.add(String(b.session_id));
    }
  }
  return ids;
}

export const EFFORT_ORDER = ["low", "medium", "high", "xhigh"];
export const EFFORT_LABELS = {
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra High",
};
export const EFFORT_HINTS = {
  low: "快速",
  medium: "均衡",
  high: "深度",
  xhigh: "极致",
};

const TRAILING_VARIANT_SLUG_RE = /-(low|medium|high|xhigh)$/i;
const TRAILING_VARIANT_LABEL_RE = /\s*\((Low|Medium|High|XHigh)\)\s*$/i;

export function formatEffortLabel(level) {
  const k = String(level || "").trim().toLowerCase();
  return EFFORT_LABELS[k] || String(level || "");
}

function sortEfforts(efforts) {
  const rank = (e) => {
    const idx = EFFORT_ORDER.indexOf(String(e).toLowerCase());
    return idx === -1 ? 99 : idx;
  };
  return Array.from(new Set(efforts.map((e) => String(e).toLowerCase()))).sort((a, b) => rank(a) - rank(b));
}

export function groupHarnessModels(items, supportedEfforts = []) {
  const rawItems = Array.isArray(items) ? items : [];
  const cleanEfforts = sortEfforts(Array.isArray(supportedEfforts) ? supportedEfforts : []);

  // Group effort-suffixed slugs (e.g. gemini-4-neon-{low,medium,high,xhigh}, claude-opus-5-5-{low,medium,high})
  const buckets = new Map();
  const order = [];
  for (const m of rawItems) {
    const slug = String(m?.slug || m?.id || "").trim();
    if (!slug) continue;
    const rawLabel = String(m?.label || slug);
    const match = cleanEfforts.length === 0 || !slug.includes("/") ? slug.match(TRAILING_VARIANT_SLUG_RE) : null;
    const baseKey = match ? slug.slice(0, -match[0].length) : slug;
    const effort = match ? match[1].toLowerCase() : null;
    if (!buckets.has(baseKey)) {
      buckets.set(baseKey, []);
      order.push(baseKey);
    }
    buckets.get(baseKey).push({ slug, label: rawLabel, effort });
  }

  const groups = [];
  let hasVariantSlugs = false;
  for (const baseKey of order) {
    const entries = buckets.get(baseKey);
    const variantEntries = entries.filter((e) => Boolean(e.effort));
    const distinctEfforts = sortEfforts(variantEntries.map((e) => e.effort));
    if (variantEntries.length >= 2 && distinctEfforts.length >= 2) {
      hasVariantSlugs = true;
      const variants = {};
      for (const e of variantEntries) {
        if (!variants[e.effort]) variants[e.effort] = e.slug;
      }
      const sampleLabel = variantEntries[0].label;
      const baseLabel = sampleLabel.replace(TRAILING_VARIANT_LABEL_RE, "").trim() || baseKey;
      const defaultEffort = variants.high ? "high" : (variants.medium ? "medium" : distinctEfforts[0]);
      groups.push({
        key: baseKey,
        label: baseLabel,
        kind: "variant_slug",
        variants,
        efforts: distinctEfforts,
        defaultEffort,
      });
    } else {
      for (const e of entries) {
        groups.push({
          key: e.slug,
          label: e.label,
          kind: cleanEfforts.length > 0 ? "separate_effort" : "single",
          slug: e.slug,
          efforts: cleanEfforts.length > 0 ? [...cleanEfforts] : [],
        });
      }
    }
  }

  return { groups, hasVariantSlugs, separateEfforts: [...cleanEfforts] };
}

export function resolveModelSelection(grouped, rawModelSlug, rawEffort = "") {
  const model = String(rawModelSlug || "").trim();
  const effort = String(rawEffort || "").trim().toLowerCase();
  const gList = grouped?.groups || [];
  const sepEffs = grouped?.separateEfforts || [];

  if (!model) {
    return {
      groupKey: "",
      group: null,
      effort: sepEffs.length ? effort : "",
      resolvedModel: "",
      resolvedEffort: sepEffs.length ? effort : "",
    };
  }

  for (const g of gList) {
    if (g.kind === "variant_slug") {
      for (const [eff, slug] of Object.entries(g.variants)) {
        if (slug === model) {
          return {
            groupKey: g.key,
            group: g,
            effort: eff,
            resolvedModel: slug,
            resolvedEffort: "",
          };
        }
      }
      if (g.key === model) {
        const eff = g.variants[effort] ? effort : g.defaultEffort;
        return {
          groupKey: g.key,
          group: g,
          effort: eff,
          resolvedModel: g.variants[eff],
          resolvedEffort: "",
        };
      }
    } else if (g.slug === model) {
      return {
        groupKey: g.key,
        group: g,
        effort: g.kind === "separate_effort" ? effort : "",
        resolvedModel: g.slug,
        resolvedEffort: g.kind === "separate_effort" ? effort : "",
      };
    }
  }

  return {
    groupKey: model,
    group: null,
    effort: sepEffs.length ? effort : "",
    resolvedModel: model,
    resolvedEffort: sepEffs.length ? effort : "",
  };
}

export function composeModelSelection(grouped, groupKey, desiredEffort = "") {
  const key = String(groupKey || "").trim();
  const desired = String(desiredEffort || "").trim().toLowerCase();
  const sepEffs = grouped?.separateEfforts || [];
  if (!key) {
    const eff = sepEffs.includes(desired) ? desired : "";
    return { model: "", effort: eff, activeEffort: eff };
  }
  const g = (grouped?.groups || []).find((x) => x.key === key) || null;
  if (!g) {
    const eff = sepEffs.includes(desired) ? desired : "";
    return { model: key, effort: eff, activeEffort: eff };
  }
  if (g.kind === "variant_slug") {
    const eff = g.variants[desired] ? desired : g.defaultEffort;
    return { model: g.variants[eff], effort: "", activeEffort: eff };
  }
  if (g.kind === "separate_effort") {
    const eff = g.efforts.includes(desired) ? desired : "";
    return { model: g.slug, effort: eff, activeEffort: eff };
  }
  return { model: g.slug, effort: "", activeEffort: "" };
}

export function readModelEffortSelection(modelSelect, effortSelect, effortWrap = null) {
  const grouped = modelSelect?._groupedModels || null;
  const rawKey = modelSelect ? modelSelect.value : "";
  const rawEff = effortSelect ? effortSelect.value : "";
  if (grouped) {
    const res = composeModelSelection(grouped, rawKey, rawEff);
    return {
      model: res.model || null,
      effort: res.effort || null,
    };
  }
  const wrapVisible = effortSelect && (!effortWrap || !effortWrap.classList.contains("hidden"));
  return {
    model: rawKey || null,
    effort: wrapVisible && rawEff ? rawEff : null,
  };
}

export async function syncModelEffortSelects({
  harness,
  modelSelect,
  effortSelect,
  effortWrap,
  defaultLabel = "默认配置",
  preferredModel = null,
  preferredEffort = null,
}) {
  const h = String(harness || "agy").trim().toLowerCase() || "agy";
  const seq = String(Number(modelSelect?.dataset.reqSeq || "0") + 1);
  if (modelSelect) modelSelect.dataset.reqSeq = seq;

  let data = { items: [], supported_efforts: [], default_model: null };
  try {
    data = await apiFetch(`/api/harnesses/models?harness=${encodeURIComponent(h)}`);
  } catch {
    // fallback cleanly with empty model list
  }
  if (modelSelect && modelSelect.dataset.reqSeq !== seq) return null;

  const items = Array.isArray(data.items) ? data.items : [];
  const efforts = Array.isArray(data.supported_efforts) ? data.supported_efforts : [];
  const grouped = groupHarnessModels(items, efforts);
  const rawSavedModel = preferredModel ?? readPrefMap(MODEL_PREF_KEY)[h] ?? data.default_model ?? "";
  const rawSavedEff = preferredEffort ?? readPrefMap(EFFORT_PREF_KEY)[h] ?? "";
  let current = resolveModelSelection(grouped, rawSavedModel, rawSavedEff);

  if (modelSelect) {
    modelSelect._groupedModels = grouped;
    const defGroup = data.default_model ? resolveModelSelection(grouped, data.default_model, "") : null;
    const defHint = defGroup?.group ? defGroup.group.label : data.default_model;
    const opts = [`<option value="">${esc(defaultLabel)}${defHint ? ` (${esc(defHint)})` : ""}</option>`];
    const seen = new Set([""]);
    for (const g of grouped.groups) {
      if (!g.key || seen.has(g.key)) continue;
      seen.add(g.key);
      opts.push(`<option value="${esc(g.key)}">${esc(g.label)}</option>`);
    }
    if (current.groupKey && !seen.has(current.groupKey)) {
      opts.push(`<option value="${esc(current.groupKey)}">${esc(current.groupKey)}</option>`);
    }
    modelSelect.innerHTML = opts.join("");
    modelSelect.value = current.groupKey || "";
  }

  const syncEffortUi = (desiredEff) => {
    if (!effortSelect) return;
    const wrap = effortWrap || effortSelect.closest(".effort-wrap") || effortSelect;
    const gKey = modelSelect ? modelSelect.value : current.groupKey;
    const composed = composeModelSelection(grouped, gKey, desiredEff);
    const chosenGroup = grouped.groups.find((x) => x.key === gKey) || null;
    const list = chosenGroup && chosenGroup.kind === "variant_slug"
      ? chosenGroup.efforts
      : grouped.separateEfforts;

    if (list.length > 0) {
      const hasDefaultOpt = !(chosenGroup && chosenGroup.kind === "variant_slug");
      const effOpts = hasDefaultOpt ? [`<option value="">推理：默认</option>`] : [];
      for (const lv of list) {
        effOpts.push(`<option value="${esc(lv)}">${esc(formatEffortLabel(lv))}</option>`);
      }
      effortSelect.innerHTML = effOpts.join("");
      effortSelect.value = composed.activeEffort || (hasDefaultOpt ? "" : list[0]);
      if (wrap && wrap.classList) wrap.classList.remove("hidden");
      if (wrap && wrap.style && wrap !== effortSelect) wrap.style.display = "";
    } else {
      effortSelect.innerHTML = `<option value="">推理：默认</option>`;
      effortSelect.value = "";
      if (wrap && wrap.classList) wrap.classList.add("hidden");
    }

    writePrefEntry(MODEL_PREF_KEY, h, composed.model);
    if (grouped.separateEfforts.length > 0) {
      writePrefEntry(EFFORT_PREF_KEY, h, composed.effort);
    }
  };

  if (effortSelect) {
    syncEffortUi(current.effort);
    effortSelect.onchange = () => {
      syncEffortUi(effortSelect.value);
    };
  }
  if (modelSelect) {
    modelSelect.onchange = () => {
      const desired = effortSelect ? effortSelect.value : current.effort;
      if (effortSelect) {
        syncEffortUi(desired);
      } else {
        const composed = composeModelSelection(grouped, modelSelect.value, "");
        writePrefEntry(MODEL_PREF_KEY, h, composed.model);
      }
    };
  }
  return data;
}
