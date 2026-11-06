"""Read and follow raw per-thread app-server protocol logs."""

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

from flowforge.config import ConfigError, load_config
from flowforge.listener.log import validate_thread_id


class InterfaceError(ValueError):
    """A protocol log cannot be read or does not match the listener format."""


@dataclass(frozen=True)
class ProtocolRecord:
    """One listener record with accessors for common JSON-RPC identifiers."""

    recorded_at: str
    direction: str
    message: Any

    @classmethod
    def from_mapping(cls, value: Any, *, source: Path, line_number: int) -> ProtocolRecord:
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

        direction = value.get("direction")
        if not isinstance(direction, str) or direction not in {"client", "server", "server_invalid"}:
            raise InterfaceError(f"{source}:{line_number}: unsupported direction {direction!r}")
        if "message" not in value:
            raise InterfaceError(f"{source}:{line_number}: record has no message field")
        return cls(recorded_at=recorded_at, direction=direction, message=value["message"])

    @property
    def method(self) -> str | None:
        if isinstance(self.message, dict) and isinstance(self.message.get("method"), str):
            return self.message["method"]
        return None

    @property
    def params(self) -> dict[str, Any]:
        if isinstance(self.message, dict) and isinstance(self.message.get("params"), dict):
            return self.message["params"]
        return {}

    @property
    def thread_id(self) -> str | None:
        value = self.params.get("threadId")
        return value if isinstance(value, str) else None

    @property
    def turn_id(self) -> str | None:
        value = self.params.get("turnId")
        if isinstance(value, str):
            return value
        turn = self.params.get("turn")
        if isinstance(turn, dict) and isinstance(turn.get("id"), str):
            return turn["id"]
        return None

    @property
    def item_type(self) -> str | None:
        item = self.params.get("item")
        if isinstance(item, dict) and isinstance(item.get("type"), str):
            return item["type"]
        return None

    def as_dict(self) -> dict[str, Any]:
        """Return the listener record shape without modifying the raw message."""
        return {
            "recorded_at": self.recorded_at,
            "direction": self.direction,
            "message": self.message,
        }


def _matches(
    record: ProtocolRecord,
    *,
    direction: str | None,
    method: str | None,
    turn_id: str | None,
) -> bool:
    return (
        (direction is None or record.direction == direction)
        and (method is None or record.method == method)
        and (turn_id is None or record.turn_id == turn_id)
    )


def _read_file(path: Path) -> Iterator[ProtocolRecord]:
    try:
        with path.open("rb") as source:
            line_number = 0
            while True:
                fcntl.flock(source.fileno(), fcntl.LOCK_SH)
                raw_line = source.readline()
                fcntl.flock(source.fileno(), fcntl.LOCK_UN)
                if not raw_line:
                    break
                line_number += 1
                try:
                    value = json.loads(raw_line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise InterfaceError(f"{path}:{line_number}: invalid JSONL record: {exc}") from exc
                yield ProtocolRecord.from_mapping(value, source=path, line_number=line_number)
    except OSError as exc:
        raise InterfaceError(f"cannot read protocol log {path}: {exc}") from exc


def _log_files(thread_id: str, log_dir: Path, day: date | None) -> list[Path]:
    validate_thread_id(thread_id)
    root = Path(log_dir).expanduser()
    if day is not None:
        return [root / day.isoformat() / f"{thread_id}.jsonl"]
    if not root.exists():
        return []
    if not root.is_dir():
        raise InterfaceError(f"log root is not a directory: {root}")
    files: list[tuple[date, Path]] = []
    try:
        for directory in root.iterdir():
            if not directory.is_dir():
                continue
            try:
                log_day = date.fromisoformat(directory.name)
            except ValueError:
                continue
            path = directory / f"{thread_id}.jsonl"
            if path.is_file():
                files.append((log_day, path))
    except OSError as exc:
        raise InterfaceError(f"cannot list protocol log root {root}: {exc}") from exc
    return [path for _, path in sorted(files)]


def iter_records(
    thread_id: str,
    *,
    log_dir: Path | None = None,
    day: date | None = None,
    direction: str | None = None,
    method: str | None = None,
    turn_id: str | None = None,
) -> Iterator[ProtocolRecord]:
    """Iterate matching records in chronological file order, without pairing turns."""
    if direction is not None and direction not in {"client", "server", "server_invalid"}:
        raise ValueError("direction must be client, server, or server_invalid")
    root = log_dir if log_dir is not None else load_config().protocol_log_dir
    for path in _log_files(thread_id, root, day):
        if not path.exists():
            continue
        for record in _read_file(path):
            if _matches(record, direction=direction, method=method, turn_id=turn_id):
                yield record


def follow_records(
    thread_id: str,
    *,
    log_dir: Path | None = None,
    direction: str | None = None,
    method: str | None = None,
    turn_id: str | None = None,
    from_beginning: bool = False,
    poll_interval: float = 0.2,
    timezone: ZoneInfo | None = None,
) -> Iterator[ProtocolRecord]:
    """Yield new records as the current and future daily logs are appended.

    By default, begin at the current end of today's file so a script does not
    accidentally process old events as new ones. Set from_beginning to include
    records already present when following starts.
    """
    validate_thread_id(thread_id)
    if direction is not None and direction not in {"client", "server", "server_invalid"}:
        raise ValueError("direction must be client, server, or server_invalid")
    if poll_interval <= 0:
        raise ValueError("poll_interval must be greater than zero")

    config = load_config() if log_dir is None or timezone is None else None
    root = Path(log_dir if log_dir is not None else config.protocol_log_dir).expanduser()
    local_timezone = timezone if timezone is not None else config.timezone
    current_day = datetime.now(local_timezone).date()
    current_path = root / current_day.isoformat() / f"{thread_id}.jsonl"
    offset = 0
    if not from_beginning and current_path.exists():
        try:
            with current_path.open("rb") as source:
                fcntl.flock(source.fileno(), fcntl.LOCK_SH)
                source.seek(0, 2)
                offset = source.tell()
        except OSError as exc:
            raise InterfaceError(f"cannot inspect protocol log {current_path}: {exc}") from exc
    line_number = 0

    while True:
        today = datetime.now(local_timezone).date()
        if today != current_day:
            current_day = today
            current_path = root / current_day.isoformat() / f"{thread_id}.jsonl"
            offset = 0
            line_number = 0

        if current_path.exists():
            try:
                with current_path.open("rb") as source:
                    fcntl.flock(source.fileno(), fcntl.LOCK_SH)
                    source.seek(offset)
                    raw_line = source.readline()
                    new_offset = source.tell()
                if raw_line:
                    if not raw_line.endswith(b"\n"):
                        raise InterfaceError(f"{current_path}: incomplete final JSONL line")
                    offset = new_offset
                    line_number += 1
                    try:
                        value = json.loads(raw_line)
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise InterfaceError(f"{current_path}: invalid JSONL record: {exc}") from exc
                    record = ProtocolRecord.from_mapping(
                        value, source=current_path, line_number=line_number
                    )
                    if _matches(record, direction=direction, method=method, turn_id=turn_id):
                        yield record
                    continue
            except OSError as exc:
                raise InterfaceError(f"cannot follow protocol log {current_path}: {exc}") from exc
        time.sleep(poll_interval)


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read or follow raw app-server protocol records for one Codex thread."
    )
    parser.add_argument("--thread", required=True, help="Codex thread ID")
    parser.add_argument("--config", type=Path, help="Path to FlowForge YAML config")
    parser.add_argument("--log-dir", type=Path, help="Protocol log root (overrides config)")
    parser.add_argument("--day", type=date.fromisoformat, help="Read only this YYYY-MM-DD log")
    parser.add_argument("--direction", choices=("client", "server", "server_invalid"))
    parser.add_argument("--method", help="Filter by JSON-RPC method")
    parser.add_argument("--turn", dest="turn_id", help="Filter by turn ID")
    parser.add_argument("--follow", action="store_true", help="Follow new records until interrupted")
    parser.add_argument(
        "--from-beginning",
        action="store_true",
        help="With --follow, include records already in today's log",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = create_parser()
    args = parser.parse_args(argv)
    if args.from_beginning and not args.follow:
        parser.error("--from-beginning requires --follow")
    if args.follow and args.day is not None:
        parser.error("--day cannot be combined with --follow; follow always rolls over by day")
    try:
        config = load_config(args.config)
        validate_thread_id(args.thread)
        log_dir = args.log_dir if args.log_dir is not None else config.protocol_log_dir
        records = (
            follow_records(
                args.thread,
                log_dir=log_dir,
                direction=args.direction,
                method=args.method,
                turn_id=args.turn_id,
                from_beginning=args.from_beginning,
                timezone=config.timezone,
            )
            if args.follow
            else iter_records(
                args.thread,
                log_dir=log_dir,
                day=args.day,
                direction=args.direction,
                method=args.method,
                turn_id=args.turn_id,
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
