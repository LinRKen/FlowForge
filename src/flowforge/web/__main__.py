"""Launch the FlowForge-agy local Web UI server."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from aiohttp import web

from flowforge.config import ConfigError, load_config
from flowforge.web.server import create_app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m flowforge.web",
        description="启动 FlowForge-agy (FFa) 本地 Web 控制台。",
    )
    parser.add_argument("--config", type=Path, default=None, help="YAML 配置文件路径。")
    parser.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1）。")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认 8765）。")
    return parser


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

    print(f"FlowForge-agy Web UI listening on http://{host}:{port}", flush=True)
    app = create_app(config)
    web.run_app(app, host=host, port=port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
