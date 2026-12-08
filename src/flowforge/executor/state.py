"""Atomic per-run ledger storage under runtime/runs/<run_id>/."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flowforge.agy.ids import validate_conversation_id
from flowforge.defaults import LOG_TIMEZONE

ALLOWED_RUN_STATUSES = frozenset(
    {"pending", "running", "paused", "failed", "interrupted", "completed", "aborted"}
)


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON atomically via sibling temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


class RunStore:
    """File-backed state and evidence store for a single FFa plan run."""

    def __init__(self, runs_dir: Path, run_id: str) -> None:
        self.runs_dir = Path(runs_dir).expanduser()
        self.run_id = validate_conversation_id(run_id)
        self.run_dir = self.runs_dir / self.run_id
        self.meta_path = self.run_dir / "meta.json"
        self.plan_snapshot_path = self.run_dir / "plan_snapshot.json"
        self.state_path = self.run_dir / "state.json"
        self.events_path = self.run_dir / "events.jsonl"
        self.pause_flag_path = self.run_dir / "pause.flag"
        self.units_dir = self.run_dir / "units"

    def exists(self) -> bool:
        return self.meta_path.is_file() and self.state_path.is_file() and self.plan_snapshot_path.is_file()

    def initialize(
        self,
        *,
        project_root: Path,
        conversation_id: str,
        plan_source_path: Path,
        plan_raw: dict[str, Any],
        breakpoints: list[int],
        harness: str = "agy",
        thread_name: str | None = None,
        effort: str | None = None,
        timezone: ZoneInfo = LOG_TIMEZONE,
    ) -> None:
        if self.run_dir.exists():
            raise FileExistsError(f"run 目录已存在：{self.run_dir}")
        self.units_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone).isoformat(timespec="milliseconds")
        atomic_write_json(
            self.meta_path,
            {
                "run_id": self.run_id,
                "project_root": str(project_root.resolve()),
                "conversation_id": conversation_id,
                "harness": (harness or "agy").strip().lower(),
                "thread_name": thread_name,
                "effort": effort,
                "plan_source_path": str(plan_source_path.resolve()),
                "created_at": now,
            },
        )
        atomic_write_json(self.plan_snapshot_path, plan_raw)
        atomic_write_json(
            self.state_path,
            {
                "run_id": self.run_id,
                "status": "pending",
                "last_unit_index": None,
                "last_unit_id": None,
                "next_unit_index": 0,
                "breakpoints": list(breakpoints),
                "last_outcome": None,
                "last_attempt_file": None,
                "needs_state_confirmation": False,
                "updated_at": now,
            },
        )

    def read_meta(self) -> dict[str, Any]:
        return read_json(self.meta_path)

    def update_meta(self, patch: dict[str, Any]) -> dict[str, Any]:
        meta = self.read_meta()
        updated = {**meta, **patch}
        atomic_write_json(self.meta_path, updated)
        return updated

    def read_state(self) -> dict[str, Any]:
        return read_json(self.state_path)

    def write_state(self, state: dict[str, Any], *, timezone: ZoneInfo = LOG_TIMEZONE) -> None:
        updated = dict(state)
        updated["updated_at"] = datetime.now(timezone).isoformat(timespec="milliseconds")
        atomic_write_json(self.state_path, updated)

    def read_plan_snapshot(self) -> dict[str, Any]:
        return read_json(self.plan_snapshot_path)

    def next_attempt_number(self, unit_id: int) -> int:
        if not self.units_dir.is_dir():
            return 1
        prefix = f"unit-{unit_id}-attempt-"
        nums: list[int] = []
        for entry in self.units_dir.iterdir():
            if entry.is_file() and entry.name.startswith(prefix) and entry.name.endswith(".json"):
                suffix = entry.name[len(prefix) : -5]
                if suffix.isdigit():
                    nums.append(int(suffix))
        return max(nums, default=0) + 1

    def write_unit_attempt(self, unit_id: int, attempt: int, data: dict[str, Any]) -> Path:
        path = self.units_dir / f"unit-{unit_id}-attempt-{attempt}.json"
        atomic_write_json(path, data)
        return path

    def read_unit_attempt(self, relative_or_name: str) -> dict[str, Any]:
        candidate = Path(relative_or_name)
        if not candidate.is_absolute():
            candidate = self.run_dir / candidate
        return read_json(candidate)

    def append_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        timezone: ZoneInfo = LOG_TIMEZONE,
    ) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "recorded_at": datetime.now(timezone).isoformat(timespec="milliseconds"),
            "event": event_type,
            "payload": payload,
        }
        line = (
            json.dumps(entry, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        fd = os.open(self.events_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

    def set_pause_flag(self, reason: str | None = None, *, timezone: ZoneInfo = LOG_TIMEZONE) -> Path:
        atomic_write_json(
            self.pause_flag_path,
            {
                "requested_at": datetime.now(timezone).isoformat(timespec="milliseconds"),
                "reason": reason or "soft pause requested",
            },
        )
        return self.pause_flag_path

    def consume_pause_flag(self) -> bool:
        if self.pause_flag_path.is_file():
            self.pause_flag_path.unlink(missing_ok=True)
            return True
        return False


def list_runs(
    runs_dir: Path,
    *,
    project_root: Path | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List recorded runs sorted newest-updated first."""
    resolved_runs_dir = Path(runs_dir).expanduser()
    if not resolved_runs_dir.is_dir():
        return []
    target_project = str(project_root.expanduser().resolve()) if project_root is not None else None
    results: list[dict[str, Any]] = []
    for entry in resolved_runs_dir.iterdir():
        if not entry.is_dir():
            continue
        store = RunStore(resolved_runs_dir, entry.name)
        if not store.exists():
            continue
        meta = store.read_meta()
        state = store.read_state()
        if target_project is not None and meta.get("project_root") != target_project:
            continue
        if status is not None and state.get("status") != status:
            continue
        results.append(
            {
                "run_id": meta.get("run_id"),
                "project_root": meta.get("project_root"),
                "conversation_id": meta.get("conversation_id"),
                "harness": meta.get("harness") or "agy",
                "thread_name": meta.get("thread_name"),
                "status": state.get("status"),
                "last_unit_id": state.get("last_unit_id"),
                "next_unit_index": state.get("next_unit_index"),
                "breakpoints": state.get("breakpoints"),
                "needs_state_confirmation": state.get("needs_state_confirmation"),
                "created_at": meta.get("created_at"),
                "updated_at": state.get("updated_at"),
            }
        )
    results.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return results
