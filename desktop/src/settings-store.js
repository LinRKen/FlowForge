const fs = require("node:fs");
const path = require("node:path");

const VALID_CLOSE_ACTIONS = new Set(["minimize_to_tray", "quit"]);
const VALID_QUIT_BACKEND_ACTIONS = new Set(["keep_running", "ask_if_idle", "stop_backend"]);
const VALID_NOTIFY_MODES = new Set(["background_only", "always", "action_only", "off"]);

const DEFAULT_SETTINGS = {
  wslDistro: "Ubuntu-24.04",
  backendUrl: "http://127.0.0.1:8765",
  closeAction: "minimize_to_tray",
  quitBackendAction: "keep_running",
  autoLaunch: false,
  lastTheme: "light",
  globalShortcutEnabled: true,
  globalShortcut: "Alt+Shift+F",
  notifications: {
    mode: "background_only",
    onComplete: true,
    onQuestion: true,
    onMonitor: true,
    onTimeout: true,
  },
  windowBounds: {
    width: 1360,
    height: 880,
    x: null,
    y: null,
    maximized: false,
  },
};

function cloneDefaults() {
  return JSON.parse(JSON.stringify(DEFAULT_SETTINGS));
}

function sanitizeSettings(raw) {
  const base = cloneDefaults();
  if (!raw || typeof raw !== "object") return base;

  if (typeof raw.wslDistro === "string" && raw.wslDistro.trim()) {
    base.wslDistro = raw.wslDistro.trim();
  }
  if (typeof raw.backendUrl === "string" && raw.backendUrl.trim()) {
    try {
      const u = new URL(raw.backendUrl.trim());
      if (u.protocol === "http:" || u.protocol === "https:") {
        base.backendUrl = u.origin;
      }
    } catch {
      // keep default
    }
  }
  if (VALID_CLOSE_ACTIONS.has(raw.closeAction)) {
    base.closeAction = raw.closeAction;
  }
  if (VALID_QUIT_BACKEND_ACTIONS.has(raw.quitBackendAction)) {
    base.quitBackendAction = raw.quitBackendAction;
  }
  if (typeof raw.autoLaunch === "boolean") {
    base.autoLaunch = raw.autoLaunch;
  }
  if (raw.lastTheme === "dark" || raw.lastTheme === "light") {
    base.lastTheme = raw.lastTheme;
  }
  if (typeof raw.globalShortcutEnabled === "boolean") {
    base.globalShortcutEnabled = raw.globalShortcutEnabled;
  }
  if (typeof raw.globalShortcut === "string" && raw.globalShortcut.trim()) {
    base.globalShortcut = raw.globalShortcut.trim();
  }

  if (raw.notifications && typeof raw.notifications === "object") {
    const n = raw.notifications;
    if (VALID_NOTIFY_MODES.has(n.mode)) {
      base.notifications.mode = n.mode;
    }
    for (const key of ["onComplete", "onQuestion", "onMonitor", "onTimeout"]) {
      if (typeof n[key] === "boolean") {
        base.notifications[key] = n[key];
      }
    }
  }

  if (raw.windowBounds && typeof raw.windowBounds === "object") {
    const b = raw.windowBounds;
    if (Number.isFinite(b.width) && b.width >= 800) base.windowBounds.width = Math.round(b.width);
    if (Number.isFinite(b.height) && b.height >= 540) base.windowBounds.height = Math.round(b.height);
    base.windowBounds.x = Number.isFinite(b.x) ? Math.round(b.x) : null;
    base.windowBounds.y = Number.isFinite(b.y) ? Math.round(b.y) : null;
    if (typeof b.maximized === "boolean") base.windowBounds.maximized = b.maximized;
  }

  return base;
}

function mergeSettings(current, patch) {
  const cur = sanitizeSettings(current);
  if (!patch || typeof patch !== "object") return cur;
  const merged = {
    ...cur,
    ...patch,
    notifications: {
      ...cur.notifications,
      ...(patch.notifications && typeof patch.notifications === "object" ? patch.notifications : {}),
    },
    windowBounds: {
      ...cur.windowBounds,
      ...(patch.windowBounds && typeof patch.windowBounds === "object" ? patch.windowBounds : {}),
    },
  };
  return sanitizeSettings(merged);
}

function createSettingsStore(userDataDir) {
  const filePath = path.join(userDataDir, "settings.json");

  function load() {
    try {
      if (!fs.existsSync(filePath)) return cloneDefaults();
      const raw = JSON.parse(fs.readFileSync(filePath, "utf8"));
      return sanitizeSettings(raw);
    } catch {
      return cloneDefaults();
    }
  }

  function save(settings) {
    const clean = sanitizeSettings(settings);
    fs.mkdirSync(path.dirname(filePath), { recursive: true });
    const tmp = `${filePath}.${process.pid}.${Date.now()}.tmp`;
    fs.writeFileSync(tmp, `${JSON.stringify(clean, null, 2)}\n`, "utf8");
    fs.renameSync(tmp, filePath);
    return clean;
  }

  return {
    DEFAULT_SETTINGS: cloneDefaults(),
    filePath,
    load,
    save,
    update(patch) {
      const next = mergeSettings(load(), patch);
      return save(next);
    },
  };
}

module.exports = {
  DEFAULT_SETTINGS,
  createSettingsStore,
  mergeSettings,
  sanitizeSettings,
};
