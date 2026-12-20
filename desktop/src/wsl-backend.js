const { execFile, spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const path = require("node:path");

const channel = require("./channel");
const SERVICE_NAME = channel.unit;
const WINDOWS_WSL_EXE = process.env.SystemRoot
  ? path.join(process.env.SystemRoot, "System32", "wsl.exe")
  : "wsl.exe";

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function validateWslPath(linuxPath) {
  if (typeof linuxPath !== "string") {
    throw new Error("工作目录路径无效");
  }
  const clean = linuxPath.trim();
  if (!clean.startsWith("/") || clean.includes("\0") || /[\r\n]/.test(clean)) {
    throw new Error("仅支持有效的 WSL 绝对路径");
  }
  return clean;
}

function wslPathToWindowsUnc(distro, linuxPath) {
  const clean = validateWslPath(linuxPath);
  const rel = clean.slice(1).split("/").filter(Boolean).join("\\");
  return rel ? `\\\\wsl.localhost\\${distro}\\${rel}` : `\\\\wsl.localhost\\${distro}`;
}

function checkBackendHealth(backendUrl, timeoutMs = 1500) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (val) => {
      if (!settled) {
        settled = true;
        resolve(val);
      }
    };
    let parsed;
    try {
      parsed = new URL("/api/meta", backendUrl);
    } catch (err) {
      done({ ok: false, meta: null, error: String(err.message || err) });
      return;
    }

    const client = parsed.protocol === "https:" ? https : http;
    const req = client.get(
      parsed,
      { timeout: timeoutMs },
      (res) => {
        const chunks = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () => {
          const text = Buffer.concat(chunks).toString("utf8");
          if (res.statusCode !== 200) {
            done({ ok: false, meta: null, error: `HTTP ${res.statusCode}` });
            return;
          }
          try {
            const meta = JSON.parse(text);
            if (meta.channel !== channel.key) {
              done({ ok: false, meta: null, error: '后端通道不匹配：' + (meta.channel || 'unknown') });
              return;
            }
            done({ ok: true, meta, error: null });
          } catch (err) {
            done({ ok: false, meta: null, error: `JSON 解析失败: ${err.message}` });
          }
        });
      }
    );
    req.on("timeout", () => {
      req.destroy(new Error("timeout"));
      done({ ok: false, meta: null, error: "请求超时" });
    });
    req.on("error", (err) => {
      done({ ok: false, meta: null, error: String(err.message || err) });
    });
  });
}

function runWsl(distro, bashCmd, timeoutMs = 20000) {
  return new Promise((resolve) => {
    const exe = fs.existsSync(WINDOWS_WSL_EXE) ? WINDOWS_WSL_EXE : "wsl.exe";
    execFile(
      exe,
      ["-d", distro || "Ubuntu-24.04", "--", "bash", "-lc", bashCmd],
      {
        timeout: timeoutMs,
        windowsHide: true,
        encoding: "utf8",
        maxBuffer: 4 * 1024 * 1024,
      },
      (err, stdout, stderr) => {
        resolve({
          ok: !err,
          code: err && typeof err.code === "number" ? err.code : (err ? 1 : 0),
          stdout: String(stdout || ""),
          stderr: String(stderr || ""),
          error: err ? String(err.message || err) : null,
        });
      }
    );
  });
}

async function getSystemdStatus(distro) {
  const res = await runWsl(
    distro,
    `systemctl --user is-active ${SERVICE_NAME} 2>&1 || true; systemctl --user show -p MainPID,SubState,ActiveState --value ${SERVICE_NAME} 2>/dev/null || true`,
    8000
  );
  const lines = res.stdout.trim().split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  return {
    ok: res.ok,
    activeState: lines[0] || "unknown",
    mainPid: Number(lines[1] || 0) || 0,
    subState: lines[2] || "",
    raw: res.stdout.trim(),
  };
}

async function ensureBackendRunning(distro, backendUrl, onStatus = () => {}) {
  onStatus("正在检测 FlowForge 后端服务...");
  const first = await checkBackendHealth(backendUrl, 1200);
  if (first.ok) {
    return first;
  }

  onStatus(`正在唤醒 WSL2 (${distro}) 并启动 ${SERVICE_NAME}...`);
  const startRes = await runWsl(
    distro,
    `systemctl --user start ${SERVICE_NAME}`,
    30000
  );
  if (!startRes.ok) {
    return {
      ok: false,
      meta: null,
      error: `启动 ${SERVICE_NAME} 失败: ${(startRes.stderr || startRes.stdout || startRes.error || "").trim()}`,
    };
  }

  onStatus("WSL2 服务已触发，正在等待后端端口就绪...");
  const deadline = Date.now() + 35000;
  let lastErr = "等待端口响应超时";
  while (Date.now() < deadline) {
    const probe = await checkBackendHealth(backendUrl, 1500);
    if (probe.ok) {
      return probe;
    }
    lastErr = probe.error || lastErr;
    await sleep(500);
  }
  return { ok: false, meta: null, error: lastErr };
}

async function restartBackend(distro, backendUrl) {
  const cmdRes = await runWsl(distro, `systemctl --user restart ${SERVICE_NAME}`, 30000);
  if (!cmdRes.ok) {
    return {
      ok: false,
      meta: null,
      error: (cmdRes.stderr || cmdRes.stdout || cmdRes.error || "重启失败").trim(),
    };
  }
  const deadline = Date.now() + 25000;
  let lastErr = "重启后等待就绪超时";
  while (Date.now() < deadline) {
    const probe = await checkBackendHealth(backendUrl, 1500);
    if (probe.ok) return probe;
    lastErr = probe.error || lastErr;
    await sleep(400);
  }
  return { ok: false, meta: null, error: lastErr };
}

async function stopBackend(distro) {
  const cmdRes = await runWsl(distro, `systemctl --user stop ${SERVICE_NAME}`, 20000);
  return {
    ok: cmdRes.ok,
    error: cmdRes.ok ? null : (cmdRes.stderr || cmdRes.stdout || cmdRes.error || "停止失败").trim(),
  };
}

async function getBackendLogs(distro, lines = 150) {
  const n = Math.max(20, Math.min(500, Number(lines) || 150));
  const res = await runWsl(
    distro,
    `journalctl --user -u ${SERVICE_NAME} -n ${n} --no-pager -o short-iso 2>&1 || true`,
    12000
  );
  return {
    ok: true,
    logs: (res.stdout || res.stderr || "暂无日志输出").trim(),
  };
}

async function openInExplorer(distro, linuxPath, shell) {
  const unc = wslPathToWindowsUnc(distro, linuxPath);
  const errStr = await shell.openPath(unc);
  if (errStr) {
    const child = spawn("explorer.exe", [unc], {
      detached: true,
      stdio: "ignore",
      windowsHide: true,
    });
    child.unref();
  }
  return { ok: true, path: unc };
}

function findVsCodeExecutable() {
  const localAppData = process.env.LOCALAPPDATA || "";
  const candidates = [
    path.join(localAppData, "Programs", "Microsoft VS Code", "Code.exe"),
    "C:\\Program Files\\Microsoft VS Code\\Code.exe",
    "D:\\Microsoft VS Code\\Code.exe",
    "D:\\Microsoft VS Code\\bin\\code.cmd",
    path.join(localAppData, "Programs", "Microsoft VS Code", "bin", "code.cmd"),
  ];
  for (const p of candidates) {
    if (p && fs.existsSync(p)) return p;
  }
  return "code.cmd";
}

function openInVsCode(distro, linuxPath) {
  const clean = validateWslPath(linuxPath);
  const targetExe = findVsCodeExecutable();
  const remoteArg = `wsl+${distro || "Ubuntu-24.04"}`;
  if (targetExe.toLowerCase().endsWith(".exe")) {
    const child = spawn(targetExe, ["--remote", remoteArg, clean], {
      detached: true,
      stdio: "ignore",
      windowsHide: true,
    });
    child.unref();
  } else {
    const comspec = process.env.ComSpec || "cmd.exe";
    const child = spawn(comspec, ["/c", targetExe, "--remote", remoteArg, clean], {
      detached: true,
      stdio: "ignore",
      windowsHide: true,
    });
    child.unref();
  }
  return { ok: true, remote: remoteArg, path: clean };
}

module.exports = {
  SERVICE_NAME,
  checkBackendHealth,
  ensureBackendRunning,
  getBackendLogs,
  getSystemdStatus,
  openInExplorer,
  openInVsCode,
  restartBackend,
  stopBackend,
  wslPathToWindowsUnc,
};
