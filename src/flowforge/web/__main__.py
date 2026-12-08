"""Launch the FlowForge-agy local Web UI server with idle-safe auto-reload."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from aiohttp import web

from flowforge.config import DEFAULT_CONFIG_PATH, ConfigError, load_config
from flowforge.defaults import REPOSITORY_ROOT
from flowforge.web.server import create_app

RELOAD_CHILD_ENV = "FLOWFORGE_RELOAD_CHILD"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m flowforge.web",
        description="启动 FlowForge-agy (FFa) 本地 Web 控制台。",
    )
    parser.add_argument("--config", type=Path, default=None, help="YAML 配置文件路径。")
    parser.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1）。")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认 8765）。")
    parser.add_argument(
        "--reload",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="监听后端代码与配置变更并在空闲时自动热重启（默认开启；可用 --no-reload 关闭）。",
    )
    parser.add_argument(
        "--reload-interval",
        type=float,
        default=1.0,
        help="热重载轮询间隔秒数（默认 1.0）。",
    )
    return parser


def snapshot_watched_files(
    watch_dirs: Sequence[Path],
    extra_files: Sequence[Path],
) -> dict[str, tuple[int, int]]:
    """Capture (mtime_ns, size) for watched Python sources and config files."""
    snap: dict[str, tuple[int, int]] = {}
    for root in watch_dirs:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != "__pycache__" and not d.startswith(".")]
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                p = Path(dirpath) / name
                try:
                    st = p.stat()
                except OSError:
                    continue
                snap[str(p)] = (st.st_mtime_ns, st.st_size)

    for extra in extra_files:
        if not extra.is_file():
            continue
        try:
            st = extra.stat()
        except OSError:
            continue
        snap[str(extra)] = (st.st_mtime_ns, st.st_size)
    return snap


def diff_snapshots(
    prev: dict[str, tuple[int, int]],
    curr: dict[str, tuple[int, int]],
) -> list[str]:
    """Return sorted file paths added, removed, or modified between snapshots."""
    changed: list[str] = []
    for path in set(prev) | set(curr):
        if prev.get(path) != curr.get(path):
            changed.append(path)
    return sorted(changed)


def query_active_tasks(host: str, port: int, *, timeout: float = 1.5) -> int:
    """Query /api/meta for running FFa plans or workbench chats; returns 0 if unreachable."""
    probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    url = f"http://{probe_host}:{port}/api/meta"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return 0
            data = json.loads(resp.read().decode("utf-8"))
        return max(0, int(data.get("runtime", {}).get("active_tasks", 0)))
    except Exception:
        return 0


def _build_child_argv(args: argparse.Namespace) -> list[str]:
    argv = [sys.executable, "-m", "flowforge.web", "--no-reload"]
    if args.config is not None:
        argv.extend(["--config", str(args.config)])
    if args.host is not None:
        argv.extend(["--host", str(args.host)])
    if args.port is not None:
        argv.extend(["--port", str(args.port)])
    return argv


def _spawn_child(child_argv: list[str]) -> subprocess.Popen[Any]:
    env = {**os.environ, RELOAD_CHILD_ENV: "1"}
    return subprocess.Popen(child_argv, env=env)


def _stop_child(proc: subprocess.Popen[Any], *, timeout: float = 8.0) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=3.0)
        except OSError:
            pass


def _run_supervisor(args: argparse.Namespace, host: str, port: int) -> int:
    watch_dirs = [REPOSITORY_ROOT / "src" / "flowforge"]
    cfg_path = args.config.expanduser() if args.config is not None else DEFAULT_CONFIG_PATH
    extra_files = [cfg_path]
    child_argv = _build_child_argv(args)
    poll_interval = max(0.2, float(args.reload_interval))

    stop_requested = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    last_snap = snapshot_watched_files(watch_dirs, extra_files)
    proc = _spawn_child(child_argv)
    print(
        f"[FFa reloader] 已开启后端代码与配置热重载（轮询 {poll_interval:.1f}s；若有活跃计划/对话则延后重启）",
        flush=True,
    )

    pending_reload = False
    pending_files: list[str] = []
    warned_busy = False
    reported_exit = False

    try:
        while not stop_requested:
            time.sleep(poll_interval)
            if stop_requested:
                break

            curr_snap = snapshot_watched_files(watch_dirs, extra_files)
            changed = diff_snapshots(last_snap, curr_snap)
            if changed:
                # Brief coalesce window so multi-file edits trigger a single clean restart.
                time.sleep(0.25)
                if stop_requested:
                    break
                curr_snap = snapshot_watched_files(watch_dirs, extra_files)
                merged = sorted(set(pending_files) | set(changed) | set(diff_snapshots(last_snap, curr_snap)))
                last_snap = curr_snap
                pending_files = merged
                pending_reload = True
                warned_busy = False

            if pending_reload:
                active = query_active_tasks(host, port) if proc.poll() is None else 0
                if active > 0:
                    if not warned_busy:
                        print(
                            f"[FFa reloader] 检测到源码变更，但当前有 {active} 个执行/对话任务运行中，待空闲后自动重启...",
                            flush=True,
                        )
                        warned_busy = True
                    continue

                names = [Path(p).name for p in pending_files[:4]]
                suffix = f" 等 {len(pending_files)} 个文件" if len(pending_files) > 4 else ""
                print(
                    f"[FFa reloader] 检测到变更（{', '.join(names)}{suffix}），正在热重启 Web 服务...",
                    flush=True,
                )
                _stop_child(proc)
                proc = _spawn_child(child_argv)
                pending_reload = False
                pending_files = []
                warned_busy = False
                reported_exit = False
                continue

            if proc.poll() is not None and not reported_exit:
                print(
                    f"[FFa reloader] 子进程已退出（code={proc.returncode}），等待后续文件保存后自动重启...",
                    file=sys.stderr,
                    flush=True,
                )
                reported_exit = True
    finally:
        _stop_child(proc)
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 1

    host = args.host or config.web_host
    port = args.port if args.port is not None else config.web_port
    if not (1 <= port <= 65535):
        print("端口必须在 1 到 65535 之间。", file=sys.stderr)
        return 1

    if args.reload and os.environ.get(RELOAD_CHILD_ENV) != "1":
        return _run_supervisor(args, host, port)

    print(f"FlowForge-agy Web UI listening on http://{host}:{port}", flush=True)
    app = create_app(config)
    web.run_app(app, host=host, port=port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
