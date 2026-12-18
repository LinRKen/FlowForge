"""Data models for Canonical Ledger turns and Threads Registry v2."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ_SH = ZoneInfo("Asia/Shanghai")


def now_sh_iso() -> str:
    return datetime.now(TZ_SH).isoformat(timespec="seconds")


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass
class CanonicalTurn:
    seq: int
    turn_id: str
    origin_harness: str
    ts: str
    user_text: str
    assistant_text: str
    tool_summary: str = ""
    native_refs: dict[str, Any] = field(default_factory=dict)
    status: str = "completed"
    error: str | None = None
    tool_evidence: list[dict[str, Any]] = field(default_factory=list)
    token_usage: dict[str, Any] | None = None
    summary_meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CanonicalTurn":
        return cls(
            seq=int(raw["seq"]),
            turn_id=str(raw["turn_id"]),
            origin_harness=str(raw.get("origin_harness", "unknown")),
            ts=str(raw.get("ts", "")),
            user_text=str(raw.get("user_text", "")),
            assistant_text=str(raw.get("assistant_text", "")),
            tool_summary=str(raw.get("tool_summary", "")),
            native_refs=dict(raw.get("native_refs") or {}),
            status=str(raw.get("status") or "completed"),
            error=str(raw["error"]).strip() if raw.get("error") else None,
            tool_evidence=list(raw.get("tool_evidence") or []),
            token_usage=dict(raw["token_usage"]) if isinstance(raw.get("token_usage"), dict) else None,
            summary_meta=dict(raw["summary_meta"]) if isinstance(raw.get("summary_meta"), dict) else None,
        )


@dataclass
class HarnessBinding:
    session_id: str
    native_path: str = ""
    synced_up_to_seq: int = 0
    native_cursor: dict[str, Any] = field(default_factory=dict)
    injected_keys: list[str] = field(default_factory=list)
    pending_delta_from_seq: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "native_path": self.native_path,
            "synced_up_to_seq": self.synced_up_to_seq,
            "native_cursor": self.native_cursor,
            "injected_keys": self.injected_keys[-500:],
            "pending_delta_from_seq": self.pending_delta_from_seq,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HarnessBinding":
        return cls(
            session_id=str(raw["session_id"]),
            native_path=str(raw.get("native_path", "")),
            synced_up_to_seq=int(raw.get("synced_up_to_seq", 0)),
            native_cursor=dict(raw.get("native_cursor") or {}),
            injected_keys=list(raw.get("injected_keys") or []),
            pending_delta_from_seq=raw.get("pending_delta_from_seq"),
        )


@dataclass
class ThreadEntry:
    name: str
    thread_type: str
    group: str | None
    conversation_id: str | None
    cwd: str
    plans_md: str | None
    plans_js: str | None
    created_at: str
    active_harness: str = "agy"
    ledger_file: str = ""
    bindings: dict[str, HarnessBinding | None] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_ledger: str = "", default_harness: str = "agy") -> "ThreadEntry":
        raw_bindings = raw.get("bindings")
        bindings: dict[str, HarnessBinding | None] = {}
        active = str(raw.get("active_harness") or default_harness)
        conv_id = raw.get("conversation_id")

        if isinstance(raw_bindings, dict):
            for k, v in raw_bindings.items():
                bindings[k] = HarnessBinding.from_dict(v) if isinstance(v, dict) else None
        elif conv_id:
            bindings[active] = HarnessBinding(session_id=str(conv_id))

        return cls(
            name=str(raw["name"]),
            thread_type=str(raw.get("thread_type", "project")),
            group=raw.get("group"),
            conversation_id=str(conv_id) if conv_id else None,
            cwd=str(raw["cwd"]),
            plans_md=raw.get("plans_md"),
            plans_js=raw.get("plans_js"),
            created_at=str(raw.get("created_at") or now_sh_iso()),
            active_harness=active,
            ledger_file=str(raw.get("ledger_file") or default_ledger),
            bindings=bindings,
        )

    def sync_mirrored_conversation_id(self) -> None:
        b = self.bindings.get(self.active_harness)
        if b is not None:
            self.conversation_id = b.session_id
        elif self.thread_type == "chat":
            self.conversation_id = self.name
        else:
            self.conversation_id = None

    def to_dict(self) -> dict[str, Any]:
        self.sync_mirrored_conversation_id()
        return {
            "name": self.name,
            "thread_type": self.thread_type,
            "group": self.group,
            "conversation_id": self.conversation_id,
            "cwd": self.cwd,
            "plans_md": self.plans_md,
            "plans_js": self.plans_js,
            "created_at": self.created_at,
            "active_harness": self.active_harness,
            "ledger_file": self.ledger_file,
            "bindings": {
                k: (v.to_dict() if v is not None else None)
                for k, v in self.bindings.items()
            },
        }


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def load_threads_registry(threads_file: Path, ledgers_dir: Path, default_harness: str = "agy") -> tuple[dict[str, Any], list[ThreadEntry]]:
    if not threads_file.exists():
        return {"schema_version": 2, "updated_at": now_sh_iso(), "threads": []}, []
    raw = json.loads(threads_file.read_text(encoding="utf-8"))
    entries: list[ThreadEntry] = []
    for item in raw.get("threads", []):
        name = item["name"]
        group = item.get("group")
        default_name = f"{group}__{name}.jsonl" if group else f"{name}.jsonl"
        default_ledger = str((ledgers_dir / default_name).as_posix())
        entries.append(ThreadEntry.from_dict(item, default_ledger=default_ledger, default_harness=default_harness))
    return raw, entries


def save_threads_registry(threads_file: Path, entries: list[ThreadEntry]) -> None:
    payload = {
        "schema_version": 2,
        "updated_at": now_sh_iso(),
        "threads": [e.to_dict() for e in entries],
    }
    atomic_write_json(threads_file, payload)
