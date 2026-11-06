#!/usr/bin/env python3
"""Send one prompt to an existing Codex thread through ``codex queue``."""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

# Prompt delivery and notify callbacks continue sharing the established local history format.
_REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

from operation.history import (  # noqa: E402
    DEFAULT_HISTORY_DIR,
    HISTORY_TIMEZONE,
    HistoryError,
    append_record,
)
from flowforge.config import ConfigError, load_config  # noqa: E402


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


def send_prompt(
    thread_id: str,
    prompt: str,
    *,
    codex_command: str = "codex",
    history_dir: Path = DEFAULT_HISTORY_DIR,
    local_timezone: ZoneInfo | None = None,
) -> int:
    """Send ``prompt`` to ``thread_id`` and return codex's exit status."""
    if not thread_id.strip():
        raise ValueError("thread-id 不能为空。")
    try:
        thread_id = str(UUID(thread_id))
    except ValueError as exc:
        raise ValueError("--thread 必须是 UUID 格式的真实 thread ID；不支持会话名称。") from exc
    if not prompt.strip():
        raise ValueError("prompt 不能为空。")

    local_timezone = local_timezone or HISTORY_TIMEZONE
    request_id = uuid4().hex
    try:
        append_record(thread_id, {
            "type": "input", "request_id": request_id, "message": prompt,
        }, history_dir, local_timezone=local_timezone)
    except (OSError, ValueError) as exc:
        raise HistoryError(f"尚未投递：保存输入历史失败：{exc}") from exc

    command = (
        codex_command,
        "queue",
        "--thread",
        thread_id,
        "--message",
        prompt,
    )
    try:
        completed = subprocess.run(command, check=False, capture_output=True)
    except (OSError, KeyboardInterrupt) as exc:
        try:
            append_record(thread_id, {
                "type": "delivery", "request_id": request_id,
                "status": "interrupted" if isinstance(exc, KeyboardInterrupt) else "call_failed",
                "returncode": None,
                "error": f"{type(exc).__name__}: {exc}",
            }, history_dir, local_timezone=local_timezone)
        except (OSError, ValueError) as history_exc:
            raise HistoryError(
                f"queue 调用异常（{type(exc).__name__}: {exc}），且保存投递结果失败：{history_exc}；"
                "请检查实际状态后再决定是否重试。"
            ) from history_exc
        raise

    stdout = completed.stdout.decode("utf-8", errors="replace")
    stderr = completed.stderr.decode("utf-8", errors="replace")
    try:
        append_record(thread_id, {
            "type": "delivery", "request_id": request_id, "status": "exited",
            "returncode": completed.returncode, "stdout": stdout, "stderr": stderr,
        }, history_dir, local_timezone=local_timezone)
    except (OSError, ValueError) as exc:
        raise HistoryError(
            f"queue 已退出（退出码 {completed.returncode}），但保存投递结果失败：{exc}；"
            "请检查实际状态后再决定是否重试。"
        ) from exc
    finally:
        sys.stdout.write(stdout)
        sys.stderr.write(stderr)
    return completed.returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="向已有 Codex 会话投递一条 prompt，并记录输入和投递结果。"
    )
    parser.add_argument(
        "--thread",
        required=True,
        help="目标 Codex thread ID（UUID），不接受会话名称",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--message", help="直接提供 prompt 文本")
    source.add_argument("--file", type=Path, help="从 UTF-8 文件读取 prompt")
    parser.add_argument(
        "--codex",
        default=None,
        help="Codex 可执行文件路径，覆盖 YAML 配置",
    )
    parser.add_argument(
        "--config", type=Path, help="FlowForge YAML 配置文件路径",
    )
    parser.add_argument(
        "--history-dir", type=Path,
        help="历史根目录，覆盖 YAML 配置",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        prompt = read_prompt(args.message, args.file)
    except (OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    try:
        config = load_config(args.config)
        codex_executable = args.codex or config.codex_executable
        return send_prompt(
            args.thread,
            prompt,
            codex_command=codex_executable,
            history_dir=(args.history_dir.expanduser() if args.history_dir else config.conversation_history_dir),
            local_timezone=config.timezone,
        )
    except KeyboardInterrupt:
        print("错误：投递过程被中断，是否已入队需检查实际状态。", file=sys.stderr)
        return 130
    except FileNotFoundError:
        print(f"错误：找不到 Codex 命令：{codex_executable}", file=sys.stderr)
        return 127
    except (ConfigError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


__all__ = [
    "DEFAULT_HISTORY_DIR", "HistoryError", "append_record",
    "build_parser", "main", "read_prompt", "send_prompt",
]


if __name__ == "__main__":
    raise SystemExit(main())
