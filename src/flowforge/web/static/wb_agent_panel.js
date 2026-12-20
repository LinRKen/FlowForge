import { apiFetch, composeModelSelection, esc, formatEffortLabel, getHarnessMeta, groupHarnessModels, resolveModelSelection } from "./api.js";

const SUGGESTED_MODELS = { lead: "relaxycode/gpt-6.3-astra", owner: "relaxycode/gpt-6.2-sol" };
const EFFORT_LABELS = { "": "默认", low: "低", medium: "中", high: "高", xhigh: "极高" };
const roleLabel = (role) => role === "lead" ? "Lead" : "Owner";
const effortLabel = (value) => EFFORT_LABELS[value] || formatEffortLabel(value);

function option(value, label, selected) {
  return `<option value="${esc(value)}"${value === selected ? " selected" : ""}>${esc(label)}</option>`;
}

function runtimeForm(harnesses, harness, { role = "", member = "", archived }) {
  const choices = [...new Set([...harnesses, harness])];
  return `<form class="wb-agent-runtime-form" data-role="${role}" data-member="${esc(member)}">
    <div class="wb-agent-fields">
      <label>执行引擎<select class="input" name="harness" ${archived ? "disabled" : ""}>${choices.map((h) => option(h, getHarnessMeta(h)?.label || h, harness)).join("")}</select></label>
      <label>模型<select class="input" name="model" disabled></select></label>
    </div>
    <div class="wb-agent-effort" hidden>
      <div class="wb-agent-effort-heading"><span>推理强度</span><strong></strong></div>
      <input name="effort" type="range" min="0" step="1" aria-label="推理强度">
      <div class="wb-agent-effort-ticks" aria-hidden="true"></div>
    </div>
    <div class="wb-agent-actions">
      <span class="muted" role="status"></span>
      ${archived || role ? "" : '<button class="btn btn-sm" type="submit" disabled>保存</button>'}
    </div>
  </form>`;
}

function bindRuntimeForm(form, { saved, initial, room, archived, loadCatalog, onSave }) {
  const { harness, model, effort: slider } = form.elements;
  const effortBox = slider.parentElement;
  const label = effortBox.querySelector("strong");
  const ticks = effortBox.querySelector(".wb-agent-effort-ticks");
  const status = form.querySelector("[role=status]");
  const submit = form.querySelector("[type=submit]");
  let grouped;
  let stops = [""];
  let request = 0;
  let saving = false;
  let loadedRuntime;
  const role = form.dataset.role;
  const currentEffort = () => stops[Number(slider.value)] || "";

  function showEffort() {
    label.textContent = effortLabel(currentEffort());
    slider.setAttribute("aria-valuetext", label.textContent);
  }

  function setEffort(desired) {
    const group = grouped.groups.find(({ key }) => key === model.value);
    const variant = group?.kind === "variant_slug";
    const levels = variant ? group.efforts : grouped.separateEfforts;
    stops = variant ? levels : ["", ...levels];
    effortBox.hidden = levels.length === 0;
    slider.disabled = archived || stops.length < 2;
    slider.max = String(stops.length - 1);
    const active = composeModelSelection(grouped, model.value, desired).activeEffort;
    slider.value = String(Math.max(0, stops.indexOf(active)));
    ticks.innerHTML = stops.map((level) => `<span>${esc(effortLabel(level))}</span>`).join("");
    showEffort();
  }

  function readRuntime() {
    const { model: modelId, effort } = composeModelSelection(grouped, model.value, currentEffort());
    return { harness: harness.value, model: modelId, effort };
  }

  function showRetry(message, retryAction) {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn btn-sm";
    retry.textContent = "重试";
    retry.onclick = retryAction;
    status.replaceChildren(document.createTextNode(message + " "), retry);
  }

  async function refreshCatalog({ apply = false } = {}) {
    const h = harness.value;
    const sequence = ++request;
    grouped = null;
    model.disabled = true;
    effortBox.hidden = true;
    if (submit) submit.disabled = true;
    status.textContent = "正在读取模型…";
    model.innerHTML = option("", "加载中…", "");
    try {
      const catalog = await loadCatalog(h);
      if (sequence !== request) return;
      grouped = groupHarnessModels(catalog.items, catalog.supported_efforts);
      const pref = initial.harness === h ? initial : null;
      const defaultModel = room.model_by_harness?.[h] || catalog.default_model;
      const defaultLabel = resolveModelSelection(grouped, defaultModel).group?.label || defaultModel;
      const effort = pref?.effort ?? (!saved || saved.harness === h ? room.effort_by_harness?.[h] : "");
      const current = resolveModelSelection(grouped, pref?.model, effort);
      const choices = new Map([["", defaultLabel ? `默认 · ${defaultLabel}` : "默认模型"]]);
      for (const group of grouped.groups) choices.set(group.key, group.label);
      if (current.groupKey && !choices.has(current.groupKey)) choices.set(current.groupKey, current.groupKey);
      model.innerHTML = [...choices].map(([key, label]) => option(key, label, current.groupKey)).join("");
      setEffort(current.effort);
      model.disabled = archived;
      if (submit) submit.disabled = false;
      status.textContent = "";
    } catch {
      if (sequence !== request) return;
      model.innerHTML = option("", "模型列表暂不可用", "");
      showRetry(apply ? "执行引擎尚未保存。" : "", () => refreshCatalog({ apply }));
      return;
    }
    if (apply) {
      await saveRuntime();
    } else if (role) {
      loadedRuntime = JSON.stringify(readRuntime());
    }
  }

  async function saveRuntime() {
    if (!grouped || archived || saving) return;
    const runtime = readRuntime();
    const serialized = JSON.stringify(runtime);
    if (role && serialized === loadedRuntime) {
      status.textContent = "";
      return;
    }
    const target = role ? { role } : { member: form.dataset.member };
    const controls = [harness, model, slider, submit].filter(Boolean);
    const disabled = controls.map((control) => control.disabled);
    const focused = controls.includes(document.activeElement) ? document.activeElement : null;
    if (role && focused?.name) form.dataset.restoreFocus = focused.name;
    saving = true;
    controls.forEach((control) => { control.disabled = true; });
    status.textContent = "正在保存…";
    try {
      if (await onSave({ ...target, runtime })) {
        loadedRuntime = serialized;
        status.textContent = "";
      } else {
        showRetry("更改尚未保存。", saveRuntime);
      }
    } finally {
      saving = false;
      controls.forEach((control, index) => { control.disabled = disabled[index]; });
      delete form.dataset.restoreFocus;
      if (focused?.isConnected && document.activeElement === document.body) focused.focus({ preventScroll: true });
    }
  }

  harness.onchange = () => refreshCatalog({ apply: Boolean(role) });
  model.onchange = () => {
    setEffort(currentEffort());
    if (role) saveRuntime();
  };
  slider.oninput = showEffort;
  if (role) slider.onchange = saveRuntime;
  form.onsubmit = (event) => {
    event.preventDefault();
    if (!role) saveRuntime();
  };
  return refreshCatalog();
}

export function createRoomAgentPanel() {
  const catalogs = new Map();
  function loadCatalog(harness) {
    if (!catalogs.has(harness)) {
      catalogs.set(harness, apiFetch(`/api/harnesses/models?harness=${encodeURIComponent(harness)}`).catch((error) => {
        catalogs.delete(harness);
        throw error;
      }));
    }
    return catalogs.get(harness);
  }

  return function renderRoomAgentPanel(panel, { room, spec, harnesses, onClose, onSave }) {
    const { room_id: id, lead, co_leads: coLeads = [], members = [] } = room;
    const roles = room.role_runtime || {};
    const overrides = room.member_runtime_overrides || {};
    const title = room.title || id;
    const goal = room.goal || spec?.goal || "尚未填写群目标";
    const archived = room.status === "archived";
    const signature = JSON.stringify([id, title, goal, archived, lead, coLeads, members, roles, overrides, room.model_by_harness, room.effort_by_harness, harnesses]);
    if (panel.dataset.agentSignature === signature) return;
    const sameRoom = panel.dataset.agentRoom === id;
    const savingForm = sameRoom && panel.querySelector("form[data-restore-focus]");
    const focusRole = savingForm?.dataset?.role;
    const focusName = savingForm?.dataset?.restoreFocus;
    const openGroups = new Set(sameRoom ? [...panel.querySelectorAll("details[open]")].map((el) => el.dataset.role) : []);
    const scroll = sameRoom ? panel.querySelector("[data-agent-page=agents]")?.scrollTop : 0;
    const activeTab = (sameRoom && panel.querySelector("[data-agent-tab].is-active")?.dataset.agentTab) || "agents";
    panel.dataset.agentSignature = signature;
    panel.dataset.agentRoom = id;

    const leads = [...new Set([lead, ...coLeads].filter(Boolean))];
    const owners = members.filter((name) => !leads.includes(name));
    const suggested = (role) => ({ harness: "codex", model: SUGGESTED_MODELS[role] });
    function renderGroup(role, names) {
      if (!names.length) return "";
      const primary = roles[role] || suggested(role);
      return `<section class="wb-agent-group" aria-label="${roleLabel(role)} 统一设置">
        <div class="wb-agent-group-title"><h3>${roleLabel(role)}${role === "lead" ? " <small>含协作 Lead</small>" : ""}</h3><span>${names.length} 个线程</span></div>
        ${runtimeForm(harnesses, primary.harness, { role, archived })}
        <details class="wb-agent-threads" data-role="${role}"${openGroups.has(role) ? " open" : ""}>
          <summary>线程单独设置</summary>
          <div class="wb-agent-list">${names.map((name) => `<article class="wb-agent-row">
            <div class="wb-agent-row-heading"><strong>${esc(name)}</strong><span>${overrides[name] ? "单独配置" : roles[role] ? "跟随角色" : "尚未配置"}</span></div>
            ${runtimeForm(harnesses, (overrides[name] || primary).harness, { member: name, archived })}
          </article>`).join("")}</div>
        </details>
      </section>`;
    }

    panel.innerHTML = `<header class="wb-agent-panel-header"><div><strong>${esc(title)}</strong><div class="muted">${members.length} 个线程</div></div><button class="icon-btn" type="button" data-close-agent-panel aria-label="关闭">×</button></header>
      <nav class="wb-agent-panel-tabs" aria-label="群信息"><button type="button" data-agent-tab="agents">Agent 管理</button><button type="button" data-agent-tab="overview">概览</button></nav>
      <div class="wb-agent-panel-body" data-agent-page="agents"><p class="wb-agent-note">更改后自动应用到该角色的全部线程，覆盖单独设置，下轮执行生效。</p>${renderGroup("lead", leads)}${renderGroup("owner", owners)}</div>
      <div class="wb-agent-panel-body" data-agent-page="overview" hidden><div class="tool-card"><strong>${esc(title)}</strong><p class="muted">${esc(goal)}</p><div>主 Lead：${esc(lead || "—")}</div><div>协作 Lead：${esc(coLeads.join("、") || "无")}</div><div>成员：${members.length}</div></div></div>`;
    function setTab(tab) {
      panel.querySelectorAll("[data-agent-tab]").forEach((button) => {
        const active = button.dataset.agentTab === tab;
        button.classList.toggle("is-active", active);
        button.setAttribute("aria-pressed", String(active));
      });
      panel.querySelectorAll("[data-agent-page]").forEach((page) => { page.hidden = page.dataset.agentPage !== tab; });
    }
    setTab(activeTab);
    panel.querySelector("[data-agent-page=agents]").scrollTop = scroll || 0;
    panel.querySelector("[data-close-agent-panel]").onclick = onClose;
    panel.querySelectorAll("[data-agent-tab]").forEach((button) => { button.onclick = () => setTab(button.dataset.agentTab); });
    function bind(form, role) {
      const saved = (form.dataset.member && overrides[form.dataset.member]) || roles[role];
      return bindRuntimeForm(form, { saved, initial: saved || suggested(role), room, archived, loadCatalog, onSave });
    }
    panel.querySelectorAll(".wb-agent-group > form").forEach(async (form) => {
      await bind(form, form.dataset.role);
      if (focusName && form.dataset.role === focusRole && panel.classList.contains("is-open") && document.activeElement === document.body) {
        form.elements.namedItem(focusName)?.focus({ preventScroll: true });
      }
    });
    panel.querySelectorAll(".wb-agent-threads").forEach((details) => {
      const bindMembers = () => {
        if (!details.open) return;
        details.querySelectorAll("form").forEach((form) => bind(form, details.dataset.role));
        details.ontoggle = null;
      };
      details.ontoggle = bindMembers;
      bindMembers();
    });
  };
}
