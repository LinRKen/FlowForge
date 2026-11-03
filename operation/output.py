#!/usr/bin/env python3
"""Read output records from daily history without executing their contents."""

from __future__ import annotations

import argparse
import fcntl
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any


class EventError(ValueError):
    """A saved event cannot supply the requested output."""


def load_output(history_path: Path, *, line: int | None = None) -> tuple[int, dict[str, Any]]:
    """Select a physical JSONL line, or the last output record by default."""
    if line is not None and line < 1:
        raise EventError("--line 必须大于 0。")
    selected = None
    try:
        with history_path.open(encoding="utf-8") as source:
            fcntl.flock(source.fileno(), fcntl.LOCK_SH)
            for number, text in enumerate(source, start=1):
                if line is not None and number != line:
                    continue
                try:
                    record = json.loads(text)
                except ValueError as exc:
                    raise EventError(f"历史第 {number} 行不是有效 JSON：{exc}") from exc
                if not isinstance(record, dict):
                    raise EventError(f"历史第 {number} 行必须是 JSON 对象。")
                if record.get("type") == "output":
                    selected = number, record
                elif line is not None:
                    raise EventError(f"历史第 {number} 行不是 output 记录。")
                if line is not None:
                    break
    except (OSError, ValueError) as exc:
        raise EventError(f"无法读取历史文件 {history_path}：{exc}") from exc
    if selected is None:
        detail = f"第 {line} 行不存在" if line is not None else "没有 output 记录"
        raise EventError(f"历史文件 {history_path}：{detail}。")
    return selected


def event_payload(record: dict[str, Any]) -> dict[str, Any]:
    """Validate the fields needed to identify and read a conversation event."""
    if not isinstance(record, dict):
        raise EventError("notify 记录必须是 JSON 对象。")
    if record.get("parse_error") is not None:
        raise EventError(f"原始通知解析失败：{record['parse_error']}")
    payload = record.get("payload")
    if not isinstance(payload, dict):
        raise EventError("事件 payload 必须是 JSON 对象。")

    for field in ("type", "thread-id", "turn-id"):
        if not isinstance(payload.get(field), str) or not payload[field].strip():
            raise EventError(f"事件字段 {field} 必须是非空字符串。")
    messages = payload.get("input-messages")
    if not isinstance(messages, list) or any(not isinstance(item, str) for item in messages):
        raise EventError("事件字段 input-messages 必须是字符串列表。")
    return payload


def assistant_message(record: dict[str, Any], *, thread_id: str | None = None) -> str:
    """Extract the original assistant text, optionally checking its thread."""
    payload = event_payload(record)
    if thread_id is not None and payload["thread-id"] != thread_id:
        raise EventError(
            f"事件 thread-id 不匹配：期望 {thread_id}，实际 {payload['thread-id']}。"
        )
    if "last-assistant-message" not in payload:
        raise EventError("事件缺少 last-assistant-message 字段。")
    message = payload["last-assistant-message"]
    if not isinstance(message, str):
        raise EventError("事件没有文本回复：last-assistant-message 不是字符串。")
    return message


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从每日历史的 output 记录提取 Codex 回复正文。")
    parser.add_argument("--history", type=Path, required=True, help="每日历史 JSONL 文件")
    parser.add_argument("--line", type=int, help="指定文件行号（从 1 开始），默认选择最后一条 output")
    parser.add_argument("--thread", help="检查选中的 output 是否属于该 thread-id")
    parser.add_argument("--json", action="store_true", help="输出历史路径、行号和完整 output 记录")
    args = parser.parse_args(argv)

    try:
        number, record = load_output(args.history, line=args.line)
        if not args.json:
            message = assistant_message(record.get("notify", {}), thread_id=args.thread)
        elif args.thread is not None:
            payload = event_payload(record.get("notify", {}))
            if payload["thread-id"] != args.thread:
                raise EventError(f"事件 thread-id 不匹配：期望 {args.thread}，实际 {payload['thread-id']}。")
    except EventError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.json:
        result = {"history_file": str(args.history.resolve()), "line": number, "record": record}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
