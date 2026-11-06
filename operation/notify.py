#!/usr/bin/env python3
"""Save each complete notify callback directly in output history."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPOSITORY_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from flowforge.config import ConfigError, load_config  # noqa: E402

if __package__:
    from .history import DEFAULT_HISTORY_DIR, HISTORY_TIMEZONE, append_record, current_time, validate_thread_id
    from .output import EventError, assistant_message
else:
    from history import DEFAULT_HISTORY_DIR, HISTORY_TIMEZONE, append_record, current_time, validate_thread_id
    from output import EventError, assistant_message


def make_record(
    raw_argument: str | None,
    timezone: ZoneInfo | None = None,
) -> dict[str, Any]:
    """Preserve the callback argument and its complete parsed JSON value."""
    payload = None
    parse_error = None
    if raw_argument is None:
        parse_error = "缺少 notify JSON 参数。"
    else:
        try:
            payload = json.loads(raw_argument)
        except json.JSONDecodeError as exc:
            parse_error = str(exc)

    return {
        "received_at": current_time(timezone or HISTORY_TIMEZONE).isoformat(timespec="microseconds"),
        "raw_argument": raw_argument,
        "payload": payload,
        "parse_error": parse_error,
    }


def output_entry(record: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Build an output entry that retains even malformed or non-text callbacks."""
    payload = record["payload"] if isinstance(record.get("payload"), dict) else {}
    thread_id = payload.get("thread-id")
    try:
        validate_thread_id(thread_id)
    except ValueError:
        thread_id = None

    entry = {
        "type": "output",
        "turn_id": payload.get("turn-id") if isinstance(payload.get("turn-id"), str) else None,
        "event_type": payload.get("type") if isinstance(payload.get("type"), str) else None,
        "message": None,
        "notify": record,
    }
    try:
        entry["message"] = assistant_message(record)
    except EventError as exc:
        entry["validation_error"] = str(exc)
    if thread_id is None:
        entry["validation_error"] = entry.get("validation_error", "事件 thread-id 不能安全用作目录名。")
    return thread_id, entry


def save_output_history(
    record: dict[str, Any],
    history_dir: Path | None = None,
    timezone: ZoneInfo | None = None,
) -> Path:
    if history_dir is None or timezone is None:
        config = load_config()
        history_dir = history_dir or config.conversation_history_dir
        timezone = timezone or config.timezone
    thread_id, entry = output_entry(record)
    return append_record(
        thread_id,
        entry,
        history_dir,
        recorded_at=datetime.fromisoformat(record["received_at"]),
        **({} if timezone is None else {"local_timezone": timezone}),
    )


def receive_event(
    raw_argument: str | None,
    history_dir: Path | None = None,
    timezone: ZoneInfo | None = None,
) -> Path:
    """Append one callback to daily history without creating a separate event file."""
    if history_dir is None or timezone is None:
        config = load_config()
        history_dir = history_dir or config.conversation_history_dir
        timezone = timezone or config.timezone
    return save_output_history(make_record(raw_argument, timezone), history_dir, timezone)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="将 notify 原始信息和回复直接追加到 output 历史。")
    parser.add_argument("event", nargs="?", help="Codex 传入的单个 JSON 参数")
    parser.add_argument(
        "--config", type=Path, help="FlowForge YAML 配置文件路径",
    )
    parser.add_argument(
        "--history-dir", type=Path,
        help="历史根目录，覆盖 YAML 配置",
    )
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        history_dir = args.history_dir.expanduser() if args.history_dir else config.conversation_history_dir
        record = make_record(args.event, config.timezone)
        save_output_history(record, history_dir, config.timezone)
    except ConfigError as exc:
        print(f"notify: 配置错误：{exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"notify: 保存输出历史失败：{exc}", file=sys.stderr)
        return 1

    if record["parse_error"] is not None:
        print(f"notify: {record['parse_error']}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
