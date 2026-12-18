"""Stage 4 Embedded Real Linux PTY Terminal over aiohttp WebSocket (/api/terminal/ws)."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import shutil
import signal
import struct
import subprocess
import termios
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web


def _set_pty_winsize(fd: int, rows: int, cols: int) -> None:
    try:
        r = max(5, min(200, int(rows)))
        c = max(20, min(400, int(cols)))
        winsize = struct.pack("HHHH", r, c, 0, 0)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
    except OSError:
        pass


async def handle_terminal_ws(request: web.Request, *, default_cwd: Path) -> web.WebSocketResponse:
    """Interactive PTY WebSocket handler supporting local cwd or configured SSH remote host."""
    raw_cwd = str(request.query.get("cwd") or "").strip()
    remote_host = str(request.query.get("remote_host") or "").strip()
    cols = int(request.query.get("cols") or 100)
    rows = int(request.query.get("rows") or 28)

    cwd_path = Path(raw_cwd).expanduser().resolve() if raw_cwd else default_cwd.resolve()
    if not cwd_path.is_dir():
        cwd_path = default_cwd.resolve()

    ws = web.WebSocketResponse(heartbeat=25.0)
    await ws.prepare(request)

    master_fd, slave_fd = pty.openpty()
    _set_pty_winsize(master_fd, rows, cols)

    env = os.environ.copy()
    env["TERM"] = "xterm-256color"
    env.setdefault("LANG", "C.UTF-8")

    if remote_host:
        ssh_bin = shutil.which("ssh") or "/usr/bin/ssh"
        cmd = [ssh_bin, "-tt", remote_host]
    else:
        shell = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
        cmd = [shell, "-i"]

    proc: subprocess.Popen[bytes] | None = None
    loop = asyncio.get_running_loop()
    read_queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd_path),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    except Exception as exc:
        os.close(master_fd)
        os.close(slave_fd)
        await ws.send_json({"type": "error", "message": f"启动终端失败：{exc}"})
        await ws.close()
        return ws
    finally:
        try:
            os.close(slave_fd)
        except OSError:
            pass

    os.set_blocking(master_fd, False)

    def _on_master_readable() -> None:
        try:
            chunk = os.read(master_fd, 8192)
            if chunk:
                read_queue.put_nowait(chunk)
            else:
                read_queue.put_nowait(None)
        except BlockingIOError:
            pass
        except OSError:
            read_queue.put_nowait(None)

    loop.add_reader(master_fd, _on_master_readable)

    async def _pump_pty_to_ws() -> None:
        try:
            while True:
                data = await read_queue.get()
                if data is None:
                    break
                if ws.closed:
                    break
                await ws.send_json({"type": "output", "data": data.decode("utf-8", errors="replace")})
        except (asyncio.CancelledError, ConnectionResetError):
            pass

    pump_task = asyncio.create_task(_pump_pty_to_ws())
    await ws.send_json(
        {
            "type": "ready",
            "cwd": str(cwd_path),
            "remote_host": remote_host or None,
            "pid": proc.pid,
        }
    )

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    payload: dict[str, Any] = json.loads(msg.data)
                except json.JSONDecodeError:
                    payload = {"type": "input", "data": msg.data}
                mtype = payload.get("type")
                if mtype == "input":
                    raw_in = str(payload.get("data") or "")
                    if raw_in:
                        os.write(master_fd, raw_in.encode("utf-8"))
                elif mtype == "resize":
                    _set_pty_winsize(
                        master_fd,
                        int(payload.get("rows") or rows),
                        int(payload.get("cols") or cols),
                    )
                elif mtype == "ping":
                    await ws.send_json({"type": "pong"})
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                break
    finally:
        loop.remove_reader(master_fd)
        pump_task.cancel()
        try:
            await pump_task
        except asyncio.CancelledError:
            pass
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if not ws.closed:
            await ws.close()

    return ws
