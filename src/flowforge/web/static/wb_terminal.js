/**
 * Stage 4 Embedded Real Linux PTY Terminal Drawer (/api/terminal/ws)
 */
import { esc } from "./api.js?v=78";

const ANSI_STRIP_RE = /\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][AB012]/g;

export function createTerminalDrawer(drawerEl, ctx) {
  let ws = null;
  let open = false;
  let cwd = "";
  let remoteHost = "";
  let bufferText = "";

  function wsUrl() {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const params = new URLSearchParams();
    if (cwd) params.set("cwd", cwd);
    if (remoteHost) params.set("remote_host", remoteHost);
    params.set("cols", "110");
    params.set("rows", "24");
    return `${proto}//${window.location.host}/api/terminal/ws?${params.toString()}`;
  }

  function disconnect() {
    if (ws) {
      try {
        ws.close();
      } catch {
        // ignore
      }
      ws = null;
    }
  }

  function appendOutput(chunk) {
    const clean = String(chunk || "").replace(ANSI_STRIP_RE, "").replace(/\r/g, "");
    bufferText = (bufferText + clean).slice(-40000);
    const pre = drawerEl.querySelector("#term-output");
    if (pre) {
      pre.textContent = bufferText;
      pre.scrollTop = pre.scrollHeight;
    }
  }

  function connect() {
    disconnect();
    bufferText = "";
    render();
    try {
      ws = new WebSocket(wsUrl());
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === "output") {
            appendOutput(msg.data);
          } else if (msg.type === "ready") {
            const st = drawerEl.querySelector("#term-status");
            if (st) st.textContent = msg.remote_host ? `SSH ${msg.remote_host} (pid ${msg.pid})` : `${msg.cwd} (pid ${msg.pid})`;
          } else if (msg.type === "error") {
            appendOutput(`\n[错误] ${msg.message}\n`);
          }
        } catch {
          appendOutput(ev.data);
        }
      };
      ws.onclose = () => {
        const st = drawerEl.querySelector("#term-status");
        if (st) st.textContent = "已断开";
      };
    } catch (err) {
      ctx.toast(`终端连接失败：${err.message}`, "err");
    }
  }

  function sendInput(text) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      ctx.toast("终端尚未连接", "warn");
      return;
    }
    ws.send(JSON.stringify({ type: "input", data: text }));
  }

  function render() {
    drawerEl.classList.toggle("hidden", !open);
    if (!open) return;
    drawerEl.innerHTML = `
      <div class="term-drawer-header">
        <div class="row" style="gap:8px; align-items:center;">
          <strong>嵌入式终端 (PTY)</strong>
          <span id="term-status" class="muted mono" style="font-size:11.5px;">连接中...</span>
        </div>
        <div class="row" style="gap:6px; align-items:center;">
          <input id="term-cwd-inp" class="input mono" type="text" style="width:180px; height:26px; font-size:11.5px;" placeholder="本地目录（留空默认）" value="${esc(cwd)}" />
          <input id="term-host-inp" class="input mono" type="text" style="width:100px; height:26px; font-size:11.5px;" placeholder="SSH 主机" value="${esc(remoteHost)}" />
          <button id="term-reconnect" class="btn btn-xs" type="button">重连</button>
          <button id="term-clear" class="btn btn-xs btn-ghost" type="button">清屏</button>
          <button id="term-close" class="btn btn-xs btn-ghost" type="button">收起</button>
        </div>
      </div>
      <pre id="term-output" class="term-output mono">${esc(bufferText)}</pre>
      <div class="term-input-row">
        <span class="mono muted">$</span>
        <input id="term-cmd-inp" class="input mono term-cmd-input" type="text" placeholder="输入 Shell 命令后按 Enter 执行（支持 Ctrl+C 按钮）" />
        <button id="term-ctrl-c" class="btn btn-xs btn-ghost" type="button">Ctrl+C</button>
        <button id="term-send-btn" class="btn btn-xs btn-primary" type="button">执行</button>
      </div>
    `;

    const cmdInp = drawerEl.querySelector("#term-cmd-inp");
    const submitCmd = () => {
      if (!cmdInp) return;
      const val = cmdInp.value;
      sendInput(`${val}\n`);
      cmdInp.value = "";
    };
    if (cmdInp) {
      cmdInp.onkeydown = (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          submitCmd();
        }
      };
    }
    drawerEl.querySelector("#term-send-btn")?.addEventListener("click", submitCmd);
    drawerEl.querySelector("#term-ctrl-c")?.addEventListener("click", () => sendInput("\x03"));
    drawerEl.querySelector("#term-clear")?.addEventListener("click", () => {
      bufferText = "";
      const pre = drawerEl.querySelector("#term-output");
      if (pre) pre.textContent = "";
    });
    drawerEl.querySelector("#term-reconnect")?.addEventListener("click", () => {
      cwd = drawerEl.querySelector("#term-cwd-inp")?.value.trim() || "";
      remoteHost = drawerEl.querySelector("#term-host-inp")?.value.trim() || "";
      connect();
    });
    drawerEl.querySelector("#term-close")?.addEventListener("click", () => {
      open = false;
      disconnect();
      render();
    });
  }

  return {
    toggle(opts = {}) {
      open = !open;
      if (opts.cwd) cwd = opts.cwd;
      if (opts.remoteHost != null) remoteHost = opts.remoteHost;
      if (open) {
        connect();
      } else {
        disconnect();
        render();
      }
      return open;
    },
    openWith({ cwd: nextCwd = "", remoteHost: nextHost = "" } = {}) {
      cwd = nextCwd;
      remoteHost = nextHost;
      open = true;
      connect();
    },
    isOpen() {
      return open;
    },
  };
}
