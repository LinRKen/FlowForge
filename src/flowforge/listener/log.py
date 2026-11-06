"""Append raw app-server protocol messages to per-thread daily JSONL logs."""

from __future__ import annotations

import fcntl
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flowforge.config import load_config


_THREAD_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def validate_thread_id(thread_id: str) -> str:
    """Reject IDs that could escape the per-thread log directory layout."""
    if not isinstance(thread_id, str) or _THREAD_ID_PATTERN.fullmatch(thread_id) is None:
        raise ValueError("thread ID must be a safe single filename component")
    return thread_id


class ProtocolLog:
    """Persist each JSON-RPC message as one timestamped JSONL record."""

    def __init__(
        self,
        thread_id: str,
        log_dir: Path | None = None,
        *,
        timezone: ZoneInfo | None = None,
    ) -> None:
        self.thread_id = validate_thread_id(thread_id)
        config = load_config() if log_dir is None or timezone is None else None
        self.log_dir = Path(log_dir if log_dir is not None else config.protocol_log_dir).expanduser()
        self.timezone = timezone if timezone is not None else config.timezone

    def path_for(self, recorded_at: datetime | None = None) -> Path:
        timestamp = recorded_at or datetime.now(self.timezone)
        if timestamp.utcoffset() is None:
            raise ValueError("record timestamp must include a timezone")
        local_timestamp = timestamp.astimezone(self.timezone)
        return (
            self.log_dir
            / local_timestamp.date().isoformat()
            / f"{self.thread_id}.jsonl"
        )

    def record(
        self,
        direction: str,
        message: Any,
        *,
        recorded_at: datetime | None = None,
    ) -> Path:
        if direction not in {"client", "server", "server_invalid"}:
            raise ValueError(f"unsupported protocol direction: {direction}")
        timestamp = recorded_at or datetime.now(self.timezone)
        if timestamp.utcoffset() is None:
            raise ValueError("record timestamp must include a timezone")
        timestamp = timestamp.astimezone(self.timezone)
        entry = {
            "recorded_at": timestamp.isoformat(timespec="milliseconds"),
            "direction": direction,
            "message": message,
        }
        line = (
            json.dumps(entry, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        destination = self.path_for(timestamp)
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            view = memoryview(line)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return destination
