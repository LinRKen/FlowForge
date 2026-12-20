const fs = require("node:fs");
const path = require("node:path");
const {
  app,
  BrowserWindow,
  Menu,
  Notification,
  Tray,
  dialog,
  globalShortcut,
  ipcMain,
  nativeImage,
  screen,
  shell,
} = require("electron");

const { createSettingsStore } = require("./settings-store");
const {
  checkBackendHealth,
  ensureBackendRunning,
  getBackendLogs,
  getSystemdStatus,
  openInExplorer,
  openInVsCode,
  restartBackend,
  stopBackend,
} = require("./wsl-backend");

const channel = require("./channel");
app.setName(channel.name);
app.setAppUserModelId(channel.id);
const profilePath = path.join(app.getPath("appData"), channel.profile);
fs.mkdirSync(profilePath, { recursive: true });
app.setPath("userData", profilePath);

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
  process.exit(0);
}

const startHidden = process.argv.includes("--hidden");

let settingsStore = null;
let currentSettings = null;
let mainWindow = null;
let tray = null;
let isQuitting = false;
let boundsSaveTimer = null;
let registeredShortcut = "";
let activeNotifications = new Set();
let splashBooting = false;
let currentTheme = "light";

function normalizeTheme(theme) {
  return theme === "dark" ? "dark" : "light";
}

function resolveAssetPath(filename) {
  const unpacked = path.join(process.resourcesPath || "", "app.asar.unpacked", "assets", filename);
  if (app.isPackaged && fs.existsSync(unpacked)) {
    return unpacked;
  }
  return path.join(__dirname, "..", "assets", filename);
}

function getThemeAssetPath(kind, theme = currentTheme) {
  const isDark = normalizeTheme(theme) === "dark";
  const primary =
    kind === "window"
      ? (isDark ? "icon-dark.ico" : "icon-light.ico")
      : kind === "tray"
        ? (isDark ? "tray-dark.png" : "tray-light.png")
        : (isDark ? "icon-dark.png" : "icon-light.png");
  const primaryPath = resolveAssetPath(primary);
  if (fs.existsSync(primaryPath)) return primaryPath;
  const fallback = kind === "window" ? "icon.ico" : kind === "tray" ? "tray.png" : "icon.png";
  return resolveAssetPath(fallback);
}

function migrateLegacySettings(userDataDir) {
  try {
    const target = path.join(userDataDir, "settings.json");
    if (fs.existsSync(target)) return;
    const legacy = path.join(app.getPath("appData"), "flowforge-agy-desktop", "settings.json");
    if (fs.existsSync(legacy)) {
      fs.mkdirSync(userDataDir, { recursive: true });
      fs.copyFileSync(legacy, target);
    }
  } catch {
    // ignore migration errors
  }
}

function showMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function toggleMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (mainWindow.isVisible() && !mainWindow.isMinimized() && mainWindow.isFocused()) {
    mainWindow.hide();
  } else {
    showMainWindow();
  }
}

function sendNavigate(route) {
  showMainWindow();
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const dispatch = () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send("ffa:navigate", route || {});
    }
  };
  if (mainWindow.webContents.isLoading()) {
    mainWindow.webContents.once("did-finish-load", dispatch);
  } else {
    dispatch();
  }
}

function sendOpenSettings(opts = {}) {
  showMainWindow();
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const dispatch = () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send("ffa:open-settings", opts);
    }
  };
  if (mainWindow.webContents.isLoading()) {
    mainWindow.webContents.once("did-finish-load", dispatch);
  } else {
    dispatch();
  }
}

function clampBounds(bounds) {
  const w = Math.max(960, Number(bounds?.width) || 1360);
  const h = Math.max(640, Number(bounds?.height) || 880);
  const x = Number.isFinite(bounds?.x) ? bounds.x : undefined;
  const y = Number.isFinite(bounds?.y) ? bounds.y : undefined;
  if (x === undefined || y === undefined) {
    return { width: w, height: h };
  }
  const display = screen.getDisplayMatching({ x, y, width: w, height: h });
  const wa = display?.workArea || { x: 0, y: 0, width: 1920, height: 1080 };
  const clampedW = Math.min(w, wa.width);
  const clampedH = Math.min(h, wa.height);
  const clampedX = Math.max(wa.x, Math.min(x, wa.x + wa.width - 200));
  const clampedY = Math.max(wa.y, Math.min(y, wa.y + wa.height - 120));
  return { width: clampedW, height: clampedH, x: clampedX, y: clampedY };
}

function applyThemeToWindow(theme, { persist = true } = {}) {
  const next = normalizeTheme(theme);
  currentTheme = next;
  if (persist && settingsStore && currentSettings && currentSettings.lastTheme !== next) {
    currentSettings = settingsStore.update({ lastTheme: next });
  }
  const isDark = next === "dark";
  if (tray && !tray.isDestroyed()) {
    try {
      const trayIconPath = getThemeAssetPath("tray", next);
      if (fs.existsSync(trayIconPath)) {
        tray.setImage(nativeImage.createFromPath(trayIconPath));
      }
    } catch {
      // ignore tray icon update errors
    }
  }
  if (!mainWindow || mainWindow.isDestroyed()) return;
  try {
    mainWindow.setBackgroundColor(isDark ? "#111214" : "#ffffff");
    if (typeof mainWindow.setTitleBarOverlay === "function") {
      mainWindow.setTitleBarOverlay({
        color: isDark ? "#1b1c20" : "#ffffff",
        symbolColor: isDark ? "#f3f4f6" : "#111827",
        height: 47,
      });
    }
    const winIconPath = getThemeAssetPath("window", next);
    if (fs.existsSync(winIconPath)) {
      mainWindow.setIcon(winIconPath);
    }
  } catch {
    // ignore overlay/icon errors on unsupported platforms
  }
}

function syncAutoLaunch(enabled) {
  if (!app.isPackaged || channel.key === "rc") return;
  try {
    app.setLoginItemSettings({
      name: channel.id,
      openAtLogin: Boolean(enabled),
      path: process.execPath,
      args: ["--hidden"],
    });
  } catch {
    // ignore login item errors
  }
}

function syncGlobalShortcut() {
  if (registeredShortcut) {
    try {
      globalShortcut.unregister(registeredShortcut);
    } catch {}
    registeredShortcut = "";
  }
  if (!currentSettings.globalShortcutEnabled) {
    return { ok: true, shortcut: "", error: null };
  }
  const accel = String(currentSettings.globalShortcut || "").trim();
  if (!accel) {
    return { ok: true, shortcut: "", error: null };
  }
  try {
    const ok = globalShortcut.register(accel, toggleMainWindow);
    if (!ok) {
      return { ok: false, shortcut: accel, error: `快捷键 "${accel}" 已被其他程序占用或格式无效` };
    }
    registeredShortcut = accel;
    return { ok: true, shortcut: accel, error: null };
  } catch (err) {
    return { ok: false, shortcut: accel, error: `注册快捷键失败: ${err.message}` };
  }
}

function shouldShowNotification(payload) {
  const cfg = currentSettings.notifications || {};
  const mode = cfg.mode || "background_only";
  if (mode === "off") return false;

  const kind = String(payload?.kind || "complete");
  if (mode === "action_only" && !["question", "monitor", "error"].includes(kind)) {
    return false;
  }
  if (kind === "complete" && !cfg.onComplete) return false;
  if (kind === "question" && !cfg.onQuestion) return false;
  if (kind === "monitor" && !cfg.onMonitor) return false;
  if (kind === "timeout" && !cfg.onTimeout) return false;

  if (mode === "background_only" && mainWindow && !mainWindow.isDestroyed()) {
    if (mainWindow.isVisible() && !mainWindow.isMinimized() && mainWindow.isFocused()) {
      return false;
    }
  }
  return true;
}

function dispatchNotification(payload, { force = false } = {}) {
  if (!Notification.isSupported()) {
    return { ok: false, shown: false, reason: "当前系统不支持桌面通知" };
  }
  if (!force && !shouldShowNotification(payload)) {
    return { ok: true, shown: false };
  }
  const iconPng = getThemeAssetPath("notify", currentTheme);
  const notif = new Notification({
    title: String(payload?.title || "FlowForge").slice(0, 120),
    body: String(payload?.body || "").slice(0, 260),
    icon: fs.existsSync(iconPng) ? iconPng : undefined,
  });
  activeNotifications.add(notif);
  const cleanup = () => activeNotifications.delete(notif);
  notif.on("close", cleanup);
  notif.on("click", () => {
    cleanup();
    sendNavigate(payload?.route || {});
  });
  notif.show();
  return { ok: true, shown: true };
}

async function requestQuit() {
  if (isQuitting) return;
  const action = currentSettings.quitBackendAction || "keep_running";
  const distro = currentSettings.wslDistro || "Ubuntu-24.04";
  const backendUrl = currentSettings.backendUrl || channel.backendUrl;

  if (action === "stop_backend") {
    const probe = await checkBackendHealth(backendUrl, 1200);
    const activeTasks = Number(probe.meta?.runtime?.active_tasks || 0);
    if (probe.ok && activeTasks > 0) {
      const choice = await dialog.showMessageBox(mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined, {
        type: "warning",
        buttons: ["停止后端并退出", "仅退出桌面端（保留后端）", "取消"],
        defaultId: 1,
        cancelId: 2,
        title: "检测到活跃任务",
        message: `WSL2 后端当前仍有 ${activeTasks} 个任务正在执行。`,
        detail: "如果立即停止 WSL2 后端，运行中的 Agent 任务将会被中断。",
      });
      if (choice.response === 2) return;
      if (choice.response === 0) {
        await stopBackend(distro);
      }
    } else if (probe.ok) {
      await stopBackend(distro);
    }
  } else if (action === "ask_if_idle") {
    const probe = await checkBackendHealth(backendUrl, 1200);
    const activeTasks = Number(probe.meta?.runtime?.active_tasks || 0);
    if (probe.ok && activeTasks === 0) {
      const choice = await dialog.showMessageBox(mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined, {
        type: "question",
        buttons: ["保留 WSL2 后端继续运行", "一并停止 WSL2 后端", "取消"],
        defaultId: 0,
        cancelId: 2,
        title: "退出 " + channel.name,
        message: "是否顺便停止 WSL2 中的 FlowForge 后端服务？",
        detail: "保留后台运行可让 Monitor 巡检继续工作，且下次打开秒连。",
      });
      if (choice.response === 2) return;
      if (choice.response === 1) {
        await stopBackend(distro);
      }
    }
  }

  isQuitting = true;
  app.quit();
}

async function bootAppContent() {
  if (splashBooting || !mainWindow || mainWindow.isDestroyed()) return;
  splashBooting = true;
  const backendUrl = currentSettings.backendUrl || channel.backendUrl;
  const distro = currentSettings.wslDistro || "Ubuntu-24.04";

  try {
    const quick = await checkBackendHealth(backendUrl, 1200);
    if (quick.ok) {
      await mainWindow.loadURL(backendUrl);
      return;
    }

    await mainWindow.loadFile(path.join(__dirname, "splash.html"), {
      query: { theme: currentTheme },
    });
    const sendStatus = (message, error = null) => {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send("ffa:splash-status", { message, error });
      }
    };

    const res = await ensureBackendRunning(distro, backendUrl, (msg) => sendStatus(msg, null));
    if (res.ok) {
      if (mainWindow && !mainWindow.isDestroyed()) {
        await mainWindow.loadURL(backendUrl);
      }
    } else {
      sendStatus("未能连接到 WSL2 后端服务", res.error || "请检查 flowforge-web.service 状态");
    }
  } finally {
    splashBooting = false;
  }
}

function createTray() {
  const trayPath = getThemeAssetPath("tray", currentTheme);
  const icon = fs.existsSync(trayPath) ? nativeImage.createFromPath(trayPath) : nativeImage.createEmpty();
  tray = new Tray(icon);
  tray.setToolTip(channel.name);

  const rebuildMenu = () => {
    const menu = Menu.buildFromTemplate([
      {
        label: "显示 / 隐藏窗口",
        click: toggleMainWindow,
      },
      {
        label: "桌面端设置",
        click: () => sendOpenSettings({ tab: "settings" }),
      },
      { type: "separator" },
      {
        label: "重启 WSL2 后端",
        click: async () => {
          const distro = currentSettings.wslDistro || "Ubuntu-24.04";
          const url = currentSettings.backendUrl || channel.backendUrl;
          const probe = await checkBackendHealth(url, 1200);
          const active = Number(probe.meta?.runtime?.active_tasks || 0);
          if (active > 0) {
            const ans = await dialog.showMessageBox(mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined, {
              type: "warning",
              buttons: ["仍然重启", "取消"],
              defaultId: 1,
              cancelId: 1,
              title: "确认重启后端",
              message: `当前有 ${active} 个运行中任务，重启会中断它们。`,
            });
            if (ans.response !== 0) return;
          }
          const res = await restartBackend(distro, url);
          if (res.ok) {
            if (mainWindow && !mainWindow.isDestroyed()) {
              mainWindow.loadURL(url);
            }
            dispatchNotification({ kind: "complete", title: "WSL2 后端已重启", body: channel.unit + " 已恢复运行" }, { force: true });
          } else {
            dialog.showErrorBox("重启后端失败", res.error || "未知错误");
          }
        },
      },
      {
        label: "停止 WSL2 后端",
        click: async () => {
          const distro = currentSettings.wslDistro || "Ubuntu-24.04";
          const url = currentSettings.backendUrl || channel.backendUrl;
          const probe = await checkBackendHealth(url, 1200);
          const active = Number(probe.meta?.runtime?.active_tasks || 0);
          if (active > 0) {
            const ans = await dialog.showMessageBox(mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined, {
              type: "warning",
              buttons: ["仍然停止", "取消"],
              defaultId: 1,
              cancelId: 1,
              title: "确认停止后端",
              message: `当前有 ${active} 个运行中任务，停止服务会中断它们。`,
            });
            if (ans.response !== 0) return;
          }
          const res = await stopBackend(distro);
          if (res.ok) {
            dispatchNotification({ kind: "complete", title: "WSL2 后端已停止", body: "下次打开窗口时会自动重新拉起" }, { force: true });
          } else {
            dialog.showErrorBox("停止后端失败", res.error || "未知错误");
          }
        },
      },
      {
        label: "查看后端日志",
        click: () => sendOpenSettings({ showLogs: true }),
      },
      { type: "separator" },
      {
        label: "完全退出 " + channel.name,
        click: () => {
          requestQuit().catch(() => {
            isQuitting = true;
            app.quit();
          });
        },
      },
    ]);
    tray.setContextMenu(menu);
  };

  rebuildMenu();
  tray.on("click", toggleMainWindow);
  tray.on("double-click", showMainWindow);
}

function createWindow() {
  const bounds = clampBounds(currentSettings.windowBounds);
  const isDark = normalizeTheme(currentTheme) === "dark";
  const iconPath = getThemeAssetPath("window", currentTheme);
  const backendOrigin = new URL(currentSettings.backendUrl || channel.backendUrl).origin;

  mainWindow = new BrowserWindow({
    title: channel.name,
    width: bounds.width,
    height: bounds.height,
    x: bounds.x,
    y: bounds.y,
    minWidth: 960,
    minHeight: 640,
    show: false,
    backgroundColor: isDark ? "#111214" : "#ffffff",
    icon: fs.existsSync(iconPath) ? iconPath : undefined,
    titleBarStyle: "hidden",
    titleBarOverlay: {
      color: isDark ? "#1b1c20" : "#ffffff",
      symbolColor: isDark ? "#f3f4f6" : "#111827",
      height: 47,
    },
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      spellcheck: false,
    },
  });

  if (currentSettings.windowBounds?.maximized) {
    mainWindow.maximize();
  }

  let initialShowDone = startHidden;
  mainWindow.once("ready-to-show", () => {
    if (!initialShowDone) {
      initialShowDone = true;
      mainWindow.show();
    }
  });

  const scheduleBoundsSave = () => {
    if (boundsSaveTimer) clearTimeout(boundsSaveTimer);
    boundsSaveTimer = setTimeout(() => {
      if (!mainWindow || mainWindow.isDestroyed()) return;
      const maximized = mainWindow.isMaximized();
      const nextBounds = maximized
        ? { ...currentSettings.windowBounds, maximized: true }
        : { ...mainWindow.getBounds(), maximized: false };
      currentSettings = settingsStore.update({ windowBounds: nextBounds });
    }, 350);
  };

  mainWindow.on("resize", scheduleBoundsSave);
  mainWindow.on("move", scheduleBoundsSave);
  mainWindow.on("maximize", scheduleBoundsSave);
  mainWindow.on("unmaximize", scheduleBoundsSave);

  mainWindow.on("close", (e) => {
    if (!isQuitting && currentSettings.closeAction === "minimize_to_tray") {
      e.preventDefault();
      mainWindow.hide();
      return;
    }
    if (!isQuitting) {
      e.preventDefault();
      requestQuit().catch(() => {
        isQuitting = true;
        app.quit();
      });
    }
  });

  // External links open in system browser instead of inside app shell
  mainWindow.on("page-title-updated", (event) => event.preventDefault());
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith(backendOrigin) || url.startsWith("file://")) {
      return { action: "allow" };
    }
    if (/^https?:\/\//i.test(url)) {
      shell.openExternal(url).catch(() => {});
    }
    return { action: "deny" };
  });

  mainWindow.webContents.on("will-navigate", (e, url) => {
    if (url.startsWith(backendOrigin) || url.startsWith("file://")) {
      return;
    }
    e.preventDefault();
    if (/^https?:\/\//i.test(url)) {
      shell.openExternal(url).catch(() => {});
    }
  });

  mainWindow.webContents.on("did-fail-load", (_e, errorCode, errorDesc, validatedUrl) => {
    if (errorCode === -3 || String(validatedUrl || "").startsWith("file://")) return;
    if (mainWindow && !mainWindow.isDestroyed() && !splashBooting) {
      mainWindow.loadFile(path.join(__dirname, "splash.html"), {
        query: { theme: currentTheme },
      }).then(() => {
        mainWindow.webContents.send("ffa:splash-status", {
          message: "后端连接中断",
          error: `${errorDesc || "加载失败"} (${errorCode})`,
        });
      }).catch(() => {});
    }
  });

  bootAppContent().catch(() => {});
}

function registerIpc() {
  ipcMain.handle("ffa:get-settings", async () => ({
    settings: currentSettings,
    shortcutOk: !currentSettings.globalShortcutEnabled || Boolean(registeredShortcut),
    packaged: app.isPackaged,
    settingsPath: settingsStore.filePath,
  }));

  ipcMain.handle("ffa:update-settings", async (_e, patch) => {
    currentSettings = settingsStore.update(patch);
    syncAutoLaunch(currentSettings.autoLaunch);
    const scRes = syncGlobalShortcut();
    return {
      settings: currentSettings,
      shortcutResult: scRes,
    };
  });

  ipcMain.handle("ffa:set-theme", async (_e, theme) => {
    applyThemeToWindow(theme);
    return { ok: true };
  });

  ipcMain.handle("ffa:notify", async (_e, payload) => dispatchNotification(payload, { force: false }));

  ipcMain.handle("ffa:test-notify", async () =>
    dispatchNotification(
      {
        kind: "complete",
        title: "FlowForge 测试通知",
        body: "Windows 原生桌面通知工作正常，点击通知可激活窗口。",
        route: { view: "chat" },
      },
      { force: true }
    )
  );

  ipcMain.handle("ffa:backend-status", async () => {
    const distro = currentSettings.wslDistro || "Ubuntu-24.04";
    const url = currentSettings.backendUrl || channel.backendUrl;
    const [health, svc] = await Promise.all([
      checkBackendHealth(url, 1500),
      getSystemdStatus(distro),
    ]);
    return { health, service: svc, distro, backendUrl: url };
  });

  ipcMain.handle("ffa:backend-restart", async () => {
    const distro = currentSettings.wslDistro || "Ubuntu-24.04";
    const url = currentSettings.backendUrl || channel.backendUrl;
    const res = await restartBackend(distro, url);
    if (res.ok && mainWindow && !mainWindow.isDestroyed()) {
      const curUrl = mainWindow.webContents.getURL();
      if (!curUrl.startsWith(url)) {
        mainWindow.loadURL(url).catch(() => {});
      }
    }
    return res;
  });

  ipcMain.handle("ffa:backend-stop", async () => {
    const distro = currentSettings.wslDistro || "Ubuntu-24.04";
    return stopBackend(distro);
  });

  ipcMain.handle("ffa:backend-logs", async (_e, lines) => {
    const distro = currentSettings.wslDistro || "Ubuntu-24.04";
    return getBackendLogs(distro, lines);
  });

  ipcMain.handle("ffa:open-explorer", async (_e, wslPath) => {
    const distro = currentSettings.wslDistro || "Ubuntu-24.04";
    return openInExplorer(distro, wslPath, shell);
  });

  ipcMain.handle("ffa:open-vscode", async (_e, wslPath) => {
    const distro = currentSettings.wslDistro || "Ubuntu-24.04";
    return openInVsCode(distro, wslPath);
  });

  ipcMain.handle("ffa:retry-startup", async () => {
    await bootAppContent();
    return { ok: true };
  });
}

app.on("second-instance", () => {
  showMainWindow();
});

app.whenReady().then(() => {
  const userDataDir = app.getPath("userData");
  if (channel.key === "stable") migrateLegacySettings(userDataDir);
  settingsStore = createSettingsStore(userDataDir);
  currentSettings = settingsStore.load();
  currentTheme = normalizeTheme(currentSettings.lastTheme);
  registerIpc();
  createTray();
  createWindow();
  syncAutoLaunch(currentSettings.autoLaunch);
  syncGlobalShortcut();
});

app.on("will-quit", () => {
  globalShortcut.unregisterAll();
});

app.on("window-all-closed", () => {
  // Keep tray alive unless explicitly quitting
  if (isQuitting) {
    app.quit();
  }
});
