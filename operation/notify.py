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

if __package__:
    from .history import DEFAULT_HISTORY_DIR, append_record, current_time, validate_thread_id
    from .output import EventError, assistant_message
else:
    from history import DEFAULT_HISTORY_DIR, append_record, current_time, validate_thread_id
    from output import EventError, assistant_message


def make_record(raw_argument: str | None) -> dict[str, Any]:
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
        "received_at": current_time().isoformat(timespec="microseconds"),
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


def save_output_history(record: dict[str, Any], history_dir: Path = DEFAULT_HISTORY_DIR) -> Path:
    thread_id, entry = output_entry(record)
    return append_record(thread_id, entry, history_dir,
                         recorded_at=datetime.fromisoformat(record["received_at"]))


def receive_event(
    raw_argument: str | None,
    history_dir: Path = DEFAULT_HISTORY_DIR,
) -> Path:
    """Append one callback to daily history without creating a separate event file."""
    return save_output_history(make_record(raw_argument), history_dir)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="将 notify 原始信息和回复直接追加到 output 历史。")
    parser.add_argument("event", nargs="?", help="Codex 传入的单个 JSON 参数")
    parser.add_argument(
        "--history-dir", type=Path, default=DEFAULT_HISTORY_DIR,
        help="历史根目录，默认是 FlowForge/runtime/history，与调用目录无关",
    )
    args = parser.parse_args(argv)
    record = make_record(args.event)
    try:
        save_output_history(record, args.history_dir)
    except (OSError, ValueError) as exc:
        print(f"notify: 保存输出历史失败：{exc}", file=sys.stderr)
        return 1

    if record["parse_error"] is not None:
        print(f"notify: {record['parse_error']}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
