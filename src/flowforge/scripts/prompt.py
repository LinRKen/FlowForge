#!/usr/bin/env python3
"""Send one prompt to an existing Antigravity CLI (agy) conversation."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from flowforge.agy.ids import validate_conversation_id
from flowforge.agy.runner import run_prompt
from flowforge.config import ALLOWED_AGY_MODES, ConfigError, load_config


def read_prompt(message: str | None, file_path: Path | None) -> str:
    """Read the prompt from one explicitly selected source."""
    if message is not None:
        prompt = message
    elif file_path is not None:
        with file_path.open(encoding="utf-8", newline="") as source:
            prompt = source.read()
    else:
        if sys.stdin.isatty():
            raise ValueError("未提供 prompt；请使用 --message、--file，或通过标准输入传入。")
        if hasattr(sys.stdin, "buffer"):
            prompt = sys.stdin.buffer.read().decode("utf-8")
        else:
            prompt = sys.stdin.read()

    if not prompt.strip():
        raise ValueError("prompt 不能为空。")
    return prompt


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="向已有 Antigravity CLI (agy) 会话发送一条 prompt，并记录流式事件日志。"
    )
    parser.add_argument(
        "--conversation",
        "--thread",
        dest="conversation",
        required=True,
        help="目标 agy 会话的 conversation_id。",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="执行 agy 的目标工作目录（默认当前目录）。",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--message", "-m", help="直接传入 prompt 文本。")
    source.add_argument("--file", "-f", type=Path, help="从 UTF-8 文件读取 prompt。")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="FlowForge-agy YAML 配置文件路径（默认仓库根目录 config.yaml）。",
    )
    parser.add_argument(
        "--agy",
        dest="agy_executable",
        default=None,
        help="覆盖配置中的 agy 可执行文件名称或路径。",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(ALLOWED_AGY_MODES),
        default=None,
        help="覆盖配置中的 agy 执行模式（accept-edits / auto / plan）。",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="覆盖配置中的模型 slug。",
    )
    parser.add_argument(
        "--dangerously-skip-permissions",
        action="store_true",
        default=None,
        help="跳过所有工具权限确认（覆盖配置）。",
    )
    parser.add_argument(
        "--timeout",
        dest="print_timeout",
        default=None,
        help="覆盖配置中的 --print-timeout（例如 15m）。",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="覆盖配置中的事件日志目录。",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="以 JSON 格式输出本轮执行结果摘要。",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        conversation_id = validate_conversation_id(args.conversation)
        prompt = read_prompt(args.message, args.file)
        skip_perms = (
            True
            if args.dangerously_skip_permissions
            else config.dangerously_skip_permissions
        )

        def _stream_printer(event: dict[str, Any]) -> None:
            if args.emit_json:
                return
            if event.get("event") == "step_update":
                su = event.get("step_update", {})
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    sys.stdout.write(delta)
                    sys.stdout.flush()

        result = run_prompt(
            prompt,
            conversation_id=conversation_id,
            cwd=args.cwd,
            agy_executable=args.agy_executable or config.agy_executable,
            log_dir=args.log_dir if args.log_dir is not None else config.protocol_log_dir,
            timezone=config.timezone,
            mode=args.mode if args.mode is not None else config.agy_mode,
            model=args.model if args.model is not None else config.agy_model,
            dangerously_skip_permissions=skip_perms,
            print_timeout=(
                args.print_timeout if args.print_timeout is not None else config.print_timeout
            ),
            on_event=_stream_printer,
        )
    except (ConfigError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if args.emit_json:
        print(json.dumps(result.as_dict(), ensure_ascii=False))
    else:
        if result.response_text and not result.response_text.endswith("\n"):
            sys.stdout.write("\n")
        if result.error:
            print(f"[FFa] {result.outcome}: {result.error}", file=sys.stderr)

    if result.outcome == "completed":
        return 0
    if result.outcome == "interrupted_or_unknown":
        return 130
    return result.returncode if result.returncode not in (None, 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
