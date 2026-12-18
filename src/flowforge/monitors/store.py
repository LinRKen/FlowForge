"""Persistent JSON storage with write coalescing for FFa Monitors."""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from flowforge.config import FlowForgeConfig

from .models import (
    ACTIVE_LIKE_STATUSES,
    MAX_ACTIVE_GLOBAL,
    MAX_ACTIVE_PER_TARGET,
    MAX_RECENT_EVENTS,
    MonitorConflictError,
    MonitorNotFoundError,
    now_iso,
    target_scope_key,
)


def monitors_root_for_config(config: FlowForgeConfig) -> Path:
    return (config.runs_dir.expanduser().resolve().parent / "monitors").resolve()


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


class MonitorStore:
    """Thread-safe monitor store with write-coalescing for heartbeat updates."""

    def __init__(self, root: Path, *, flush_interval_sec: float = 300.0) -> None:
        self.root = Path(root).expanduser().resolve()
        self.monitors_file = self.root / "monitors.json"
        self.config_file = self.root / "config.json"
        self.flush_interval_sec = float(flush_interval_sec)
        self._lock = threading.RLock()
        self._monitors: dict[str, dict[str, Any]] = {}
        self._config: dict[str, Any] = {
            "default_webhook_url": "",
            "webhook_enabled": True,
            "max_ssh_concurrency": 2,
        }
        self._dirty = False
        self._last_flush_mono = time.monotonic()
        self._load()

    def _load(self) -> None:
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            if self.monitors_file.is_file():
                try:
                    raw = json.loads(self.monitors_file.read_text(encoding="utf-8"))
                    items = raw.get("monitors") if isinstance(raw, dict) else raw
                    if isinstance(items, list):
                        for item in items:
                            if isinstance(item, dict) and item.get("id"):
                                self._monitors[str(item["id"])] = item
                except (OSError, json.JSONDecodeError):
                    pass
            if self.config_file.is_file():
                try:
                    cfg = json.loads(self.config_file.read_text(encoding="utf-8"))
                    if isinstance(cfg, dict):
                        self._config.update(cfg)
                except (OSError, json.JSONDecodeError):
                    pass

    def flush(self, *, force: bool = False) -> bool:
        with self._lock:
            if not self._dirty and not force:
                return False
            if not force and (time.monotonic() - self._last_flush_mono) < self.flush_interval_sec:
                return False
            ordered = sorted(
                self._monitors.values(),
                key=lambda m: str(m.get("created_at") or ""),
                reverse=True,
            )
            _atomic_write_json(
                self.monitors_file,
                {"schema_version": 1, "updated_at": now_iso(), "monitors": ordered},
            )
            self._dirty = False
            self._last_flush_mono = time.monotonic()
            return True

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._config)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "default_webhook_url" in patch:
                url = str(patch.get("default_webhook_url") or "").strip()
                if url and not (url.startswith("http://") or url.startswith("https://")):
                    raise ValueError("default_webhook_url 必须以 http:// 或 https:// 开头")
                self._config["default_webhook_url"] = url
            if "webhook_enabled" in patch:
                self._config["webhook_enabled"] = bool(patch.get("webhook_enabled"))
            if "max_ssh_concurrency" in patch:
                try:
                    val = int(patch["max_ssh_concurrency"])
                    self._config["max_ssh_concurrency"] = max(1, min(6, val))
                except (TypeError, ValueError):
                    pass
            _atomic_write_json(self.config_file, self._config)
            return copy.deepcopy(self._config)

    def create(self, monitor: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            active_all = [m for m in self._monitors.values() if m.get("status") in ACTIVE_LIKE_STATUSES]
            if len(active_all) >= MAX_ACTIVE_GLOBAL:
                raise MonitorConflictError(f"全站活跃监控已达上限（{MAX_ACTIVE_GLOBAL}），请先清理旧监控")
            scope = target_scope_key(monitor)
            active_scope = [m for m in active_all if target_scope_key(m) == scope]
            if len(active_scope) >= MAX_ACTIVE_PER_TARGET:
                raise MonitorConflictError(f"当前会话活跃监控已达上限（{MAX_ACTIVE_PER_TARGET}），请先取消不需要的监控")
            mid = str(monitor["id"])
            self._monitors[mid] = copy.deepcopy(monitor)
            self._dirty = True
            self.flush(force=True)
            return copy.deepcopy(self._monitors[mid])

    def get(self, monitor_id: str) -> dict[str, Any]:
        with self._lock:
            mon = self._monitors.get(str(monitor_id))
            if mon is None:
                raise MonitorNotFoundError(f"找不到监控项：{monitor_id}")
            return copy.deepcopy(mon)

    def list(
        self,
        *,
        room_id: str | None = None,
        chat_id: str | None = None,
        member: str | None = None,
        status: str | None = None,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for m in self._monitors.values():
                t = m.get("target") if isinstance(m.get("target"), dict) else {}
                if room_id and str(t.get("room_id") or "") != room_id:
                    continue
                if chat_id and str(t.get("chat_id") or "") != chat_id:
                    continue
                if member and str(t.get("member") or "") != member:
                    continue
                if status and str(m.get("status") or "") != status:
                    continue
                if active_only and str(m.get("status") or "") not in ACTIVE_LIKE_STATUSES:
                    continue
                out.append(copy.deepcopy(m))
            out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
            return out

    def save(self, monitor: dict[str, Any], *, flush_immediately: bool = False) -> dict[str, Any]:
        with self._lock:
            mid = str(monitor["id"])
            if mid not in self._monitors:
                raise MonitorNotFoundError(f"找不到监控项：{mid}")
            rec = copy.deepcopy(monitor)
            rec["updated_at"] = now_iso()
            rt = rec.get("runtime")
            if isinstance(rt, dict) and isinstance(rt.get("recent_events"), list):
                if len(rt["recent_events"]) > MAX_RECENT_EVENTS:
                    rt["recent_events"] = rt["recent_events"][-MAX_RECENT_EVENTS:]
            self._monitors[mid] = rec
            self._dirty = True
            if flush_immediately:
                self.flush(force=True)
            else:
                self.flush(force=False)
            return copy.deepcopy(rec)

    def delete(self, monitor_id: str) -> dict[str, Any]:
        with self._lock:
            mid = str(monitor_id)
            mon = self._monitors.pop(mid, None)
            if mon is None:
                raise MonitorNotFoundError(f"找不到监控项：{mid}")
            self._dirty = True
            self.flush(force=True)
            return copy.deepcopy(mon)

    def has_active_for_room_owner(
        self,
        room_id: str,
        *,
        exclude_member: str | None = None,
        owner_members: set[str] | None = None,
    ) -> bool:
        """Used by War Room Fan-in: check if another Owner is actively waiting on a monitor."""
        with self._lock:
            for m in self._monitors.values():
                if m.get("status") != "active":
                    continue
                t = m.get("target") if isinstance(m.get("target"), dict) else {}
                if t.get("type") != "room" or str(t.get("room_id") or "") != room_id:
                    continue
                mem = str(t.get("member") or "").strip()
                if not mem or (exclude_member and mem == exclude_member):
                    continue
                if owner_members is not None and mem not in owner_members:
                    continue
                # Only count job-waiting monitors (process_log / artifact / command / timer), not room_watchdog
                pkind = str((m.get("probe") or {}).get("kind") or "")
                if pkind == "room_watchdog":
                    continue
                return True
            return False
