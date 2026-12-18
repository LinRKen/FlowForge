"""File-backed War Room storage with forked per-room Ra branches."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from flowforge.config import FlowForgeConfig
from flowforge.ra_bridge import append_thread_summary, is_ra_enabled, run_ra_thread_json
from flowforge.teamwork.blackboard import load_group_blackboard, refresh_group_blackboard
from flowforge.teamwork.protocol import format_spec_summary_for_archive
from flowforge.web.threads import load_threads_registry


_ROOM_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
BRANCH_ROLLOVER_MAX_BYTES = 4 * 1024 * 1024
BRANCH_ROLLOVER_MAX_TURNS = 10


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{uuid4().hex[:8]}")
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


class TeamworkStore:
    """Manage `runtime/rooms/<room_id>/` state, timelines, specs, and isolated branch sessions."""

    def __init__(self, config: FlowForgeConfig) -> None:
        self.config = config
        self.rooms_root = config.runs_dir.parent / "rooms"
        self._lock = threading.RLock()

    def now_iso(self) -> str:
        return datetime.now(self.config.timezone).isoformat(timespec="seconds")

    def validate_room_id(self, room_id: str) -> str:
        cleaned = str(room_id or "").strip()
        if not cleaned or not _ROOM_ID_RE.fullmatch(cleaned):
            raise ValueError(f"非法 room_id：{room_id!r}")
        return cleaned

    def room_dir(self, room_id: str) -> Path:
        return self.rooms_root / self.validate_room_id(room_id)

    def _branches_dir(self, room_id: str) -> Path:
        return self.room_dir(room_id) / "branches"

    def harnesses_override_path(self, room_id: str) -> Path:
        return self._branches_dir(room_id) / "harnesses.room.json"

    def _threads_branch_path(self, room_id: str) -> Path:
        return self._branches_dir(room_id) / "threads.room.json"

    def _branch_state_path(self, room_id: str) -> Path:
        return self._branches_dir(room_id) / "branch_state.json"

    def load_member_branch_state(self, room_id: str, member: str) -> dict[str, Any]:
        """Load per-member War Room branch metadata stored outside ra-thread's threads.room.json."""
        with self._lock:
            spath = self._branch_state_path(room_id)
            if not spath.is_file():
                return {}
            try:
                raw = _read_json(spath)
            except Exception:
                return {}
            if not isinstance(raw, dict):
                return {}
            st = raw.get(member)
            return dict(st) if isinstance(st, dict) else {}

    def save_member_branch_state(
        self,
        room_id: str,
        member: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist per-member War Room branch metadata atomically into branch_state.json."""
        with self._lock:
            spath = self._branch_state_path(room_id)
            raw: dict[str, Any] = {}
            if spath.is_file():
                try:
                    loaded = _read_json(spath)
                    if isinstance(loaded, dict):
                        raw = dict(loaded)
                except Exception:
                    raw = {}
            cleaned = dict(state)
            raw[member] = cleaned
            _atomic_write_json(spath, raw)
            return cleaned

    def list_rooms(self, *, group: str | None = None, include_archived: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            if not self.rooms_root.is_dir():
                return []
            items: list[dict[str, Any]] = []
            for child in sorted(self.rooms_root.iterdir()):
                rpath = child / "room.json"
                if not rpath.is_file():
                    continue
                try:
                    data = _read_json(rpath)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                if group and str(data.get("group") or "") != group:
                    continue
                if not include_archived and data.get("status") == "archived":
                    continue
                spec_path = child / "spec.json"
                if spec_path.is_file():
                    try:
                        spec = _read_json(spec_path)
                        tasks = spec.get("tasks") if isinstance(spec, dict) else []
                        if isinstance(tasks, list):
                            data = {
                                **data,
                                "task_counts": {
                                    "total": len(tasks),
                                    "done": sum(1 for t in tasks if isinstance(t, dict) and t.get("status") == "done"),
                                    "blocked": sum(1 for t in tasks if isinstance(t, dict) and t.get("status") == "blocked"),
                                },
                            }
                    except Exception:
                        pass
                items.append(data)
            items.sort(key=lambda r: str(r.get("updated_at") or r.get("created_at") or ""), reverse=True)
            return items

    def load_room(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            rpath = self.room_dir(room_id) / "room.json"
            if not rpath.is_file():
                raise FileNotFoundError(f"作战群不存在：{room_id}")
            data = _read_json(rpath)
            if not isinstance(data, dict):
                raise ValueError(f"损坏的 room.json：{rpath}")
            return data

    def save_room(self, room: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            room_id = self.validate_room_id(str(room.get("room_id") or ""))
            updated = {**room, "updated_at": self.now_iso()}
            _atomic_write_json(self.room_dir(room_id) / "room.json", updated)
            return updated

    def delete_room(self, room_id: str) -> dict[str, Any]:
        cleaned = self.validate_room_id(room_id)
        with self._lock:
            rdir = self.room_dir(cleaned)
            rpath = rdir / "room.json"
            if not rpath.is_file():
                raise FileNotFoundError(f"作战群不存在：{cleaned}")
            try:
                data = _read_json(rpath)
                title = str(data.get("title") or cleaned) if isinstance(data, dict) else cleaned
            except Exception:
                title = cleaned
            shutil.rmtree(rdir)
            return {
                "ok": True,
                "room_id": cleaned,
                "title": title,
                "deleted": True,
            }

    def load_spec(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            spath = self.room_dir(room_id) / "spec.json"
            if not spath.is_file():
                raise FileNotFoundError(f"作战群 Spec 不存在：{room_id}")
            data = _read_json(spath)
            if not isinstance(data, dict):
                raise ValueError(f"损坏的 spec.json：{spath}")
            return data

    def save_spec(self, room_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            clean_tasks = self._normalize_spec_tasks(spec.get("tasks") or [])
            payload = {
                "goal": str(spec.get("goal") or "").strip(),
                "constraints": [str(c).strip() for c in (spec.get("constraints") or []) if str(c).strip()],
                "interfaces": list(spec.get("interfaces") or []) if isinstance(spec.get("interfaces"), list) else [],
                "tasks": clean_tasks,
                "updated_at": self.now_iso(),
            }
            _atomic_write_json(self.room_dir(room_id) / "spec.json", payload)
            return payload

    def _normalize_spec_tasks(self, raw_tasks: list[Any]) -> list[dict[str, Any]]:
        tasks: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, item in enumerate(raw_tasks, start=1):
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or f"T{idx}").strip() or f"T{idx}"
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            status = str(item.get("status") or "pending").strip().lower()
            if status not in {"pending", "in_progress", "waiting_user", "blocked", "done", "failed"}:
                status = "pending"
            deps = [str(d).strip() for d in (item.get("depends_on") or []) if str(d).strip()]
            exp = [str(a).strip() for a in (item.get("artifacts_expected") or []) if str(a).strip()]
            prod = [str(a).strip() for a in (item.get("artifacts_produced") or []) if str(a).strip()]
            blocker = item.get("blocker")
            tasks.append(
                {
                    "id": tid,
                    "title": str(item.get("title") or tid).strip(),
                    "owner": str(item.get("owner") or "").strip(),
                    "depends_on": deps,
                    "status": status,
                    "artifacts_expected": exp,
                    "artifacts_produced": prod,
                    "summary": str(item.get("summary") or "").strip(),
                    "blocker": str(blocker).strip() if isinstance(blocker, str) and blocker.strip() else None,
                    "updated_at": str(item.get("updated_at") or self.now_iso()),
                }
            )
        return tasks

    def load_timeline(self, room_id: str, *, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            tpath = self.room_dir(room_id) / "timeline.jsonl"
            if not tpath.is_file():
                return []
            items: list[dict[str, Any]] = []
            for line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    items.append(obj)
            if isinstance(limit, int) and limit > 0 and len(items) > limit:
                return items[-limit:]
            return items

    def append_timeline_event(self, room_id: str, event: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            tpath = self.room_dir(room_id) / "timeline.jsonl"
            tpath.parent.mkdir(parents=True, exist_ok=True)
            full = {
                "event_id": str(event.get("event_id") or f"ev-{uuid4().hex[:10]}"),
                "ts": str(event.get("ts") or self.now_iso()),
                **event,
            }
            with open(tpath, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(full, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            return full

    def resolve_registered_threads_map(self) -> dict[str, dict[str, Any]]:
        reg = load_threads_registry(self.config.threads_file)
        registry = reg.get("threads") if isinstance(reg, dict) else []
        return {
            str(item.get("name")): item
            for item in (registry or [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }

    def create_room(
        self,
        *,
        title: str,
        group: str | None = None,
        lead: str | None = None,
        co_leads: list[str] | None = None,
        members: list[str] | None = None,
        goal: str = "",
        constraints: list[str] | None = None,
        interfaces: list[dict[str, Any]] | None = None,
        tasks: list[dict[str, Any]] | None = None,
        allow_peer_clarify: bool = False,
        max_auto_hops: int = 16,
        model_by_harness: dict[str, Any] | None = None,
        effort_by_harness: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cleaned_title = str(title or "").strip()
        if not cleaned_title:
            raise ValueError("作战群名称不能为空")
        if not isinstance(max_auto_hops, int) or max_auto_hops < 1 or max_auto_hops > 50:
            raise ValueError("max_auto_hops 必须为 1–50 的整数")

        by_name = self.resolve_registered_threads_map()
        registry = list(by_name.values())
        if not by_name:
            raise ValueError("threads.json 中未注册任何项目线程")

        explicit_group = group is not None
        eff_group = str(group or "").strip()
        eff_lead = str(lead or "").strip()
        if not eff_lead:
            candidates = [
                item for item in registry
                if isinstance(item, dict)
                and item.get("thread_type") == "lead"
                and (not eff_group or item.get("group") == eff_group)
            ]
            if not candidates:
                raise ValueError(f"未找到可用 Lead 线程（group={eff_group or '*'}），请显式指定 lead")
            eff_lead = str(candidates[0].get("name"))

        if eff_lead not in by_name:
            raise ValueError(f"Lead 线程未在 threads.json 中注册：{eff_lead}")

        ordered_co_leads: list[str] = []
        for cl in (co_leads or []):
            name = str(cl or "").strip()
            if name and name != eff_lead and name not in ordered_co_leads:
                ordered_co_leads.append(name)

        ordered_members: list[str] = [eff_lead]
        for cl in ordered_co_leads:
            if cl not in ordered_members:
                ordered_members.append(cl)
        for m in (members or []):
            name = str(m or "").strip()
            if name and name not in ordered_members:
                ordered_members.append(name)

        missing = [m for m in ordered_members if m not in by_name]
        if missing:
            raise ValueError(f"成员线程未注册：{', '.join(missing)}")

        if not explicit_group:
            eff_group = str(by_name[eff_lead].get("group") or "").strip()
            if not eff_group:
                inferred_groups = [
                    str(by_name[m].get("group") or "").strip()
                    for m in ordered_members[1:]
                    if str(by_name[m].get("group") or "").strip()
                ]
                uniq_groups = list(dict.fromkeys(inferred_groups))
                if len(uniq_groups) == 1:
                    eff_group = uniq_groups[0]

        member_entries = [by_name[m] for m in ordered_members]
        stamp = datetime.now(self.config.timezone).strftime("%Y%m%d-%H%M%S")
        room_id = f"room-{stamp}-{uuid4().hex[:6]}"
        now = self.now_iso()

        norm_models = {
            str(k).strip(): str(v).strip()
            for k, v in (model_by_harness or {}).items()
            if str(k).strip() and v is not None and str(v).strip()
        }
        norm_efforts = {
            str(k).strip(): str(v).strip()
            for k, v in (effort_by_harness or {}).items()
            if str(k).strip() and v is not None and str(v).strip()
        }

        room = {
            "room_id": room_id,
            "title": cleaned_title,
            "group": eff_group,
            "lead": eff_lead,
            "co_leads": ordered_co_leads,
            "members": ordered_members,
            "status": "idle",
            "topology": "multi_lead_star" if ordered_co_leads else "star",
            "allow_peer_clarify": bool(allow_peer_clarify),
            "max_auto_hops": int(max_auto_hops),
            "auto_hops_used": 0,
            "model_by_harness": norm_models,
            "effort_by_harness": norm_efforts,
            "pending_question": None,
            "created_at": now,
            "updated_at": now,
            "archived_at": None,
            "archive_result": None,
            "sync_history": [],
            "last_synced_at": None,
        }

        co_lead_desc = f"，协作 Lead：{', '.join(ordered_co_leads)}" if ordered_co_leads else ""
        with self._lock:
            rdir = self.room_dir(room_id)
            rdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(rdir / "room.json", room)
            spec = self.save_spec(
                room_id,
                {
                    "goal": goal,
                    "constraints": constraints or [],
                    "interfaces": interfaces or [],
                    "tasks": tasks or [],
                },
            )
            self._init_branch_environment(room_id, member_entries)
            self.append_timeline_event(
                room_id,
                {
                    "type": "system",
                    "kind": "room_created",
                    "sender": "system",
                    "content": f"已创建作战群「{cleaned_title}」（主责 Lead：{eff_lead}{co_lead_desc}，成员：{len(ordered_members)} 个隔离分支会话）。",
                },
            )

        return {"room": room, "spec": spec}

    def _build_branch_entry(
        self,
        room_id: str,
        src: dict[str, Any],
        ledgers_dir: Path,
        *,
        default_harness: str = "agy",
        now: str | None = None,
    ) -> dict[str, Any]:
        name = str(src.get("name") or "")
        dst_ledger = ledgers_dir / f"{name}.jsonl"
        if not dst_ledger.is_file():
            src_ledger = src.get("ledger_file")
            if isinstance(src_ledger, str) and src_ledger and Path(src_ledger).is_file():
                shutil.copy2(Path(src_ledger), dst_ledger)
            else:
                dst_ledger.write_text("", encoding="utf-8", newline="\n")
        return {
            "name": name,
            "thread_type": "room_branch",
            "group": src.get("group"),
            "conversation_id": f"{room_id}__{name}",
            "cwd": src.get("cwd"),
            "plans_md": src.get("plans_md"),
            "plans_js": src.get("plans_js"),
            "created_at": now or self.now_iso(),
            "active_harness": str(src.get("active_harness") or default_harness),
            "ledger_file": str(dst_ledger),
            "bindings": {},
        }

    def sync_room_branches_for_members(
        self,
        room_id: str,
        member_entries: list[dict[str, Any]],
    ) -> list[str]:
        """Fork isolated branch ledgers for any newly added room members."""
        with self._lock:
            bdir = self._branches_dir(room_id)
            ledgers_dir = bdir / "ledgers"
            ledgers_dir.mkdir(parents=True, exist_ok=True)
            tpath = self._threads_branch_path(room_id)
            raw_threads = _read_json(tpath) if tpath.is_file() else {"threads": []}
            threads = list(raw_threads.get("threads") or []) if isinstance(raw_threads, dict) else []
            existing_names = {str(t.get("name")) for t in threads if isinstance(t, dict) and t.get("name")}

            default_harness = "agy"
            hcfg_path = self.harnesses_override_path(room_id)
            if hcfg_path.is_file():
                try:
                    raw_cfg = _read_json(hcfg_path)
                    if isinstance(raw_cfg, dict) and raw_cfg.get("default_harness"):
                        default_harness = str(raw_cfg["default_harness"])
                except Exception:
                    pass

            added: list[str] = []
            now = self.now_iso()
            for src in member_entries:
                name = str(src.get("name") or "").strip()
                if not name or name in existing_names:
                    continue
                threads.append(
                    self._build_branch_entry(
                        room_id,
                        src,
                        ledgers_dir,
                        default_harness=default_harness,
                        now=now,
                    )
                )
                existing_names.add(name)
                added.append(name)

            if added:
                _atomic_write_json(tpath, {"threads": threads})
            return added

    def _init_branch_environment(self, room_id: str, member_entries: list[dict[str, Any]]) -> None:
        bdir = self._branches_dir(room_id)
        ledgers_dir = bdir / "ledgers"
        ledgers_dir.mkdir(parents=True, exist_ok=True)

        workspace_root = str((self.config.threads_file.parent.parent if self.config.threads_file else Path("/home/lrk/remote-agy")))
        default_harness = "agy"
        profiles: dict[str, Any] = {}
        if self.config.ra_harness_config is not None and self.config.ra_harness_config.is_file():
            try:
                raw_cfg = _read_json(self.config.ra_harness_config)
                if isinstance(raw_cfg, dict):
                    if isinstance(raw_cfg.get("workspace_root"), str) and raw_cfg["workspace_root"].strip():
                        ws_raw = Path(raw_cfg["workspace_root"]).expanduser()
                        if not ws_raw.is_absolute():
                            ws_raw = (self.config.ra_harness_config.parent / ws_raw).resolve()
                        workspace_root = str(ws_raw)
                    default_harness = str(raw_cfg.get("default_harness") or "agy")
                    if isinstance(raw_cfg.get("profiles"), dict):
                        profiles = copy.deepcopy(raw_cfg["profiles"])
            except Exception:
                pass

        now = self.now_iso()
        branch_threads = [
            self._build_branch_entry(room_id, src, ledgers_dir, default_harness=default_harness, now=now)
            for src in member_entries
        ]

        _atomic_write_json(self._threads_branch_path(room_id), {"threads": branch_threads})
        _atomic_write_json(
            self.harnesses_override_path(room_id),
            {
                "workspace_root": workspace_root,
                "ledgers_dir": str(ledgers_dir),
                "threads_file": str(self._threads_branch_path(room_id)),
                "default_harness": default_harness,
                "profiles": profiles,
            },
        )

    def load_branch_entry(self, room_id: str, member: str) -> dict[str, Any]:
        with self._lock:
            tpath = self._threads_branch_path(room_id)
            if not tpath.is_file():
                raise FileNotFoundError(f"作战群分支配置不存在：{tpath}")
            raw = _read_json(tpath)
            threads = raw.get("threads") if isinstance(raw, dict) else []
            for item in threads or []:
                if isinstance(item, dict) and item.get("name") == member:
                    return item
            raise KeyError(f"成员 {member!r} 不在作战群 {room_id} 中")

    def save_branch_entry(self, room_id: str, updated_entry: dict[str, Any]) -> None:
        with self._lock:
            tpath = self._threads_branch_path(room_id)
            raw = _read_json(tpath)
            threads = raw.get("threads") if isinstance(raw, dict) else []
            target_name = updated_entry.get("name")
            new_threads = [
                updated_entry if isinstance(item, dict) and item.get("name") == target_name else item
                for item in (threads or [])
            ]
            _atomic_write_json(tpath, {"threads": new_threads})

    def ensure_member_branch_ready(
        self,
        room_id: str,
        member: str,
        *,
        harness_override: str | None = None,
    ) -> tuple[dict[str, Any], str, Path | None]:
        """Ensure an isolated branch binding matches main harness and return `(entry, harness, hcfg_path)`."""
        entry = self.load_branch_entry(room_id, member)
        main_harness: str | None = None
        if not harness_override:
            try:
                main_entry = self.resolve_registered_threads_map().get(member)
                if isinstance(main_entry, dict) and main_entry.get("active_harness"):
                    main_harness = str(main_entry["active_harness"]).strip()
            except Exception:
                main_harness = None
        eff_harness = str(harness_override or main_harness or entry.get("active_harness") or "agy").strip()
        hcfg = self.harnesses_override_path(room_id)
        bindings = entry.get("bindings") if isinstance(entry.get("bindings"), dict) else {}

        needs_switch = eff_harness != str(entry.get("active_harness") or "")
        needs_cold = eff_harness != "agy" and not isinstance(bindings.get(eff_harness), dict)
        if needs_switch or needs_cold:
            if is_ra_enabled(self.config) and hcfg.is_file():
                try:
                    raw_hcfg = _read_json(hcfg)
                    profiles = raw_hcfg.get("profiles") if isinstance(raw_hcfg, dict) else {}
                    if isinstance(profiles, dict) and eff_harness in profiles:
                        args = ["switch", member, eff_harness]
                        if needs_cold:
                            args.append("--eager")
                        run_ra_thread_json(
                            self.config,
                            args,
                            harness_config_override=hcfg,
                        )
                        entry = self.load_branch_entry(room_id, member)
                except Exception:
                    pass
            if str(entry.get("active_harness") or "") != eff_harness:
                entry = {**entry, "active_harness": eff_harness}
                self.save_branch_entry(room_id, entry)

        return entry, eff_harness, (hcfg if hcfg.is_file() else None)

    def record_branch_agy_binding(self, room_id: str, member: str, conversation_id: str) -> dict[str, Any]:
        entry = self.load_branch_entry(room_id, member)
        bindings = dict(entry.get("bindings") or {})
        if not isinstance(bindings.get("agy"), dict):
            bindings["agy"] = {
                "session_id": conversation_id,
                "synced_up_to_seq": 0,
                "native_cursor": {},
                "injected_keys": [],
                "pending_delta_from_seq": None,
            }
        else:
            bindings["agy"] = {**bindings["agy"], "session_id": conversation_id}
        updated = {**entry, "conversation_id": conversation_id, "bindings": bindings}
        self.save_branch_entry(room_id, updated)
        return updated

    def sync_member_branch(self, room_id: str, member: str, from_harness: str) -> None:
        hcfg = self.harnesses_override_path(room_id)
        if not is_ra_enabled(self.config) or not hcfg.is_file():
            return
        try:
            raw_hcfg = _read_json(hcfg)
            profiles = raw_hcfg.get("profiles") if isinstance(raw_hcfg, dict) else {}
            if not isinstance(profiles, dict) or from_harness not in profiles:
                return
            entry = self.load_branch_entry(room_id, member)
            bindings = entry.get("bindings") or {}
            if not isinstance(bindings.get(from_harness), dict):
                return
            run_ra_thread_json(
                self.config,
                ["sync", member, "--from", from_harness],
                harness_config_override=hcfg,
            )
        except Exception:
            pass

    def maybe_rollover_member_branch(
        self,
        room_id: str,
        member: str,
        harness: str,
        *,
        max_bytes: int = BRANCH_ROLLOVER_MAX_BYTES,
        max_turns: int = BRANCH_ROLLOVER_MAX_TURNS,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Rotate overly large or long-lived CLI branch sessions while preserving the clean branch ledger."""
        entry = self.load_branch_entry(room_id, member)
        if harness == "agy":
            return entry, None
        bindings = entry.get("bindings") if isinstance(entry.get("bindings"), dict) else {}
        b_obj = bindings.get(harness) if isinstance(bindings.get(harness), dict) else None
        if not isinstance(b_obj, dict):
            return entry, None

        old_sid = str(b_obj.get("session_id") or "")
        native_raw = str(b_obj.get("native_path") or "").strip()
        old_bytes = 0
        if native_raw:
            try:
                np = Path(native_raw).expanduser()
                if np.is_file():
                    old_bytes = np.stat().st_size
            except OSError:
                old_bytes = 0
        turns_since = int(self.load_member_branch_state(room_id, member).get("turns_since_rollover") or 0)

        reasons: list[str] = []
        if max_bytes > 0 and old_bytes >= max_bytes:
            reasons.append(f"会话体积 {old_bytes / (1024 * 1024):.2f} MB ≥ {max_bytes / (1024 * 1024):.2f} MB")
        if max_turns > 0 and turns_since >= max_turns:
            reasons.append(f"连续执行 {turns_since} 轮 ≥ {max_turns} 轮")
        if not reasons:
            return entry, None

        reason = "，".join(reasons)
        self.sync_member_branch(room_id, member, harness)

        refreshed = self.load_branch_entry(room_id, member)
        new_bindings = dict(refreshed.get("bindings") or {})
        new_bindings.pop(harness, None)
        bstate = self.load_member_branch_state(room_id, member)
        next_rollover_count = int(bstate.get("rollover_count") or 0) + 1
        self.save_branch_entry(room_id, {**refreshed, "bindings": new_bindings})
        self.save_member_branch_state(
            room_id,
            member,
            {
                **bstate,
                "initialized_session_id": None,
                "blackboard_hash": None,
                "turns_since_rollover": 0,
                "rollover_count": next_rollover_count,
                "last_rollover_at": self.now_iso(),
            },
        )

        ready_entry, _, _ = self.ensure_member_branch_ready(room_id, member, harness_override=harness)
        new_b = (ready_entry.get("bindings") or {}).get(harness) if isinstance(ready_entry.get("bindings"), dict) else None
        new_sid = str((new_b or {}).get("session_id") or ready_entry.get("conversation_id") or "")
        return ready_entry, {
            "old_session_id": old_sid,
            "new_session_id": new_sid,
            "old_bytes": old_bytes,
            "turns_since_rollover": turns_since,
            "reason": reason,
            "rollover_count": next_rollover_count,
        }

    def record_branch_turn_state(
        self,
        room_id: str,
        member: str,
        *,
        session_id: str,
        blackboard_hash: str,
    ) -> dict[str, Any]:
        """Record initialized session, blackboard digest, and completed turn counter in branch_state.json."""
        with self._lock:
            bstate = self.load_member_branch_state(room_id, member)
            prev_sid = str(bstate.get("initialized_session_id") or "")
            prev_turns = int(bstate.get("turns_since_rollover") or 0)
            next_turns = (prev_turns + 1) if (session_id and prev_sid == session_id) else 1
            updated = {
                **bstate,
                "initialized_session_id": session_id or prev_sid or None,
                "blackboard_hash": blackboard_hash,
                "turns_since_rollover": next_turns,
            }
            return self.save_member_branch_state(room_id, member, updated)

    def build_archive_preview(self, room_id: str, *, mode: str = "archive") -> dict[str, Any]:
        room = self.load_room(room_id)
        spec = self.load_spec(room_id)
        timeline = self.load_timeline(room_id)
        eff_mode = "sync" if str(mode or "").strip().lower() in {"sync", "checkpoint"} else "archive"
        sync_history = room.get("sync_history") if isinstance(room.get("sync_history"), list) else []
        next_seq = len(sync_history) + 1
        summary = format_spec_summary_for_archive(
            room,
            spec,
            timeline,
            is_checkpoint=(eff_mode == "sync"),
        )
        suggested_title = (
            f"{room.get('title') or room_id} · 阶段同步 #{next_seq}"
            if eff_mode == "sync"
            else f"{room.get('title') or room_id} ({room_id})"
        )
        return {
            "room_id": room_id,
            "mode": eff_mode,
            "sync_count": len(sync_history),
            "title": room.get("title"),
            "group": room.get("group"),
            "lead": room.get("lead"),
            "members": list(room.get("members") or []),
            "suggested_title": suggested_title,
            "suggested_summary": summary,
        }

    def _squash_merge_to_mainlines(
        self,
        *,
        room: dict[str, Any],
        targets: list[str],
        title: str,
        summary: str,
        summary_file: Path,
        origin_harness: str,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        summary_file.parent.mkdir(parents=True, exist_ok=True)
        summary_file.write_text(summary, encoding="utf-8", newline="\n")
        merge_results: list[dict[str, Any]] = []
        if is_ra_enabled(self.config):
            for target in targets:
                try:
                    res = append_thread_summary(
                        self.config,
                        target,
                        title=title,
                        summary_file=summary_file,
                        origin_harness=origin_harness,
                    )
                    merge_results.append(
                        {
                            "thread": target,
                            "ok": True,
                            "appended_count": res.get("appended_count"),
                            "ledger_seq": res.get("ledger_seq"),
                        }
                    )
                except Exception as exc:
                    merge_results.append({"thread": target, "ok": False, "error": str(exc)})
        else:
            for target in targets:
                merge_results.append({"thread": target, "ok": True, "skipped_ra": True})

        bb_res = None
        if room.get("group"):
            try:
                bb_res = refresh_group_blackboard(self.config, str(room["group"]))
            except Exception:
                bb_res = None
        return merge_results, bb_res

    def checkpoint_sync_to_mainline(
        self,
        room_id: str,
        *,
        targets: list[str] | None = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> dict[str, Any]:
        room = self.load_room(room_id)
        spec = self.load_spec(room_id)
        timeline = self.load_timeline(room_id)

        sync_history = list(room.get("sync_history") or [])
        seq = len(sync_history) + 1
        eff_targets = [
            str(m).strip() for m in (targets if targets is not None else (room.get("members") or [])) if str(m).strip()
        ]
        eff_title = str(title or "").strip() or f"{room.get('title') or room_id} · 阶段同步 #{seq}"
        eff_summary = str(summary or "").strip() or format_spec_summary_for_archive(
            room, spec, timeline, is_checkpoint=True
        )
        summary_file = self.room_dir(room_id) / "checkpoints" / f"checkpoint_{seq:02d}.md"
        merge_results, bb_res = self._squash_merge_to_mainlines(
            room=room,
            targets=eff_targets,
            title=eff_title,
            summary=eff_summary,
            summary_file=summary_file,
            origin_harness="teamwork-checkpoint",
        )

        now = self.now_iso()
        sync_entry = {
            "seq": seq,
            "ts": now,
            "title": eff_title,
            "targets": merge_results,
        }
        sync_history.append(sync_entry)
        updated_room = self.save_room(
            {
                **room,
                "sync_history": sync_history,
                "last_synced_at": now,
            }
        )
        ev = self.append_timeline_event(
            room_id,
            {
                "type": "system",
                "kind": "checkpoint_synced",
                "sender": "system",
                "content": f"已将阶段结论「{eff_title}」同步回 {len(eff_targets)} 条主线台账（作战群保持开启，可继续讨论或布置新任务）。",
                "sync_result": sync_entry,
            },
        )
        return {
            "ok": True,
            "room": updated_room,
            "sync_result": sync_entry,
            "blackboard": bb_res,
            "event": ev,
        }

    def archive_squash_merge(
        self,
        room_id: str,
        *,
        targets: list[str] | None = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> dict[str, Any]:
        room = self.load_room(room_id)
        spec = self.load_spec(room_id)
        timeline = self.load_timeline(room_id)

        eff_targets = [
            str(m).strip() for m in (targets if targets is not None else (room.get("members") or [])) if str(m).strip()
        ]
        eff_title = str(title or "").strip() or f"{room.get('title') or room_id} ({room_id})"
        eff_summary = str(summary or "").strip() or format_spec_summary_for_archive(room, spec, timeline)

        merge_results, bb_res = self._squash_merge_to_mainlines(
            room=room,
            targets=eff_targets,
            title=eff_title,
            summary=eff_summary,
            summary_file=self.room_dir(room_id) / "archive_summary.md",
            origin_harness="teamwork-archive",
        )

        now = self.now_iso()
        updated_room = self.save_room(
            {
                **room,
                "status": "archived",
                "archived_at": now,
                "archive_result": {
                    "title": eff_title,
                    "targets": merge_results,
                },
            }
        )
        arch_ev = self.append_timeline_event(
            room_id,
            {
                "type": "system",
                "kind": "archived",
                "sender": "system",
                "content": f"作战群已归档并 Squash Merge 至 {len(eff_targets)} 条主线台账（群聊已转为只读历史）。",
                "archive_result": updated_room["archive_result"],
            },
        )
        return {
            "room": updated_room,
            "archive_result": updated_room["archive_result"],
            "blackboard": bb_res,
            "event": arch_ev,
        }

    def load_room_blackboard(self, room_id: str) -> dict[str, Any] | None:
        room = self.load_room(room_id)
        group = str(room.get("group") or "").strip()
        if not group:
            return None
        res = load_group_blackboard(self.config, group, refresh_if_missing=True)
        return res.get("data") if res.get("ok") and isinstance(res.get("data"), dict) else None

    def summarize_cross_room_activity(
        self,
        room_id: str,
        member: str,
        *,
        max_items: int = 6,
    ) -> list[str]:
        """Collect concise unmerged task/artifact directory from other active rooms."""
        try:
            cur_room = self.load_room(room_id)
        except Exception:
            return []
        cur_group = str(cur_room.get("group") or "").strip()
        own_notes: list[str] = []
        group_notes: list[str] = []

        for other in self.list_rooms():
            other_id = str(other.get("room_id") or "")
            if not other_id or other_id == room_id:
                continue
            if other.get("status") == "archived":
                continue
            other_members = list(other.get("members") or [])
            other_group = str(other.get("group") or "").strip()
            member_in_other = member in other_members
            same_group = bool(cur_group and other_group and other_group == cur_group)
            if not member_in_other and not same_group:
                continue

            other_title = str(other.get("title") or other_id).strip()
            try:
                other_spec = self.load_spec(other_id)
            except Exception:
                other_spec = {}
            tasks = other_spec.get("tasks") if isinstance(other_spec.get("tasks"), list) else []

            added_for_room = False
            for t in tasks:
                if not isinstance(t, dict):
                    continue
                t_owner = str(t.get("owner") or "").strip()
                t_status = str(t.get("status") or "pending").strip()
                arts = [str(a).strip() for a in (t.get("artifacts_produced") or []) if str(a).strip()]
                if not arts:
                    arts = [str(a).strip() for a in (t.get("artifacts_expected") or []) if str(a).strip()][:2]
                arts_str = f" | 产物={', '.join(arts[:2])}" if arts else ""
                tid = str(t.get("id") or "?")
                ttitle = str(t.get("title") or "").strip()[:48]
                if t_owner == member and t_status in {"in_progress", "done", "blocked", "waiting_user"}:
                    own_notes.append(f"[{other_title}] [{tid}] {ttitle} ({t_status}{arts_str})")
                    added_for_room = True
                elif same_group and t_status in {"in_progress", "done"} and arts:
                    group_notes.append(f"[{other_title}] [{tid}] {ttitle} (owner={t_owner or '-'}, {t_status}{arts_str})")
                    added_for_room = True

            if not added_for_room and member_in_other:
                sync_hist = other.get("sync_history") if isinstance(other.get("sync_history"), list) else []
                if sync_hist and isinstance(sync_hist[-1], dict):
                    last_sync = str(sync_hist[-1].get("title") or "").strip()
                    if last_sync:
                        own_notes.append(f"[{other_title}] 最近阶段同步：{last_sync[:64]}")
                        added_for_room = True
                if not added_for_room:
                    goal = str(other_spec.get("goal") or "").strip()
                    status_lbl = str(other.get("status") or "idle")
                    if goal or status_lbl in {"running", "waiting_user", "completed"}:
                        summary = f"目标：{goal[:64]}" if goal else f"状态={status_lbl}"
                        own_notes.append(f"[{other_title}] ({status_lbl}) {summary}")

        merged = own_notes + group_notes
        deduped: list[str] = []
        seen: set[str] = set()
        for item in merged:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
            if len(deduped) >= max_items:
                break
        return deduped
