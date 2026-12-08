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

export function harnessBadgeHtml(harness, fallback = "") {
  const h = String(harness || fallback || "").trim().toLowerCase();
  if (!h) return "";
  const safeCls = h.replace(/[^a-z0-9_-]/g, "");
  return `<span class="badge badge-harness badge-harness-${safeCls}">${esc(h)}</span>`;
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
  const savedModel = preferredModel ?? readPrefMap(MODEL_PREF_KEY)[h] ?? data.default_model ?? "";
  if (modelSelect) {
    const opts = [`<option value="">${esc(defaultLabel)}${data.default_model ? ` (${esc(data.default_model)})` : ""}</option>`];
    const seen = new Set([""]);
    for (const m of items) {
      const slug = m.slug || m.id || "";
      if (!slug || seen.has(slug)) continue;
      seen.add(slug);
      const lbl = m.label && m.label !== slug ? `${m.label} (${slug})` : slug;
      opts.push(`<option value="${esc(slug)}">${esc(lbl)}</option>`);
    }
    if (savedModel && !seen.has(savedModel)) {
      opts.push(`<option value="${esc(savedModel)}">${esc(savedModel)}</option>`);
    }
    modelSelect.innerHTML = opts.join("");
    modelSelect.value = savedModel || "";
    modelSelect.onchange = () => writePrefEntry(MODEL_PREF_KEY, h, modelSelect.value);
  }

  const efforts = Array.isArray(data.supported_efforts) ? data.supported_efforts : [];
  if (effortSelect) {
    const wrap = effortWrap || effortSelect.closest(".effort-wrap") || effortSelect;
    if (efforts.length > 0) {
      const savedEff = preferredEffort ?? readPrefMap(EFFORT_PREF_KEY)[h] ?? "";
      const effOpts = [`<option value="">推理：默认</option>`].concat(
        efforts.map((lv) => `<option value="${esc(lv)}">${esc(lv)}</option>`)
      );
      effortSelect.innerHTML = effOpts.join("");
      effortSelect.value = efforts.includes(savedEff) ? savedEff : "";
      effortSelect.onchange = () => writePrefEntry(EFFORT_PREF_KEY, h, effortSelect.value);
      if (wrap && wrap.classList) wrap.classList.remove("hidden");
      if (wrap && wrap.style && wrap !== effortSelect) wrap.style.display = "";
    } else {
      effortSelect.innerHTML = `<option value="">推理：默认</option>`;
      effortSelect.value = "";
      if (wrap && wrap.classList) wrap.classList.add("hidden");
    }
  }
  return data;
}
