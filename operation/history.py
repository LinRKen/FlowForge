"""Append local observations to one JSONL file per thread and Shanghai day."""

from __future__ import annotations

import fcntl
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


DEFAULT_HISTORY_DIR = Path(__file__).resolve().parents[1] / "runtime" / "history"
HISTORY_TIMEZONE = ZoneInfo("Asia/Shanghai")


class HistoryError(OSError):
    """A history record could not be appended safely."""


def current_time(local_timezone: ZoneInfo = HISTORY_TIMEZONE) -> datetime:
    return datetime.now(local_timezone)


def validate_thread_id(thread_id: str) -> None:
    """Require an identifier that can be used as a single directory name."""
    if not isinstance(thread_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", thread_id) is None:
        raise ValueError("thread-id 必须是安全的单个目录名，不能包含路径或空白。")


def append_record(
    thread_id: str | None,
    entry: dict[str, Any],
    history_dir: Path = DEFAULT_HISTORY_DIR,
    *,
    recorded_at: datetime | None = None,
    local_timezone: ZoneInfo = HISTORY_TIMEZONE,
) -> Path:
    """Append a complete line while holding a lock shared by all writers."""
    if thread_id is not None:
        validate_thread_id(thread_id)
    if "recorded_at" in entry or "thread_id" in entry:
        raise ValueError("历史内容不能覆盖 recorded_at 或 thread_id。")
    timestamp = recorded_at if recorded_at is not None else current_time(local_timezone)
    if timestamp.utcoffset() is None:
        raise ValueError("历史时间必须包含时区。")
    timestamp = timestamp.astimezone(local_timezone)
    record = {
        "recorded_at": timestamp.isoformat(timespec="microseconds"),
        "thread_id": thread_id,
        **entry,
    }
    line = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    destination = history_dir / (thread_id if thread_id is not None else "_unassigned") / f"{timestamp.date().isoformat()}.jsonl"
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("a+b") as output:
            fcntl.flock(output.fileno(), fcntl.LOCK_EX)
            output.seek(0, os.SEEK_END)
            if output.tell():
                output.seek(-1, os.SEEK_END)
                if output.read(1) != b"\n":
                    raise HistoryError("末行不完整，请检查文件后再继续；未追加新记录。")
            output.write(line)
            output.flush()
            os.fsync(output.fileno())
    except OSError as exc:
        raise HistoryError(f"写入历史文件 {destination} 失败：{exc}") from exc
    return destination
