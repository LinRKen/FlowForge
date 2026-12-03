"""Read and follow raw per-conversation FFa agy event logs."""

from __future__ import annotations

import argparse
import fcntl
import json
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flowforge.agy.ids import validate_conversation_id
from flowforge.agy.log import ALLOWED_EVENT_KINDS
from flowforge.config import ConfigError, load_config


class InterfaceError(ValueError):
    """An FFa event log or transcript cannot be read or is malformed."""


@dataclass(frozen=True)
class EventRecord:
    """One FFa event log record preserving the raw payload."""

    recorded_at: str
    invocation_id: str
    kind: str
    payload: Any

    @classmethod
    def from_mapping(cls, value: Any, *, source: Path, line_number: int) -> EventRecord:
        if not isinstance(value, dict):
            raise InterfaceError(f"{source}:{line_number}: record must be a JSON object")
        recorded_at = value.get("recorded_at")
        if not isinstance(recorded_at, str):
            raise InterfaceError(f"{source}:{line_number}: recorded_at must be a string")
        try:
            timestamp = datetime.fromisoformat(recorded_at)
        except ValueError as exc:
            raise InterfaceError(f"{source}:{line_number}: recorded_at is not an ISO timestamp") from exc
        if timestamp.utcoffset() is None:
            raise InterfaceError(f"{source}:{line_number}: recorded_at must include a timezone")

        invocation_id = value.get("invocation_id")
        if not isinstance(invocation_id, str) or not invocation_id.strip():
            raise InterfaceError(f"{source}:{line_number}: invocation_id must be a non-empty string")

        kind = value.get("kind")
        if not isinstance(kind, str) or kind not in ALLOWED_EVENT_KINDS:
            raise InterfaceError(f"{source}:{line_number}: unsupported kind {kind!r}")
        if "payload" not in value:
            raise InterfaceError(f"{source}:{line_number}: record has no payload field")
        return cls(
            recorded_at=recorded_at,
            invocation_id=invocation_id,
            kind=kind,
            payload=value["payload"],
        )

    @property
    def event_type(self) -> str | None:
        if self.kind == "stream_event" and isinstance(self.payload, dict):
            ev = self.payload.get("event")
            return ev if isinstance(ev, str) else None
        return None

    @property
    def step_index(self) -> int | None:
        if self.event_type == "step_update" and isinstance(self.payload, dict):
            su = self.payload.get("step_update")
            if isinstance(su, dict):
                idx = su.get("step_index")
                if isinstance(idx, int) and not isinstance(idx, bool):
                    return idx
        return None

    def as_dict(self) -> dict[str, Any]:
        """Return the event log record shape without modifying the raw payload."""
        return {
            "recorded_at": self.recorded_at,
            "invocation_id": self.invocation_id,
            "kind": self.kind,
            "payload": self.payload,
        }


def _iter_day_dirs(log_dir: Path) -> list[Path]:
    if not log_dir.exists():
        return []
    if not log_dir.is_dir():
        raise InterfaceError(f"log directory is not a directory: {log_dir}")
    dated_dirs: list[tuple[date, Path]] = []
    for entry in log_dir.iterdir():
        if not entry.is_dir():
            continue
        try:
            parsed_day = date.fromisoformat(entry.name)
        except ValueError:
            continue
        dated_dirs.append((parsed_day, entry))
    dated_dirs.sort(key=lambda item: item[0])
    return [entry for _, entry in dated_dirs]


def log_files_for_conversation(
    conversation_id: str,
    *,
    log_dir: Path | None = None,
    day: date | None = None,
) -> list[Path]:
    conversation_id = validate_conversation_id(conversation_id)
    resolved_dir = Path(log_dir if log_dir is not None else load_config().protocol_log_dir).expanduser()
    if day is not None:
        candidate = resolved_dir / day.isoformat() / f"{conversation_id}.jsonl"
        return [candidate] if candidate.is_file() else []
    files: list[Path] = []
    for day_dir in _iter_day_dirs(resolved_dir):
        candidate = day_dir / f"{conversation_id}.jsonl"
        if candidate.is_file():
            files.append(candidate)
    return files


def _matches(
    record: EventRecord,
    *,
    invocation_id: str | None,
    kind: str | None,
    event_type: str | None,
) -> bool:
    if invocation_id is not None and record.invocation_id != invocation_id:
        return False
    if kind is not None and record.kind != kind:
        return False
    if event_type is not None and record.event_type != event_type:
        return False
    return True


def _read_locked_lines(path: Path) -> list[tuple[int, str]]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            try:
                return list(enumerate(handle, start=1))
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (OSError, UnicodeDecodeError) as exc:
        raise InterfaceError(f"cannot read log file {path}: {exc}") from exc


def iter_records(
    conversation_id: str,
    *,
    log_dir: Path | None = None,
    day: date | None = None,
    invocation_id: str | None = None,
    kind: str | None = None,
    event_type: str | None = None,
) -> Iterator[EventRecord]:
    """Yield stored event records for a conversation in chronological file order."""
    for log_file in log_files_for_conversation(conversation_id, log_dir=log_dir, day=day):
        for line_number, raw_line in _read_locked_lines(log_file):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                raw_value = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise InterfaceError(f"{log_file}:{line_number}: invalid JSON: {exc.msg}") from exc
            record = EventRecord.from_mapping(raw_value, source=log_file, line_number=line_number)
            if _matches(record, invocation_id=invocation_id, kind=kind, event_type=event_type):
                yield record


def follow_records(
    conversation_id: str,
    *,
    log_dir: Path | None = None,
    invocation_id: str | None = None,
    kind: str | None = None,
    event_type: str | None = None,
    from_beginning: bool = False,
    poll_interval: float = 0.25,
    timezone: ZoneInfo | None = None,
) -> Iterator[EventRecord]:
    """Follow newly appended records for today and roll over at midnight."""
    conversation_id = validate_conversation_id(conversation_id)
    config = load_config() if log_dir is None or timezone is None else None
    resolved_dir = Path(log_dir if log_dir is not None else config.protocol_log_dir).expanduser()
    resolved_tz = timezone if timezone is not None else config.timezone

    current_day = datetime.now(resolved_tz).date()
    current_path = resolved_dir / current_day.isoformat() / f"{conversation_id}.jsonl"
    offset = 0
    line_number = 0
    initialized_existing = False

    while True:
        today = datetime.now(resolved_tz).date()
        if today != current_day:
            current_day = today
            current_path = resolved_dir / current_day.isoformat() / f"{conversation_id}.jsonl"
            offset = 0
            line_number = 0
            initialized_existing = True

        if current_path.is_file():
            try:
                with current_path.open("r", encoding="utf-8") as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                    try:
                        if not initialized_existing:
                            initialized_existing = True
                            if not from_beginning:
                                for existing in handle:
                                    if existing.strip():
                                        line_number += 1
                                offset = handle.tell()
                                continue
                        handle.seek(offset)
                        lines = handle.readlines()
                        offset = handle.tell()
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except (OSError, UnicodeDecodeError) as exc:
                raise InterfaceError(f"cannot read log file {current_path}: {exc}") from exc

            for raw_line in lines:
                line_number += 1
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    raw_value = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise InterfaceError(f"{current_path}:{line_number}: invalid JSON: {exc.msg}") from exc
                record = EventRecord.from_mapping(
                    raw_value, source=current_path, line_number=line_number
                )
                if _matches(record, invocation_id=invocation_id, kind=kind, event_type=event_type):
                    yield record
        else:
            initialized_existing = True

        time.sleep(poll_interval)


def _parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("day must be YYYY-MM-DD") from exc


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read or follow FFa agy event records as one JSON object per line."
    )
    parser.add_argument("--conversation", "--thread", dest="conversation", required=True)
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--log-dir", type=Path, default=None)
    parser.add_argument("--day", type=_parse_day, default=None)
    parser.add_argument("--invocation-id", default=None)
    parser.add_argument("--kind", choices=sorted(ALLOWED_EVENT_KINDS), default=None)
    parser.add_argument("--event-type", default=None)
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--from-beginning", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = create_parser()
    args = parser.parse_args(argv)
    if args.from_beginning and not args.follow:
        parser.error("--from-beginning requires --follow")
    if args.follow and args.day is not None:
        parser.error("--day cannot be combined with --follow")
    try:
        config = load_config(args.config)
        validate_conversation_id(args.conversation)
        log_dir = args.log_dir if args.log_dir is not None else config.protocol_log_dir
        records = (
            follow_records(
                args.conversation,
                log_dir=log_dir,
                invocation_id=args.invocation_id,
                kind=args.kind,
                event_type=args.event_type,
                from_beginning=args.from_beginning,
                timezone=config.timezone,
            )
            if args.follow
            else iter_records(
                args.conversation,
                log_dir=log_dir,
                day=args.day,
                invocation_id=args.invocation_id,
                kind=args.kind,
                event_type=args.event_type,
            )
        )
        for record in records:
            print(json.dumps(record.as_dict(), ensure_ascii=False, separators=(",", ":")), flush=True)
    except (ConfigError, InterfaceError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
