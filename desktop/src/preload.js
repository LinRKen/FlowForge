const { contextBridge, ipcRenderer } = require("electron");

function subscribe(channel, cb) {
  if (typeof cb !== "function") return () => {};
  const handler = (_event, payload) => {
    try {
      cb(payload);
    } catch {
      // ignore listener errors
    }
  };
  ipcRenderer.on(channel, handler);
  return () => ipcRenderer.removeListener(channel, handler);
}

contextBridge.exposeInMainWorld("ffaDesktop", {
  isDesktop: true,
  platform: process.platform,
  getSettings: () => ipcRenderer.invoke("ffa:get-settings"),
  updateSettings: (patch) => ipcRenderer.invoke("ffa:update-settings", patch),
  setTheme: (theme) => ipcRenderer.invoke("ffa:set-theme", theme),
  notify: (payload) => ipcRenderer.invoke("ffa:notify", payload),
  testNotify: () => ipcRenderer.invoke("ffa:test-notify"),
  getBackendStatus: () => ipcRenderer.invoke("ffa:backend-status"),
  restartBackend: () => ipcRenderer.invoke("ffa:backend-restart"),
  stopBackend: () => ipcRenderer.invoke("ffa:backend-stop"),
  getBackendLogs: (lines = 150) => ipcRenderer.invoke("ffa:backend-logs", lines),
  openInExplorer: (wslPath) => ipcRenderer.invoke("ffa:open-explorer", wslPath),
  openInVsCode: (wslPath) => ipcRenderer.invoke("ffa:open-vscode", wslPath),
  retryStartup: () => ipcRenderer.invoke("ffa:retry-startup"),
  onNavigate: (cb) => subscribe("ffa:navigate", cb),
  onOpenSettings: (cb) => subscribe("ffa:open-settings", cb),
  onSplashStatus: (cb) => subscribe("ffa:splash-status", cb),
});
