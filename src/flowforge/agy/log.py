"""Append raw Antigravity CLI invocation and stream-json events to daily JSONL logs."""

from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flowforge.agy.ids import validate_conversation_id
from flowforge.config import load_config

ALLOWED_EVENT_KINDS = frozenset(
    {"invocation_start", "stream_event", "stream_invalid", "invocation_end"}
)


class EventLog:
    """Persist each FFa invocation lifecycle and raw stream-json line as JSONL."""

    def __init__(
        self,
        conversation_id: str,
        log_dir: Path | None = None,
        *,
        timezone: ZoneInfo | None = None,
    ) -> None:
        self.conversation_id = validate_conversation_id(conversation_id)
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
            / f"{self.conversation_id}.jsonl"
        )

    def record(
        self,
        kind: str,
        payload: Any,
        *,
        invocation_id: str,
        recorded_at: datetime | None = None,
    ) -> Path:
        if kind not in ALLOWED_EVENT_KINDS:
            raise ValueError(f"unsupported event log kind: {kind!r}")
        if not isinstance(invocation_id, str) or not invocation_id.strip():
            raise ValueError("invocation_id must be a non-empty string")
        timestamp = recorded_at or datetime.now(self.timezone)
        if timestamp.utcoffset() is None:
            raise ValueError("record timestamp must include a timezone")
        timestamp = timestamp.astimezone(self.timezone)
        entry = {
            "recorded_at": timestamp.isoformat(timespec="milliseconds"),
            "invocation_id": invocation_id,
            "kind": kind,
            "payload": payload,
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
