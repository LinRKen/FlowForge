"""Artifact-centric War Room router and multi-agent execution coordinator."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

from flowforge.config import FlowForgeConfig
from flowforge.runners.base import run_harness_turn
from flowforge.teamwork.protocol import (
    build_member_team_message_prompt,
    parse_ffa_dispatches,
    parse_ffa_questions,
)
from flowforge.teamwork.store import TeamworkStore


_MENTION_RE = re.compile(r"@([A-Za-z0-9._-]+)")
DEFAULT_MEMBER_IDLE_TIMEOUT = "600s"


def _terminate_proc_group(proc: Any, *, grace_seconds: float = 2.5) -> None:
    """Send SIGTERM to the child's process group and follow up with SIGKILL if still alive."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except Exception:
                pass
    else:
        try:
            proc.terminate()
        except Exception:
            pass

    def _force_kill() -> None:
        try:
            if proc.poll() is not None:
                return
            if isinstance(pid, int) and pid > 0:
                os.killpg(pid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            pass

    t = threading.Timer(grace_seconds, _force_kill)
    t.daemon = True
    t.start()


def _member_role(room: dict[str, Any] | None, member: str) -> str:
    if not isinstance(room, dict) or not member:
        return "owner"
    if member == str(room.get("lead") or ""):
        return "lead"
    co_leads = room.get("co_leads")
    if isinstance(co_leads, list) and member in co_leads:
        return "co_lead"
    return "owner"


def _is_any_lead(room: dict[str, Any] | None, member: str) -> bool:
    return _member_role(room, member) in {"lead", "co_lead"}


def _merge_harness_prefs(existing: Any, incoming: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(existing, dict):
        for k, v in existing.items():
            ks = str(k).strip()
            vs = str(v).strip() if v is not None else ""
            if ks and vs:
                out[ks] = vs
    if isinstance(incoming, dict):
        for k, v in incoming.items():
            ks = str(k).strip()
            if not ks:
                continue
            if v is None or not str(v).strip():
                out.pop(ks, None)
            else:
                out[ks] = str(v).strip()
    return out


def _clean_runtime_pref(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("运行配置必须包含 harness 和 model。")
    harness = str(value.get("harness") or "").strip().lower()
    model = value.get("model")
    if not harness or not isinstance(model, str):
        raise ValueError("运行配置必须包含 harness 和模型 ID（默认模型传空字符串）。")
    pref = {"harness": harness, "model": model.strip()}
    if "effort" in value:
        effort = value["effort"]
        if not isinstance(effort, str):
            raise ValueError("推理强度必须是字符串。")
        pref["effort"] = effort.strip().lower()
    return pref


class TeamworkError(RuntimeError):
    """Domain error for War Room operations."""


class TeamworkConflictError(TeamworkError):
    """Raised when a War Room action conflicts with active state or archive lock."""


class TeamworkCoordinator:
    """Coordinate Star + DAG + Clarify War Room execution on isolated branch sessions."""

    def __init__(self, config: FlowForgeConfig, manager: Any) -> None:
        self.config = config
        self.manager = manager
        self.store = TeamworkStore(config)
        self._lock = threading.RLock()
        self._subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]]] = {}
        self._active_members: dict[str, set[str]] = {}
        self._active_member_meta: dict[tuple[str, str], dict[str, Any]] = {}
        self._active_procs: dict[tuple[str, str], Any] = {}
        self._stopped_members: set[tuple[str, str]] = set()
        self._pending_fanin_reports: dict[str, list[str]] = {}
        self._paused_rooms: set[str] = set()
        self._monitor_engine: Any = None
        self._shutdown = False

    def set_monitor_engine(self, engine: Any) -> None:
        self._monitor_engine = engine

    def is_room_paused(self, room_id: str) -> bool:
        with self._lock:
            if room_id in self._paused_rooms:
                return True
        try:
            room = self.store.load_room(room_id)
            return room.get("status") in {"paused", "archived"}
        except Exception:
            return False

    def is_member_busy(self, room_id: str, member: str | None) -> bool:
        with self._lock:
            active = self._active_members.get(room_id, set())
            if not member:
                return bool(active)
            return member in active

    def get_room_info(self, room_id: str) -> dict[str, Any] | None:
        try:
            return self.store.load_room(room_id)
        except Exception:
            return None

    def wake_member_from_monitor(
        self,
        room_id: str,
        member: str | None,
        message: str,
        meta: dict[str, Any] | None = None,
    ) -> bool:
        try:
            room = self.store.load_room(room_id)
        except Exception:
            return False
        if room.get("status") in {"paused", "archived"}:
            return False
        with self._lock:
            if room_id in self._paused_rooms or self._shutdown:
                return False
        target_member = str(member or room.get("lead") or "").strip()
        if not target_member:
            return False
        items = (meta or {}).get("items") if isinstance(meta, dict) else None
        task_id: str | None = None
        if isinstance(items, list) and items:
            for it in items:
                if isinstance(it, dict) and it.get("task_id"):
                    task_id = str(it["task_id"])
                    break
        ev = self.store.append_timeline_event(
            room_id,
            {
                "type": "system",
                "kind": "watchdog_done",
                "sender": "monitor",
                "content": f"[自动唤醒 -> {target_member}]\n{message}",
            },
        )
        self._publish(room_id, {"type": "timeline_event", "event": ev})
        self.store.save_room({**room, "status": "running"})
        self._schedule_member_turn(
            room_id,
            member=target_member,
            sender="monitor",
            intent="report",
            message=message,
            task_id=task_id,
            auto_hop=True,
            clarify_depth=0,
            verify_depth=0,
        )
        self._publish_state(room_id)
        return True

    def inspect_room_health(
        self,
        room_id: str,
        member_stall_sec: int = 600,
        waiting_user_sec: int = 1800,
    ) -> dict[str, Any]:
        try:
            room = self.store.load_room(room_id)
            spec = self.store.load_spec(room_id)
        except Exception as exc:
            return {"state": "probe_error", "reason": f"无法读取作战群 {room_id}：{exc}"}

        status = str(room.get("status") or "idle")
        now_dt_val = datetime.now(self.config.timezone)
        with self._lock:
            active_set = set(self._active_members.get(room_id, set()))
            meta_snap = {
                m: dict(self._active_member_meta.get((room_id, m), {}))
                for m in active_set
            }

        if status in {"completed", "archived"}:
            return {
                "state": "done",
                "reason": f"作战群已收敛（status={status}）",
                "digest": f"room={room_id} | status={status} | hops={room.get('auto_hops_used', 0)}/{room.get('max_auto_hops', 16)}",
                "metrics": {"status": status},
                "alert_key": f"room_{status}",
            }

        if status == "paused":
            return {
                "state": "running",
                "reason": "作战群处于手动暂停状态",
                "digest": f"room={room_id} | status=paused",
                "metrics": {"status": "paused"},
            }

        # Check active member stall
        for mem, mmeta in meta_snap.items():
            started_raw = mmeta.get("last_activity_at") or mmeta.get("started_at")
            if isinstance(started_raw, str) and started_raw:
                try:
                    dt_s = datetime.fromisoformat(started_raw)
                    if dt_s.tzinfo is None:
                        dt_s = dt_s.replace(tzinfo=self.config.timezone)
                    elapsed = (now_dt_val - dt_s).total_seconds()
                    if elapsed >= member_stall_sec:
                        return {
                            "state": "stalled",
                            "reason": f"成员 `{mem}` 已持续 {int(elapsed)}s 无进展（阈值 {member_stall_sec}s）",
                            "digest": f"room={room_id} | member={mem} | elapsed={int(elapsed)}s | status={str(mmeta.get('status_text') or '')[:120]}",
                            "metrics": {"member": mem, "elapsed_sec": int(elapsed)},
                            "alert_key": f"member_stall:{mem}",
                        }
                except ValueError:
                    pass

        if status == "waiting_user":
            pq = room.get("pending_question") if isinstance(room.get("pending_question"), dict) else {}
            asked_raw = pq.get("created_at") or room.get("updated_at")
            if isinstance(asked_raw, str) and asked_raw:
                try:
                    dt_q = datetime.fromisoformat(asked_raw)
                    if dt_q.tzinfo is None:
                        dt_q = dt_q.replace(tzinfo=self.config.timezone)
                    wait_s = (now_dt_val - dt_q).total_seconds()
                    if wait_s >= waiting_user_sec:
                        return {
                            "state": "stalled",
                            "reason": f"作战群等待人类决策已超过 {int(wait_s)}s",
                            "digest": f"room={room_id} | status=waiting_user | waited={int(wait_s)}s",
                            "metrics": {"status": "waiting_user", "waited_sec": int(wait_s)},
                            "alert_key": "waiting_user_timeout",
                        }
                except ValueError:
                    pass

        # Check unexpected idle with active in_progress spec tasks and no background monitors
        tasks = spec.get("tasks") if isinstance(spec.get("tasks"), list) else []
        in_prog = [t for t in tasks if isinstance(t, dict) and t.get("status") == "in_progress"]
        if status == "idle" and not active_set and in_prog:
            has_mon = bool(
                self._monitor_engine is not None
                and self._monitor_engine.has_active_owner_monitor(room_id)
            )
            if not has_mon:
                tids = ", ".join(str(t.get("id") or "?") for t in in_prog[:5])
                return {
                    "state": "error",
                    "reason": f"作战群意外进入 idle，但 Spec 仍有进行中任务（{tids}）且无活跃成员或后台监控",
                    "digest": f"room={room_id} | status=idle | in_progress_tasks={tids}",
                    "metrics": {"status": "idle", "in_progress": [t.get("id") for t in in_prog[:5]]},
                    "alert_key": f"unexpected_idle:{tids}",
                }

        return {
            "state": "running",
            "reason": f"作战群健康（status={status}，活跃成员 {len(active_set)} 个）",
            "digest": f"room={room_id} | status={status} | active={sorted(active_set)} | hops={room.get('auto_hops_used', 0)}/{room.get('max_auto_hops', 16)}",
            "metrics": {"status": status, "active_count": len(active_set)},
        }

    def _dispatch_subscribers(
        self,
        subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]],
        event: dict[str, Any] | None,
    ) -> None:
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, event)
            except Exception:
                pass

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            procs = list(self._active_procs.values())
            for room_id in list(self._active_members.keys()):
                self._paused_rooms.add(room_id)
            subs = [pair for pairs in self._subscribers.values() for pair in pairs]
            self._subscribers.clear()
        self._dispatch_subscribers(subs, None)
        for proc in procs:
            try:
                proc.terminate()
            except Exception:
                pass

    def subscribe_room(
        self,
        room_id: str,
        loop: asyncio.AbstractEventLoop,
    ) -> asyncio.Queue[dict[str, Any] | None]:
        self.store.load_room(room_id)
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        with self._lock:
            self._subscribers.setdefault(room_id, set()).add((loop, q))
        return q

    def unsubscribe_room(
        self,
        room_id: str,
        loop: asyncio.AbstractEventLoop,
        q: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        with self._lock:
            subs = self._subscribers.get(room_id)
            if subs:
                subs.discard((loop, q))
                if not subs:
                    self._subscribers.pop(room_id, None)

    def _publish(self, room_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers.get(room_id, set()))
        self._dispatch_subscribers(subs, event)

    def _active_member_meta_for_room(self, room_id: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for m in sorted(self._active_members.get(room_id, set())):
            meta = self._active_member_meta.get((room_id, m))
            if isinstance(meta, dict):
                copied = dict(meta)
                if isinstance(meta.get("steps"), list):
                    copied["steps"] = [dict(s) for s in meta["steps"] if isinstance(s, dict)]
                out[m] = copied
        return out

    def list_active_member_summaries(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        with self._lock:
            items = list(self._active_member_meta.items())
        for (room_id, member), meta in items:
            if not isinstance(meta, dict):
                continue
            out.append(
                {
                    "scope": "room",
                    "harness": str(meta.get("harness") or "agy"),
                    "room_id": room_id,
                    "member": member,
                    "label": f"{room_id}/{member}",
                    "pid": meta.get("pid"),
                }
            )
        return out

    def resume_suspended_member_turn(self, payload: dict[str, Any]) -> dict[str, Any]:
        room_id = str(payload.get("room_id") or "").strip()
        member = str(payload.get("member") or "").strip()
        message = str(payload.get("message") or payload.get("prompt") or "").strip()
        if not room_id or not member or not message:
            raise ValueError("恢复作战群回合缺少 room_id / member / message")
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群无法恢复回合")
        with self._lock:
            self._paused_rooms.discard(room_id)
        updated_room = self.store.save_room({**room, "status": "running"})
        self._publish_state(room_id)
        self._schedule_member_turn(
            room_id,
            member=member,
            sender=str(payload.get("sender") or "user"),
            intent=str(payload.get("intent") or "user_request"),
            message=message,
            task_id=payload.get("task_id"),
            harness_override=payload.get("harness"),
            mode_override=payload.get("mode"),
            read_only_task=bool(payload.get("read_only_task", False)),
            read_only_clarify=bool(payload.get("read_only_clarify", False)),
            auto_hop=bool(payload.get("auto_hop", False)),
            clarify_depth=int(payload.get("clarify_depth") or 0),
            verify_depth=int(payload.get("verify_depth") or 0),
            images=list(payload.get("images") or []) or None,
        )
        return {"ok": True, "room_id": room_id, "member": member, "room": updated_room}

    def _update_live_member_meta(self, room_id: str, member: str, ev: dict[str, Any]) -> None:
        if not isinstance(ev, dict):
            return
        with self._lock:
            meta = self._active_member_meta.get((room_id, member))
            if not isinstance(meta, dict):
                return
            ev_name = ev.get("event")
            if ev_name == "step_update" and isinstance(ev.get("step_update"), dict):
                if meta.get("phase") in (None, "", "waking", "starting"):
                    meta["phase"] = "running"
                su = ev["step_update"]
                st_type = su.get("step_type")
                if st_type == "focus" and su.get("focus"):
                    meta["focus"] = str(su["focus"]).strip()
                elif st_type == "thought":
                    sn = str(su.get("text") or "").strip()
                    dur = su.get("duration_seconds")
                    if sn:
                        meta["status_text"] = sn[-140:]
                    elif dur is not None:
                        meta["status_text"] = f"正在深度思考 ({float(dur):.1f}s)..."
                    else:
                        meta["status_text"] = "正在深度思考..."
                elif st_type == "commentary" and su.get("text"):
                    meta["status_text"] = str(su["text"]).strip()[-180:]
                elif st_type == "agent_response":
                    delta = su.get("text_delta")
                    if isinstance(delta, str) and delta:
                        meta["text"] = f"{meta.get('text') or ''}{delta}"[-4000:]
                    if su.get("duration_seconds") is not None:
                        meta["status_text"] = f"响应生成中 ({float(su['duration_seconds']):.1f}s)"
                elif st_type == "tool":
                    tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                    tname = str(su.get("tool_name") or tinfo.get("name") or "tool")
                    norm = tname.lower()
                    params = tinfo.get("parameters") if isinstance(tinfo.get("parameters"), dict) else {}
                    if norm == "update_focus":
                        foc = str(params.get("focus") or "").strip()
                        if foc:
                            meta["focus"] = foc
                    elif norm != "update_steps":
                        preview_raw = (
                            params.get("CommandLine")
                            or params.get("cmd")
                            or params.get("Query")
                            or params.get("Path")
                            or ""
                        )
                        preview = " ".join(str(preview_raw).split())[:90]
                        steps = meta.setdefault("steps", [])
                        key = f"tool:{su.get('step_index') if su.get('step_index') is not None else len(steps)}"
                        rec = {
                            "key": key,
                            "label": tname,
                            "preview": preview,
                            "state": str(su.get("state") or "ACTIVE"),
                        }
                        idx = next((i for i, x in enumerate(steps) if isinstance(x, dict) and x.get("key") == key), -1)
                        if idx >= 0:
                            steps[idx] = rec
                        else:
                            steps.append(rec)
                            if len(steps) > 12:
                                del steps[:-12]
                        meta["status_text"] = f"正在调用工具：{tname}" + (f" · {preview}" if preview else "")
            elif ev_name in ("timeout_warning", "idle_timeout"):
                meta["status_text"] = str(ev.get("message") or "本轮耗时较长，进程仍在运行...")
            elif ev.get("type") == "text_delta" and isinstance(ev.get("delta"), str):
                if meta.get("phase") in (None, "", "waking", "starting"):
                    meta["phase"] = "running"
                meta["text"] = f"{meta.get('text') or ''}{ev['delta']}"[-4000:]

    def _publish_state(self, room_id: str) -> None:
        try:
            room = self.store.load_room(room_id)
            spec = self.store.load_spec(room_id)
            with self._lock:
                active = sorted(self._active_members.get(room_id, set()))
                active_meta = self._active_member_meta_for_room(room_id)
            self._publish(
                room_id,
                {
                    "type": "room_state",
                    "room": {**room, "active_members": active, "active_member_meta": active_meta},
                    "spec": spec,
                },
            )
        except Exception:
            pass

    def get_room_bundle(self, room_id: str, *, timeline_limit: int = 200) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        spec = self.store.load_spec(room_id)
        timeline = self.store.load_timeline(room_id, limit=timeline_limit)
        with self._lock:
            active = sorted(self._active_members.get(room_id, set()))
            active_meta = self._active_member_meta_for_room(room_id)
        return {
            "room": {**room, "active_members": active, "active_member_meta": active_meta},
            "spec": spec,
            "timeline": timeline,
        }

    def list_rooms(self, *, group: str | None = None, include_archived: bool = True) -> list[dict[str, Any]]:
        rooms = self.store.list_rooms(group=group, include_archived=include_archived)
        with self._lock:
            out: list[dict[str, Any]] = []
            for r in rooms:
                rid = str(r.get("room_id") or "")
                out.append(
                    {
                        **r,
                        "active_members": sorted(self._active_members.get(rid, set())),
                        "active_member_meta": self._active_member_meta_for_room(rid),
                    }
                )
            return out

    def create_room(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.store.create_room(
            title=str(payload.get("title") or ""),
            group=payload.get("group"),
            lead=payload.get("lead"),
            co_leads=payload.get("co_leads") if isinstance(payload.get("co_leads"), list) else None,
            members=payload.get("members") if isinstance(payload.get("members"), list) else None,
            goal=str(payload.get("goal") or ""),
            constraints=payload.get("constraints") if isinstance(payload.get("constraints"), list) else None,
            interfaces=payload.get("interfaces") if isinstance(payload.get("interfaces"), list) else None,
            tasks=payload.get("tasks") if isinstance(payload.get("tasks"), list) else None,
            allow_peer_clarify=bool(payload.get("allow_peer_clarify", False)),
            max_auto_hops=int(payload.get("max_auto_hops", 16)),
            model_by_harness=payload.get("model_by_harness") if isinstance(payload.get("model_by_harness"), dict) else None,
            effort_by_harness=payload.get("effort_by_harness") if isinstance(payload.get("effort_by_harness"), dict) else None,
        )

    def update_room_settings(self, room_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可修改配置")
        updated = dict(room)
        changes: list[str] = []

        if "title" in patch:
            new_title = str(patch["title"] or "").strip()
            if not new_title:
                raise ValueError("作战群名称不能为空")
            if new_title != room.get("title"):
                updated["title"] = new_title
                changes.append(f"名称 → {new_title}")

        if "group" in patch:
            new_group = str(patch["group"] or "").strip()
            if new_group != str(room.get("group") or ""):
                updated["group"] = new_group
                changes.append(f"所属项目群 → {new_group or '不限'}")

        if "allow_peer_clarify" in patch:
            new_clarify = bool(patch["allow_peer_clarify"])
            if new_clarify != bool(room.get("allow_peer_clarify", False)):
                updated["allow_peer_clarify"] = new_clarify
                changes.append(f"点对点澄清 → {'开启' if new_clarify else '关闭'}")

        if "max_auto_hops" in patch:
            hops = int(patch["max_auto_hops"])
            if hops < 1 or hops > 50:
                raise ValueError("max_auto_hops 必须为 1–50")
            if hops != int(room.get("max_auto_hops") or 8):
                updated["max_auto_hops"] = hops
                changes.append(f"最大自动跳数 → {hops}")

        if "model_by_harness" in patch and isinstance(patch["model_by_harness"], dict):
            updated["model_by_harness"] = _merge_harness_prefs(
                updated.get("model_by_harness"), patch["model_by_harness"]
            )
        if "effort_by_harness" in patch and isinstance(patch["effort_by_harness"], dict):
            updated["effort_by_harness"] = _merge_harness_prefs(
                updated.get("effort_by_harness"), patch["effort_by_harness"]
            )

        newly_forked: list[str] = []
        if "lead" in patch or "co_leads" in patch or "members" in patch:
            by_name = self.store.resolve_registered_threads_map()
            old_lead = str(room.get("lead") or "")
            old_co_leads = list(room.get("co_leads") or [])
            old_members = list(room.get("members") or [])
            eff_lead = str(patch.get("lead") if "lead" in patch else old_lead).strip()
            if not eff_lead:
                raise ValueError("Lead 调度者不能为空")
            if eff_lead not in by_name:
                raise ValueError(f"Lead 线程未在 threads.json 中注册：{eff_lead}")

            raw_co_leads = (
                patch["co_leads"]
                if ("co_leads" in patch and isinstance(patch["co_leads"], list))
                else old_co_leads
            )
            eff_co_leads: list[str] = []
            for cl in raw_co_leads:
                name = str(cl or "").strip()
                if name and name != eff_lead and name not in eff_co_leads:
                    eff_co_leads.append(name)

            raw_members = (
                patch["members"]
                if ("members" in patch and isinstance(patch["members"], list))
                else old_members
            )
            eff_members: list[str] = [eff_lead]
            for cl in eff_co_leads:
                if cl not in eff_members:
                    eff_members.append(cl)
            for m in raw_members:
                name = str(m or "").strip()
                if name and name not in eff_members:
                    eff_members.append(name)

            missing = [m for m in eff_members if m not in by_name]
            if missing:
                raise ValueError(f"成员线程未注册：{', '.join(missing)}")

            removed = [m for m in old_members if m not in eff_members]
            if removed:
                with self._lock:
                    active_set = set(self._active_members.get(room_id, set()))
                busy_removed = [m for m in removed if m in active_set]
                if busy_removed:
                    raise TeamworkConflictError(
                        f"成员 {', '.join(busy_removed)} 正在执行中，无法移出作战群，请先等待完成或暂停"
                    )

            newly_forked = self.store.sync_room_branches_for_members(
                room_id,
                [by_name[m] for m in eff_members if m in by_name],
            )
            if eff_lead != old_lead:
                updated["lead"] = eff_lead
                changes.append(f"主责 Lead → {eff_lead}")
            if eff_co_leads != old_co_leads:
                updated["co_leads"] = eff_co_leads
                updated["topology"] = "multi_lead_star" if eff_co_leads else "star"
                changes.append(f"协作 Lead → {', '.join(eff_co_leads) if eff_co_leads else '无'}")
            if eff_members != old_members:
                updated["members"] = eff_members
                added_str = f"（新 Fork 分支：{', '.join(newly_forked)}）" if newly_forked else ""
                changes.append(f"成员 → {', '.join(eff_members)}{added_str}")

        saved = self.store.save_room(updated)
        if changes:
            ev = self.store.append_timeline_event(
                room_id,
                {
                    "type": "system",
                    "kind": "room_settings_updated",
                    "sender": "user",
                    "content": "已更新作战群设置：" + "；".join(changes),
                    "newly_forked": newly_forked,
                },
            )
            self._publish(room_id, {"type": "timeline_event", "event": ev})
        self._publish_state(room_id)
        if self._monitor_engine is not None:
            self._monitor_engine.on_room_paused(room_id)
        return saved

    def stop_member(self, room_id: str, member: str) -> dict[str, Any]:
        """Terminate a single active War Room member process without pausing the room."""
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可停止成员")
        members = list(room.get("members") or [])
        if member not in members:
            raise ValueError(f"成员 {member!r} 不在作战群 {room_id} 中")
        with self._lock:
            active_set = self._active_members.get(room_id, set())
            if member not in active_set:
                raise TeamworkConflictError(f"成员 {member} 当前未在执行中")
            self._stopped_members.add((room_id, member))
            proc = self._active_procs.get((room_id, member))
            meta = self._active_member_meta.get((room_id, member))
            if isinstance(meta, dict):
                meta["status_text"] = f"正在停止 {member} 当前进程..."
        if proc is not None:
            _terminate_proc_group(proc)
        ev = self.store.append_timeline_event(
            room_id,
            {
                "type": "system",
                "kind": "member_stopped",
                "sender": "user",
                "target": member,
                "content": f"用户已手动停止 `{member}` 当前进程（作战群保持开启，可直接重试或继续派单）。",
            },
        )
        self._publish(room_id, {"type": "timeline_event", "event": ev})
        self._publish_state(room_id)
        return {"ok": True, "room_id": room_id, "member": member, "stopped": True}

    def post_system_event(
        self,
        room_id: str,
        *,
        content: str,
        kind: str = "watchdog_alert",
        sender: str = "watchdog",
        dedupe_key: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append and publish a zero-token static system banner without waking any agent."""
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群只读，无法推送系统通知")
        text = str(content or "").strip()
        if not text:
            raise ValueError("系统通知内容不能为空")
        clean_dedupe = str(dedupe_key).strip() if isinstance(dedupe_key, str) and dedupe_key.strip() else None
        if clean_dedupe:
            recent = self.store.load_timeline(room_id, limit=50)
            for item in reversed(recent):
                if isinstance(item, dict) and item.get("dedupe_key") == clean_dedupe:
                    return {"ok": True, "deduped": True, "event": item}
        payload: dict[str, Any] = {
            "type": "system",
            "kind": str(kind or "watchdog_alert").strip() or "watchdog_alert",
            "sender": str(sender or "watchdog").strip() or "watchdog",
            "content": text,
        }
        if clean_dedupe:
            payload["dedupe_key"] = clean_dedupe
        if isinstance(meta, dict) and meta:
            payload["meta"] = meta
        ev = self.store.append_timeline_event(room_id, payload)
        self._publish(room_id, {"type": "timeline_event", "event": ev})
        return {"ok": True, "deduped": False, "event": ev}

    def delete_room(self, room_id: str) -> dict[str, Any]:
        self.store.load_room(room_id)
        with self._lock:
            active = set(self._active_members.get(room_id, set()))
            if active:
                raise TeamworkConflictError(
                    f"作战群仍有成员执行中（{', '.join(sorted(active))}），请先暂停或等待完成后再删除"
                )
            subs = list(self._subscribers.pop(room_id, set()))
            self._paused_rooms.discard(room_id)
            self._active_members.pop(room_id, None)
            for k in [key for key in self._active_member_meta if key[0] == room_id]:
                self._active_member_meta.pop(k, None)
        self._dispatch_subscribers(subs, None)
        return self.store.delete_room(room_id)

    def update_room_spec(
        self,
        room_id: str,
        patch: dict[str, Any],
        *,
        auto_trigger: bool = False,
        model_by_harness: dict[str, Any] | None = None,
        effort_by_harness: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可修改 Spec")
        if isinstance(model_by_harness, dict) or isinstance(effort_by_harness, dict):
            room = self.store.save_room(
                {
                    **room,
                    "model_by_harness": _merge_harness_prefs(room.get("model_by_harness"), model_by_harness),
                    "effort_by_harness": _merge_harness_prefs(room.get("effort_by_harness"), effort_by_harness),
                }
            )
        cur = self.store.load_spec(room_id)
        merged = {
            "goal": patch["goal"] if "goal" in patch else cur.get("goal", ""),
            "constraints": patch["constraints"] if "constraints" in patch else cur.get("constraints", []),
            "interfaces": patch["interfaces"] if "interfaces" in patch else cur.get("interfaces", []),
            "tasks": patch["tasks"] if "tasks" in patch else cur.get("tasks", []),
        }
        saved = self.store.save_spec(room_id, merged)
        ev = self.store.append_timeline_event(
            room_id,
            {
                "type": "system",
                "kind": "spec_updated",
                "sender": "user",
                "content": "已更新作战群 Spec 与任务单。",
            },
        )
        self._publish(room_id, {"type": "timeline_event", "event": ev})
        self._publish_state(room_id)
        if auto_trigger:
            if room.get("status") == "completed":
                self.store.save_room({**room, "status": "idle", "auto_hops_used": 0})
                self._publish_state(room_id)
            self._trigger_ready_dag_tasks(room_id, trigger_sender="user")
        return saved

    def update_room_agent_config(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可修改 Agent 配置")

        role_defaults = dict(room.get("role_runtime") or {})
        overrides = dict(room.get("member_runtime_overrides") or {})
        role = str(payload.get("role") or "").strip().lower()
        if role in {"lead", "owner"}:
            pref = _clean_runtime_pref(payload.get("runtime"))
            role_defaults[role] = pref
            if role == "lead":
                members = [room.get("lead"), *(room.get("co_leads") or [])]
            else:
                members = [name for name in (room.get("members") or []) if _member_role(room, str(name)) == "owner"]
            for name in members:
                overrides.pop(str(name), None)
        elif payload.get("member"):
            member = str(payload.get("member") or "").strip()
            if member not in (room.get("members") or []):
                raise ValueError(f"成员不属于该群：{member}")
            overrides[member] = _clean_runtime_pref(payload.get("runtime"))
        else:
            raise ValueError("请指定 lead/owner 角色或群内成员。")

        updated = self.store.save_room({
            **room,
            "role_runtime": role_defaults,
            "member_runtime_overrides": overrides,
        })
        self._publish_state(room_id)
        return updated

    def pause_room(self, room_id: str) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可暂停")
        with self._lock:
            self._paused_rooms.add(room_id)
            procs = [
                proc for (rid, _), proc in self._active_procs.items() if rid == room_id and proc is not None
            ]
        for proc in procs:
            _terminate_proc_group(proc)
        saved = self.store.save_room({**room, "status": "paused"})
        ev = self.store.append_timeline_event(
            room_id,
            {
                "type": "system",
                "kind": "paused",
                "sender": "user",
                "content": "用户已暂停作战群自动编排。",
            },
        )
        self._publish(room_id, {"type": "timeline_event", "event": ev})
        self._publish_state(room_id)
        if self._monitor_engine is not None:
            self._monitor_engine.on_room_paused(room_id)
        return saved

    def stop_member(self, room_id: str, member: str) -> dict[str, Any]:
        """Terminate a single active War Room member process without pausing the room."""
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可停止成员")
        members = list(room.get("members") or [])
        if member not in members:
            raise ValueError(f"成员 {member!r} 不在作战群 {room_id} 中")
        with self._lock:
            active_set = self._active_members.get(room_id, set())
            if member not in active_set:
                raise TeamworkConflictError(f"成员 {member} 当前未在执行中")
            self._stopped_members.add((room_id, member))
            proc = self._active_procs.get((room_id, member))
            meta = self._active_member_meta.get((room_id, member))
            if isinstance(meta, dict):
                meta["status_text"] = f"正在停止 {member} 当前进程..."
        if proc is not None:
            _terminate_proc_group(proc)
        ev = self.store.append_timeline_event(
            room_id,
            {
                "type": "system",
                "kind": "member_stopped",
                "sender": "user",
                "target": member,
                "content": f"用户已手动停止 `{member}` 当前进程（作战群保持开启，可直接重试或继续派单）。",
            },
        )
        self._publish(room_id, {"type": "timeline_event", "event": ev})
        self._publish_state(room_id)
        return {"ok": True, "room_id": room_id, "member": member, "stopped": True}

    def post_system_event(
        self,
        room_id: str,
        *,
        content: str,
        kind: str = "watchdog_alert",
        sender: str = "watchdog",
        dedupe_key: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append and publish a zero-token static system banner without waking any agent."""
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群只读，无法推送系统通知")
        text = str(content or "").strip()
        if not text:
            raise ValueError("系统通知内容不能为空")
        clean_dedupe = str(dedupe_key).strip() if isinstance(dedupe_key, str) and dedupe_key.strip() else None
        if clean_dedupe:
            recent = self.store.load_timeline(room_id, limit=50)
            for item in reversed(recent):
                if isinstance(item, dict) and item.get("dedupe_key") == clean_dedupe:
                    return {"ok": True, "deduped": True, "event": item}
        payload: dict[str, Any] = {
            "type": "system",
            "kind": str(kind or "watchdog_alert").strip() or "watchdog_alert",
            "sender": str(sender or "watchdog").strip() or "watchdog",
            "content": text,
        }
        if clean_dedupe:
            payload["dedupe_key"] = clean_dedupe
        if isinstance(meta, dict) and meta:
            payload["meta"] = meta
        ev = self.store.append_timeline_event(room_id, payload)
        self._publish(room_id, {"type": "timeline_event", "event": ev})
        return {"ok": True, "deduped": False, "event": ev}

    def delete_room(self, room_id: str) -> dict[str, Any]:
        self.store.load_room(room_id)
        with self._lock:
            active = set(self._active_members.get(room_id, set()))
            if active:
                raise TeamworkConflictError(
                    f"作战群仍有成员执行中（{', '.join(sorted(active))}），请先暂停或等待完成后再删除"
                )
            subs = list(self._subscribers.pop(room_id, set()))
            self._paused_rooms.discard(room_id)
            self._active_members.pop(room_id, None)
            for k in [key for key in self._active_member_meta if key[0] == room_id]:
                self._active_member_meta.pop(k, None)
        self._dispatch_subscribers(subs, None)
        if self._monitor_engine is not None:
            self._monitor_engine.on_room_closed(room_id, reason="作战群已删除，自动撤防")
        return self.store.delete_room(room_id)

    def resume_room(
        self,
        room_id: str,
        *,
        message: str | None = None,
        model_by_harness: dict[str, Any] | None = None,
        effort_by_harness: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可恢复")
        with self._lock:
            self._paused_rooms.discard(room_id)
        if self._monitor_engine is not None:
            self._monitor_engine.on_room_resumed(room_id)
        prompt = str(message or "").strip() or "继续推进当前作战群的未完成任务。"
        return self.send_room_message(
            room_id,
            prompt,
            model_by_harness=model_by_harness,
            effort_by_harness=effort_by_harness,
        )

    def send_room_message(
        self,
        room_id: str,
        content: str,
        *,
        targets: list[str] | None = None,
        harness_override: str | None = None,
        mode: str | None = None,
        model_by_harness: dict[str, Any] | None = None,
        effort_by_harness: dict[str, Any] | None = None,
        images: list[str] | None = None,
    ) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群只读，无法继续发送消息")
        text = str(content or "").strip()
        clean_images = [str(p).strip() for p in (images or []) if isinstance(p, str) and str(p).strip()]
        if not text and not clean_images:
            raise ValueError("消息内容不能为空")

        members = list(room.get("members") or [])
        lead = str(room.get("lead") or "")

        mentioned = [m for m in _MENTION_RE.findall(text) if m in members]
        if targets:
            eff_targets = [t for t in targets if t in members]
        elif mentioned:
            eff_targets = list(dict.fromkeys(mentioned))
        else:
            eff_targets = [lead] if lead in members else (members[:1] if members else [])

        if not eff_targets:
            raise TeamworkError("未找到可路由的目标成员")

        with self._lock:
            self._paused_rooms.discard(room_id)

        updated_room = self.store.save_room(
            {
                **room,
                "status": "running",
                "auto_hops_used": 0,
                "pending_question": None,
                "model_by_harness": _merge_harness_prefs(room.get("model_by_harness"), model_by_harness),
                "effort_by_harness": _merge_harness_prefs(room.get("effort_by_harness"), effort_by_harness),
            }
        )
        user_ev_payload: dict[str, Any] = {
            "type": "user",
            "sender": "user",
            "content": text,
            "targets": eff_targets,
            "mentions": mentioned,
        }
        if clean_images:
            user_ev_payload["images"] = clean_images
        user_ev = self.store.append_timeline_event(room_id, user_ev_payload)
        self._publish(room_id, {"type": "timeline_event", "event": user_ev})
        self._publish_state(room_id)

        member_msg = text or "请查看以下用户附图并结合当前上下文回复。"
        if clean_images:
            member_msg += "\n\n[用户附图，请使用 read_file 查看]\n" + "\n".join(f"- {p}" for p in clean_images)

        for target in eff_targets:
            self._schedule_member_turn(
                room_id,
                member=target,
                sender="user",
                intent="user_request" if _is_any_lead(room, target) else "task",
                message=member_msg,
                harness_override=harness_override,
                mode_override=mode,
                auto_hop=False,
                clarify_depth=0,
                images=clean_images,
            )

        return {"ok": True, "room": updated_room, "event": user_ev, "targets": eff_targets}

    def answer_room_question(
        self,
        room_id: str,
        answer_text: str,
        *,
        question_id: str | None = None,
        model_by_harness: dict[str, Any] | None = None,
        effort_by_harness: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可提交选项回复")
        answer = str(answer_text or "").strip()
        if not answer:
            raise ValueError("回答内容不能为空")

        pq = room.get("pending_question") if isinstance(room.get("pending_question"), dict) else None
        asked_by = str(pq.get("asked_by") or "") if pq else ""
        target = asked_by if asked_by in (room.get("members") or []) else str(room.get("lead") or "")

        spec = self.store.load_spec(room_id)
        tasks = list(spec.get("tasks") or [])
        changed_tasks = False
        for t in tasks:
            if isinstance(t, dict) and t.get("status") == "waiting_user" and (not asked_by or t.get("owner") == asked_by):
                t["status"] = "in_progress"
                t["updated_at"] = self.store.now_iso()
                changed_tasks = True
        if changed_tasks:
            self.store.save_spec(room_id, {**spec, "tasks": tasks})

        with self._lock:
            self._paused_rooms.discard(room_id)

        updated_room = self.store.save_room(
            {
                **room,
                "status": "running",
                "pending_question": None,
                "auto_hops_used": 0,
                "model_by_harness": _merge_harness_prefs(room.get("model_by_harness"), model_by_harness),
                "effort_by_harness": _merge_harness_prefs(room.get("effort_by_harness"), effort_by_harness),
            }
        )
        ev = self.store.append_timeline_event(
            room_id,
            {
                "type": "system",
                "kind": "question_answered",
                "sender": "user",
                "question_id": question_id or (pq.get("id") if pq else None),
                "target": target,
                "answer": answer,
                "content": f"人类已确认决策，回传给 `{target}`：\n{answer}",
            },
        )
        self._publish(room_id, {"type": "timeline_event", "event": ev})
        self._publish_state(room_id)

        if target:
            self._schedule_member_turn(
                room_id,
                member=target,
                sender="user",
                intent="user_answer",
                message=f"针对你刚才提出的确认问题，人类决策结果如下：\n{answer}",
                auto_hop=False,
                clarify_depth=0,
            )
        return {"ok": True, "room": updated_room, "event": ev, "target": target}

    def dismiss_room_question(
        self,
        room_id: str,
        *,
        question_id: str | None = None,
    ) -> dict[str, Any]:
        """Dismiss the pending question banner and restore waiting_user -> idle without waking agents."""
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群不可取消待决策问题")

        pq = room.get("pending_question") if isinstance(room.get("pending_question"), dict) else None
        asked_by = str(pq.get("asked_by") or "") if pq else ""
        spec = self.store.load_spec(room_id)
        tasks = list(spec.get("tasks") or [])
        changed_tasks = False
        for t in tasks:
            if isinstance(t, dict) and t.get("status") == "waiting_user" and (not asked_by or t.get("owner") == asked_by):
                t["status"] = "pending"
                t["updated_at"] = self.store.now_iso()
                changed_tasks = True
        if changed_tasks:
            self.store.save_spec(room_id, {**spec, "tasks": tasks})

        was_waiting = bool(pq is not None or room.get("status") == "waiting_user")
        next_status = "idle" if room.get("status") == "waiting_user" else room.get("status")
        updated_room = self.store.save_room(
            {
                **room,
                "status": next_status,
                "pending_question": None,
            }
        )
        ev = None
        if was_waiting:
            ev = self.store.append_timeline_event(
                room_id,
                {
                    "type": "system",
                    "kind": "question_skipped",
                    "sender": "user",
                    "question_id": question_id or (pq.get("id") if pq else None),
                    "content": "已取消当前待确认提问，回到空闲状态，可在输入框直接发送新指令。",
                },
            )
            self._publish(room_id, {"type": "timeline_event", "event": ev})
        self._publish_state(room_id)
        return {"ok": True, "room": updated_room, "dismissed": was_waiting, "event": ev}

    def preview_archive(self, room_id: str, *, mode: str = "archive") -> dict[str, Any]:
        return self.store.build_archive_preview(room_id, mode=mode)

    def sync_room_to_mainline(
        self,
        room_id: str,
        *,
        targets: list[str] | None = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群只读，无法执行阶段同步")
        with self._lock:
            active = set(self._active_members.get(room_id, set()))
        if active:
            raise TeamworkConflictError(f"成员 {', '.join(sorted(active))} 仍在执行中，请先等待完成或暂停后再同步回主线")
        res = self.store.checkpoint_sync_to_mainline(room_id, targets=targets, title=title, summary=summary)
        if res.get("event"):
            self._publish(room_id, {"type": "timeline_event", "event": res["event"]})
        self._publish_state(room_id)
        return res

    def archive_room(
        self,
        room_id: str,
        *,
        targets: list[str] | None = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("作战群已归档")
        with self._lock:
            active = set(self._active_members.get(room_id, set()))
        if active:
            raise TeamworkConflictError(f"成员 {', '.join(sorted(active))} 仍在执行中，请先等待完成或暂停后再归档")
        res = self.store.archive_squash_merge(room_id, targets=targets, title=title, summary=summary)
        if self._monitor_engine is not None:
            self._monitor_engine.on_room_closed(room_id, reason="作战群已归档，自动撤防")
        if res.get("event"):
            self._publish(room_id, {"type": "timeline_event", "event": res["event"]})
        self._publish_state(room_id)
        return res

    def _acquire_thread_slot(self, room_id: str, member: str, *, harness: str, prompt: str, cwd: str) -> None:
        acq = getattr(self.manager, "try_acquire_external_thread_slot", None)
        if callable(acq):
            ok = acq(
                member,
                kind="room_turn",
                run_id=room_id,
                harness=harness,
                cwd=cwd,
                prompt=prompt,
            )
            if not ok:
                raise TeamworkConflictError(f"成员 {member} 正在主线或另一作战群执行中，共享线程互斥拒绝并发启动")

    def _release_thread_slot(self, room_id: str, member: str) -> None:
        rel = getattr(self.manager, "release_external_thread_slot", None)
        if callable(rel):
            rel(member, run_id=room_id)

    def _schedule_member_turn(
        self,
        room_id: str,
        *,
        member: str,
        sender: str,
        intent: str,
        message: str,
        task_id: str | None = None,
        harness_override: str | None = None,
        mode_override: str | None = None,
        read_only_clarify: bool = False,
        read_only_task: bool = False,
        upstream_artifacts: list[dict[str, Any]] | None = None,
        auto_hop: bool = False,
        clarify_depth: int = 0,
        verify_depth: int = 0,
        images: list[str] | None = None,
    ) -> None:
        if self._shutdown:
            return
        try:
            room_snap = self.store.load_room(room_id)
        except Exception:
            room_snap = {}
        role = _member_role(room_snap, member)
        started_at = self.store.now_iso()
        sender_label = "用户" if sender == "user" else (sender or "系统")
        is_ro = bool(read_only_task or read_only_clarify or intent in {"verify", "challenge"})
        waking_status = f"正在唤醒 {member} 独立分支（来自 {sender_label}" + (f" · {task_id}" if task_id else "") + "）..."
        waking_meta = {
            "role": role,
            "harness": str(harness_override or ""),
            "model": None,
            "effort": None,
            "sender": sender,
            "intent": intent,
            "task_id": task_id,
            "phase": "waking",
            "pid": None,
            "session_id": None,
            "read_only": is_ro,
            "read_only_clarify": read_only_clarify,
            "started_at": started_at,
            "focus": "",
            "status_text": waking_status,
            "steps": [],
            "text": "",
        }
        cross_room_write_warning: str | None = None
        conflict_other_rid: str | None = None
        with self._lock:
            if room_id in self._paused_rooms:
                return
            room_active = self._active_members.setdefault(room_id, set())
            if member in room_active:
                ev = self.store.append_timeline_event(
                    room_id,
                    {
                        "type": "system",
                        "kind": "member_busy_skipped",
                        "sender": "system",
                        "content": f"`{member}` 正在当前作战群执行另一轮对话，本次自动派发未并发重入（task={task_id or '-'}）。",
                    },
                )
                self._publish(room_id, {"type": "timeline_event", "event": ev})
                return
            for (other_rid, other_m), other_meta in self._active_member_meta.items():
                if other_m == member and other_rid != room_id and isinstance(other_meta, dict) and not other_meta.get("read_only"):
                    conflict_other_rid = other_rid
                    break
            if conflict_other_rid and role == "owner" and not is_ro:
                other_title = conflict_other_rid
                try:
                    other_room = self.store.load_room(conflict_other_rid)
                    other_title = str(other_room.get("title") or conflict_other_rid)
                except Exception:
                    pass
                conflict_msg = (
                    f"`{member}` 正在另一作战群「{other_title}」执行非只读任务，"
                    f"已拦截当前群写任务（task={task_id or '-'}）以防工作区并发写冲突；"
                    "请等待隔壁群完成，或改用 `read_only: true` 只读调研。"
                )
                ev = self.store.append_timeline_event(
                    room_id,
                    {
                        "type": "system",
                        "kind": "cross_room_conflict",
                        "sender": "system",
                        "target": member,
                        "task_id": task_id,
                        "content": conflict_msg,
                    },
                )
                self._publish(room_id, {"type": "timeline_event", "event": ev})
                self._publish_state(room_id)
                notify_lead = sender if _is_any_lead(room_snap, sender) else str(room_snap.get("lead") or "")
                if notify_lead and notify_lead != member:
                    threading.Thread(
                        target=self._enqueue_auto_hop,
                        kwargs={
                            "room_id": room_id,
                            "member": notify_lead,
                            "sender": member,
                            "intent": "report",
                            "task_id": task_id,
                            "message": conflict_msg,
                            "clarify_depth": 0,
                        },
                        daemon=True,
                    ).start()
                return
            if conflict_other_rid:
                other_title = conflict_other_rid
                try:
                    other_room = self.store.load_room(conflict_other_rid)
                    other_title = str(other_room.get("title") or conflict_other_rid)
                except Exception:
                    pass
                cross_room_write_warning = (
                    f"`{member}` 当前正在另一作战群「{other_title}」执行写操作，本次为只读核查，请务必以磁盘最新文件为准。"
                )
            room_active.add(member)
            self._active_member_meta[(room_id, member)] = waking_meta

        self._publish(
            room_id,
            {
                "type": "member_start",
                "room_id": room_id,
                "member": member,
                "role": role,
                "harness": waking_meta["harness"],
                "model": None,
                "effort": None,
                "sender": sender,
                "intent": intent,
                "task_id": task_id,
                "phase": "waking",
                "pid": None,
                "session_id": None,
                "read_only": is_ro,
                "read_only_clarify": read_only_clarify,
                "started_at": started_at,
                "status_text": waking_status,
            },
        )
        self._publish_state(room_id)

        t = threading.Thread(
            target=self._run_member_worker,
            kwargs={
                "room_id": room_id,
                "member": member,
                "sender": sender,
                "intent": intent,
                "message": message,
                "task_id": task_id,
                "harness_override": harness_override,
                "mode_override": mode_override,
                "read_only_clarify": read_only_clarify,
                "read_only_task": read_only_task,
                "upstream_artifacts": upstream_artifacts,
                "auto_hop": auto_hop,
                "clarify_depth": clarify_depth,
                "verify_depth": verify_depth,
                "images": list(images) if images else None,
                "cross_room_write_warning": cross_room_write_warning,
            },
            name=f"ffa-room-{room_id}-{member}",
            daemon=True,
        )
        t.start()

    def _run_member_worker(
        self,
        *,
        room_id: str,
        member: str,
        sender: str,
        intent: str,
        message: str,
        task_id: str | None,
        harness_override: str | None,
        mode_override: str | None,
        read_only_clarify: bool,
        read_only_task: bool = False,
        upstream_artifacts: list[dict[str, Any]] | None,
        auto_hop: bool,
        clarify_depth: int,
        verify_depth: int = 0,
        images: list[str] | None = None,
        cross_room_write_warning: str | None = None,
    ) -> None:
        slot_acquired = False
        try:
            room = self.store.load_room(room_id)
            spec = self.store.load_spec(room_id)
            role = _member_role(room, member)
            role_key = "lead" if role in {"lead", "co_lead"} else "owner"
            member_override = (room.get("member_runtime_overrides") or {}).get(member)
            role_runtime = (room.get("role_runtime") or {}).get(role_key)
            selected_runtime = member_override or role_runtime or {}
            configured_harness = str(selected_runtime.get("harness") or "").strip() or None
            entry, eff_harness, _ = self.store.ensure_member_branch_ready(
                room_id, member, harness_override=harness_override or configured_harness
            )
            entry, rollover_info = self.store.maybe_rollover_member_branch(
                room_id, member, eff_harness
            )
            if rollover_info is not None:
                ro_ev = self.store.append_timeline_event(
                    room_id,
                    {
                        "type": "system",
                        "kind": "branch_rollover",
                        "sender": "system",
                        "target": member,
                        "content": (
                            f"已自动对 `{member}` 执行分支会话滚动重置（{rollover_info.get('reason', '')}），"
                            "保留干净台账并清除历史冗余工具输出。"
                        ),
                        "rollover": rollover_info,
                    },
                )
                self._publish(room_id, {"type": "timeline_event", "event": ro_ev})
            bindings = entry.get("bindings") if isinstance(entry.get("bindings"), dict) else {}
            b_obj = bindings.get(eff_harness) if isinstance(bindings.get(eff_harness), dict) else None
            conv_id = str(b_obj.get("session_id") or "") if b_obj else f"{room_id}__{member}"
            cwd_str = str(entry.get("cwd") or self.config.runs_dir.parent)
            cwd_path = Path(cwd_str)

            self._acquire_thread_slot(room_id, member, harness=eff_harness, prompt=message, cwd=cwd_str)
            slot_acquired = True

            bb_data = self.store.load_room_blackboard(room_id)
            bb_hash = (
                hashlib.sha256(json.dumps(bb_data, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:12]
                if isinstance(bb_data, dict)
                else ""
            )
            bstate = self.store.load_member_branch_state(room_id, member)
            same_session = bool(conv_id and conv_id == bstate.get("initialized_session_id"))
            bb_changed = bb_hash != str(bstate.get("blackboard_hash") or "")
            cross_room_notes = self.store.summarize_cross_room_activity(room_id, member)
            prompt = build_member_team_message_prompt(
                room=room,
                spec=spec,
                recipient=member,
                recipient_role=role,
                sender=sender,
                intent=intent,
                message=message,
                task_id=task_id,
                blackboard_data=bb_data if (not same_session or bb_changed) else None,
                read_only_clarify=read_only_clarify,
                read_only_task=read_only_task,
                upstream_artifacts=upstream_artifacts,
                cross_room_notes=cross_room_notes or None,
                cross_room_write_warning=cross_room_write_warning,
                compact_envelope=same_session,
            )
            eff_mode = "plan" if read_only_clarify else (mode_override or self.config.agy_mode)
            room_models = room.get("model_by_harness") if isinstance(room.get("model_by_harness"), dict) else {}
            room_efforts = room.get("effort_by_harness") if isinstance(room.get("effort_by_harness"), dict) else {}
            runtime_for_harness = selected_runtime if configured_harness == eff_harness else {}
            eff_model = str(runtime_for_harness.get("model") or room_models.get(eff_harness) or "").strip() or None
            if eff_model is None and eff_harness == "agy":
                eff_model = self.config.agy_model
            # Missing effort inherits from the room; an empty value uses the runner default.
            eff_effort = str(runtime_for_harness.get("effort", room_efforts.get(eff_harness)) or "").strip() or None
            is_read_only = bool(read_only_task or read_only_clarify)
            sender_label = "用户" if sender == "user" else (sender or "系统")
            starting_status = f"分支已就绪，正在启动 {eff_harness} 进程（来自 {sender_label}）..."
            with self._lock:
                prev_meta = self._active_member_meta.get((room_id, member)) or {}
                started_at = str(prev_meta.get("started_at") or self.store.now_iso())
                self._active_member_meta[(room_id, member)] = {
                    "role": role,
                    "harness": eff_harness,
                    "model": eff_model,
                    "effort": eff_effort,
                    "sender": sender,
                    "intent": intent,
                    "task_id": task_id,
                    "phase": "starting",
                    "pid": None,
                    "session_id": conv_id,
                    "read_only": is_read_only,
                    "read_only_clarify": read_only_clarify,
                    "started_at": started_at,
                    "focus": str(prev_meta.get("focus") or ""),
                    "status_text": starting_status,
                    "steps": list(prev_meta.get("steps") or []),
                    "text": str(prev_meta.get("text") or ""),
                }

            self._publish(
                room_id,
                {
                    "type": "member_start",
                    "room_id": room_id,
                    "member": member,
                    "role": role,
                    "harness": eff_harness,
                    "model": eff_model,
                    "effort": eff_effort,
                    "sender": sender,
                    "intent": intent,
                    "task_id": task_id,
                    "phase": "starting",
                    "pid": None,
                    "session_id": conv_id,
                    "mode": eff_mode,
                    "read_only": is_read_only,
                    "read_only_clarify": read_only_clarify,
                    "started_at": started_at,
                    "status_text": starting_status,
                },
            )
            self._publish_state(room_id)

            def _on_event(ev: dict[str, Any]) -> None:
                self._update_live_member_meta(room_id, member, ev)
                self._publish(
                    room_id,
                    {
                        "type": "member_stream",
                        "room_id": room_id,
                        "member": member,
                        "harness": eff_harness,
                        "payload": ev,
                    },
                )

            def _on_process(proc: Any) -> None:
                pid = getattr(proc, "pid", None) if proc is not None else None
                status_msg = ""
                phase_val = "running" if proc is not None else "finalizing"
                with self._lock:
                    meta = self._active_member_meta.get((room_id, member))
                    if proc is None:
                        self._active_procs.pop((room_id, member), None)
                        if isinstance(meta, dict):
                            meta["phase"] = "finalizing"
                            meta["status_text"] = "进程已返回，正在同步分支台账与路由下一步..."
                            status_msg = meta["status_text"]
                    else:
                        self._active_procs[(room_id, member)] = proc
                        if isinstance(meta, dict):
                            meta["pid"] = pid
                            meta["phase"] = "running"
                            cur_st = str(meta.get("status_text") or "")
                            if not cur_st or cur_st.startswith("正在唤醒") or cur_st.startswith("分支已就绪"):
                                meta["status_text"] = (
                                    f"正在与 {eff_harness} 进程通信（"
                                    + (f"PID {pid} · " if pid else "")
                                    + f"会话 {conv_id[:8]}），等待模型响应..."
                                )
                            status_msg = str(meta.get("status_text") or "")
                self._publish(
                    room_id,
                    {
                        "type": "member_process",
                        "room_id": room_id,
                        "member": member,
                        "phase": phase_val,
                        "pid": pid,
                        "harness": eff_harness,
                        "session_id": conv_id,
                        "status_text": status_msg,
                    },
                )
                self._publish_state(room_id)

            res = run_harness_turn(
                eff_harness,
                prompt,
                conversation_id=conv_id,
                cwd=cwd_path,
                config=self.config,
                thread_entry=entry,
                mode=eff_mode,
                model=eff_model,
                effort=eff_effort,
                images=images or None,
                dangerously_skip_permissions=self.config.dangerously_skip_permissions,
                enable_ui_questions=True,
                enable_skills=True,
                print_timeout=self.config.print_timeout,
                warn_after=self.config.agy_warn_after,
                idle_timeout=None if eff_harness == "agy" else DEFAULT_MEMBER_IDLE_TIMEOUT,
                skip_ui_protocol_header=same_session,
                turn_meta={
                    "scope": "room",
                    "room_id": room_id,
                    "member": member,
                    "role": role,
                    "sender": sender,
                    "intent": intent,
                    "task_id": task_id,
                    "message": message,
                    "harness": eff_harness,
                    "mode": eff_mode,
                    "model": eff_model,
                    "effort": eff_effort,
                    "images": list(images or []),
                    "read_only_task": read_only_task,
                    "read_only_clarify": read_only_clarify,
                    "auto_hop": auto_hop,
                    "clarify_depth": clarify_depth,
                    "verify_depth": verify_depth,
                },
                on_event=_on_event,
                on_process=_on_process,
            )

            eff_conv_id = str(res.conversation_id or conv_id or "")
            if eff_harness == "agy" and eff_conv_id and eff_conv_id != conv_id:
                try:
                    self.store.record_branch_agy_binding(room_id, member, eff_conv_id)
                except Exception:
                    pass
            if res.outcome == "completed":
                self.store.sync_member_branch(room_id, member, eff_harness)
                try:
                    self.store.record_branch_turn_state(
                        room_id,
                        member,
                        session_id=eff_conv_id,
                        blackboard_hash=bb_hash,
                    )
                except Exception:
                    pass

            self._handle_member_result(
                room_id=room_id,
                member=member,
                role=role,
                harness=eff_harness,
                model_used=eff_model,
                effort_used=eff_effort,
                trigger_sender=sender,
                turn_intent=intent,
                task_id=task_id,
                res=res,
                auto_hop=auto_hop,
                clarify_depth=clarify_depth,
                verify_depth=verify_depth,
                read_only=is_read_only,
            )
        except Exception as exc:
            ev = self.store.append_timeline_event(
                room_id,
                {
                    "type": "system",
                    "kind": "error",
                    "sender": member,
                    "content": f"`{member}` 执行异常：{exc}",
                    "error": str(exc),
                },
            )
            self._publish(room_id, {"type": "timeline_event", "event": ev})
            self._publish(
                room_id,
                {"type": "member_end", "room_id": room_id, "member": member, "outcome": "failed", "error": str(exc)},
            )
        finally:
            with self._lock:
                self._active_procs.pop((room_id, member), None)
                self._active_member_meta.pop((room_id, member), None)
                self._stopped_members.discard((room_id, member))
                active_set = self._active_members.get(room_id)
                if active_set is not None:
                    active_set.discard(member)
                still_active = bool(active_set)
            if slot_acquired:
                self._release_thread_slot(room_id, member)
            self._finalize_room_idle_if_done(room_id, still_active=still_active)
            if self._monitor_engine is not None:
                self._monitor_engine.notify_target_idle(f"room:{room_id}:{member}")

    def _handle_member_result(
        self,
        *,
        room_id: str,
        member: str,
        role: str,
        harness: str,
        model_used: str | None = None,
        effort_used: str | None = None,
        trigger_sender: str = "",
        turn_intent: str = "",
        task_id: str | None,
        res: Any,
        auto_hop: bool,
        clarify_depth: int,
        verify_depth: int = 0,
        read_only: bool = False,
    ) -> None:
        raw_text = str(getattr(res, "response_text", "") or "")
        dispatches, clean_text = parse_ffa_dispatches(raw_text)
        questions = parse_ffa_questions(raw_text)
        outcome = str(getattr(res, "outcome", "completed") or "completed")
        err_msg = getattr(res, "error", None)
        duration = getattr(res, "duration_seconds", None)

        agent_ev = self.store.append_timeline_event(
            room_id,
            {
                "type": "agent",
                "sender": member,
                "trigger_sender": trigger_sender,
                "role": role,
                "harness": harness,
                "model": model_used,
                "effort": effort_used,
                "intent": turn_intent,
                "task_id": task_id,
                "content": clean_text,
                "raw_response": raw_text,
                "dispatches": dispatches,
                "questions": questions,
                "outcome": outcome,
                "error": err_msg,
                "duration_seconds": duration,
                "auto_hop": auto_hop,
                "read_only": read_only,
            },
        )
        self._publish(room_id, {"type": "timeline_event", "event": agent_ev})
        self._publish(
            room_id,
            {
                "type": "member_end",
                "room_id": room_id,
                "member": member,
                "outcome": outcome,
                "error": err_msg,
                "duration_seconds": duration,
            },
        )

        with self._lock:
            manually_stopped = (room_id, member) in self._stopped_members
            self._stopped_members.discard((room_id, member))
            if manually_stopped or room_id in self._paused_rooms or self._shutdown:
                if manually_stopped and task_id and outcome != "completed":
                    self._mark_task_status(room_id, task_id, status="failed", blocker=str(err_msg or "用户已手动停止"))
                return

        if outcome != "completed":
            if task_id:
                self._mark_task_status(room_id, task_id, status="failed", blocker=str(err_msg or outcome))
            return

        # 1. Apply structured task list updates if Lead supplied spec_tasks
        for d in dispatches:
            if isinstance(d.get("spec_tasks"), list) and d["spec_tasks"] and member == self.store.load_room(room_id).get("lead"):
                cur_spec = self.store.load_spec(room_id)
                merged_tasks = self._merge_spec_tasks(list(cur_spec.get("tasks") or []), d["spec_tasks"])
                self.store.save_spec(room_id, {**cur_spec, "tasks": merged_tasks})

        # 2. Check human gate (`ffa-question` or `intent == "ask_user"`)
        ask_dispatches = [d for d in dispatches if d["intent"] == "ask_user"]
        if questions or ask_dispatches:
            if task_id:
                self._mark_task_status(room_id, task_id, status="waiting_user")
            room = self.store.load_room(room_id)
            prompt_summary = "; ".join(d["message"] for d in ask_dispatches if d.get("message")) or clean_text[:200]
            q_list = questions or [
                {
                    "id": f"ask-{uuid4().hex[:6]}",
                    "question": prompt_summary or f"{member} 请求你确认下一步决策：",
                    "options": ["继续执行", "调整方案后再执行"],
                    "multi_select": False,
                }
            ]
            pq = {
                "id": f"q-{uuid4().hex[:8]}",
                "asked_by": member,
                "questions": q_list,
                "prompt_summary": prompt_summary,
                "created_at": self.store.now_iso(),
            }
            self.store.save_room({**room, "status": "waiting_user", "pending_question": pq})
            q_ev = self.store.append_timeline_event(
                room_id,
                {
                    "type": "system",
                    "kind": "question_gate",
                    "sender": member,
                    "content": f"`{member}` 发起人类门禁确认，自动路由已挂起等待选择。",
                    "pending_question": pq,
                },
            )
            self._publish(room_id, {"type": "timeline_event", "event": q_ev})
            self._publish_state(room_id)
            return

        # 3. Handle blocked_fact_mismatch pushback
        mismatch_dispatches = [
            d for d in dispatches
            if d.get("blocker") and ("blocked_fact_mismatch" in d["blocker"].lower() or d["intent"] == "report")
        ]
        if any(d.get("blocker") for d in dispatches):
            first_blocked = next(d for d in dispatches if d.get("blocker"))
            b_tid = first_blocked.get("task_id") or task_id
            b_reason = str(first_blocked.get("blocker") or "")
            if b_tid:
                self._mark_task_status(
                    room_id,
                    b_tid,
                    status="blocked",
                    blocker=b_reason,
                    summary=first_blocked.get("message") or "",
                )
            room = self.store.load_room(room_id)
            lead = str(room.get("lead") or "")
            notice = self.store.append_timeline_event(
                room_id,
                {
                    "type": "system",
                    "kind": "fact_mismatch_blocked",
                    "sender": member,
                    "task_id": b_tid,
                    "content": f"`{member}` 触发事实冲突打回（{b_reason}），已挂起下游并退回 `{lead}` 重新对齐契约。",
                },
            )
            self._publish(room_id, {"type": "timeline_event", "event": notice})
            self._publish_state(room_id)
            if lead and member != lead:
                self._enqueue_auto_hop(
                    room_id,
                    member=lead,
                    sender=member,
                    intent="report",
                    task_id=b_tid,
                    message=f"事实冲突打回（{b_reason}）：\n{first_blocked.get('message') or clean_text}",
                    clarify_depth=0,
                )
            return

        # 4. Handle explicit `complete` intent from Primary Lead (Co-Lead redirects to Primary Lead)
        if any(d["intent"] == "complete" for d in dispatches):
            if role == "lead":
                room = self.store.load_room(room_id)
                comp_ev = self.store.append_timeline_event(
                    room_id,
                    {
                        "type": "system",
                        "kind": "completed",
                        "sender": member,
                        "content": "本轮协作已收敛，可直接继续讨论或布置新任务；如需沉淀阶段成果，可点击右上角「同步回主线」（不关群），或专题彻底结束时再归档。",
                    },
                )
                self.store.save_room({**room, "status": "completed"})
                self._publish(room_id, {"type": "timeline_event", "event": comp_ev})
                self._publish_state(room_id)
                return
            if role == "co_lead":
                room = self.store.load_room(room_id)
                lead = str(room.get("lead") or "")
                comp_d = next(d for d in dispatches if d["intent"] == "complete")
                if lead and lead != member:
                    self._enqueue_auto_hop(
                        room_id,
                        member=lead,
                        sender=member,
                        intent="report",
                        task_id=comp_d.get("task_id") or task_id,
                        message=f"协作 Lead `{member}` 已完成其负责部分并提议收口：\n{comp_d.get('summary') or comp_d.get('message') or clean_text}",
                        clarify_depth=0,
                    )
                self._publish_state(room_id)
                return

        # 5. Process `task`, `clarify`, `verify`/`challenge`, `report`
        room = self.store.load_room(room_id)
        lead = str(room.get("lead") or "")
        co_leads = list(room.get("co_leads") or [])
        members = list(room.get("members") or [])
        allow_clarify = bool(room.get("allow_peer_clarify", False))

        reported_any_done = False
        routed_co_lead_targets: set[str] = set()
        for d in dispatches:
            d_intent = d["intent"]
            d_tid = d.get("task_id") or task_id
            if d_intent == "task":
                is_ro_dispatch = bool(d.get("read_only", False))
                if role == "co_lead" and not is_ro_dispatch:
                    # Co-Lead write proposals route to Primary Lead for Spec coordination
                    if lead and lead != member:
                        proposed_to = ", ".join(d.get("to") or []) or "待定"
                        self._enqueue_auto_hop(
                            room_id,
                            member=lead,
                            sender=member,
                            intent="report",
                            task_id=d_tid,
                            message=(
                                f"协作 Lead `{member}` 提议向 `{proposed_to}` 派发写任务（请审核并入 Spec 后统一派发）：\n"
                                f"{d.get('message') or clean_text}"
                            ),
                            clarify_depth=0,
                        )
                    continue
                if role == "owner":
                    # Strict star guard: owners cannot directly assign tasks
                    if lead:
                        self._enqueue_auto_hop(
                            room_id,
                            member=lead,
                            sender=member,
                            intent="report",
                            task_id=d_tid,
                            message=f"成员 `{member}` 请求你协助派发任务：\n{d.get('message') or clean_text}",
                            clarify_depth=0,
                        )
                    continue
                for tgt in d.get("to") or []:
                    if tgt not in members or tgt == member:
                        continue
                    if role == "lead" and d_tid and not self._are_task_deps_satisfied(room_id, d_tid):
                        self._mark_task_status(room_id, d_tid, status="pending", owner=tgt)
                        continue
                    if role == "lead" and d_tid:
                        self._mark_task_status(room_id, d_tid, status="in_progress", owner=tgt)
                    self._enqueue_auto_hop(
                        room_id,
                        member=tgt,
                        sender=member,
                        intent="task",
                        task_id=d_tid,
                        message=d.get("message") or clean_text,
                        read_only_task=is_ro_dispatch,
                        clarify_depth=0,
                    )

            elif d_intent == "clarify":
                raw_targets = [t for t in (d.get("to") or []) if t in members and t != member]
                lead_targets = [t for t in raw_targets if _is_any_lead(room, member) and _is_any_lead(room, t)]
                other_targets = [t for t in raw_targets if t not in lead_targets]

                # Peer negotiation among Primary Lead and Co-Leads is always allowed (capped at 4 hops)
                if lead_targets:
                    if clarify_depth >= 4:
                        msg = (
                            f"多 Lead 协商已达单链 4 跳上限，请主责 Lead `{lead}` 裁决或通过 `ffa-question` 交由人类拍板：\n"
                            f"{d.get('message') or clean_text}"
                        )
                        if lead and member != lead:
                            self._enqueue_auto_hop(
                                room_id,
                                member=lead,
                                sender=member,
                                intent="report",
                                task_id=d_tid,
                                message=msg,
                                clarify_depth=0,
                            )
                    else:
                        for tgt in lead_targets:
                            self._enqueue_auto_hop(
                                room_id,
                                member=tgt,
                                sender=member,
                                intent="clarify",
                                task_id=d_tid,
                                message=d.get("message") or clean_text,
                                read_only_clarify=False,
                                read_only_task=True,
                                clarify_depth=clarify_depth + 1,
                            )

                if other_targets:
                    if not allow_clarify or clarify_depth >= 2:
                        msg = (
                            f"点对点只读澄清未启用或已达最大 2 跳上限，已转交 Lead `{lead}` 裁决：\n"
                            f"{d.get('message') or clean_text}"
                        )
                        if lead and member != lead:
                            self._enqueue_auto_hop(
                                room_id,
                                member=lead,
                                sender=member,
                                intent="report",
                                task_id=d_tid,
                                message=msg,
                                clarify_depth=0,
                            )
                        continue
                    for tgt in other_targets:
                        self._enqueue_auto_hop(
                            room_id,
                            member=tgt,
                            sender=member,
                            intent="clarify",
                            task_id=d_tid,
                            message=d.get("message") or clean_text,
                            read_only_clarify=True,
                            clarify_depth=clarify_depth + 1,
                        )

            elif d_intent in {"verify", "challenge"}:
                raw_targets = [t for t in (d.get("to") or []) if t in members and t != member]
                if d_intent == "challenge" and not raw_targets and lead and member != lead:
                    raw_targets = [lead]
                ev_list = [str(x).strip() for x in (d.get("evidence") or []) if str(x).strip()]
                msg_body = d.get("message") or clean_text
                if ev_list and "证据锚点" not in msg_body:
                    msg_body = msg_body.rstrip() + "\n\n证据锚点：\n" + "\n".join(f"- {item}" for item in ev_list)
                for tgt in raw_targets:
                    both_leads = _is_any_lead(room, member) and _is_any_lead(room, tgt)
                    co_lead_to_owner = role == "co_lead" and tgt in members
                    if not both_leads and not co_lead_to_owner and member != lead and tgt != lead and not allow_clarify:
                        tgt = lead if (lead in members and lead != member) else ""
                        if not tgt:
                            continue
                    if not _is_any_lead(room, member) and _is_any_lead(room, tgt):
                        allowed = verify_depth <= 1
                        next_depth = 2 if verify_depth >= 1 else 1
                    elif both_leads:
                        allowed = verify_depth <= 1
                        next_depth = verify_depth + 1
                    else:
                        allowed = verify_depth == 0
                        next_depth = 1
                    if not allowed:
                        lim_ev = self.store.append_timeline_event(
                            room_id,
                            {
                                "type": "system",
                                "kind": "verify_limit_reached",
                                "sender": member,
                                "task_id": d_tid,
                                "content": (
                                    f"`{member}` 已达 1 轮证据对账上限，不再自动发起 `{d_intent}` 往返；"
                                    "请按证据优先级定案，或用 `ffa-question` 交由人类裁决。"
                                ),
                            },
                        )
                        self._publish(room_id, {"type": "timeline_event", "event": lim_ev})
                        continue
                    self._enqueue_auto_hop(
                        room_id,
                        member=tgt,
                        sender=member,
                        intent=d_intent,
                        task_id=d_tid,
                        message=msg_body,
                        read_only_task=True,
                        clarify_depth=0,
                        verify_depth=next_depth,
                    )

            elif d_intent == "report":
                if d_tid and role in {"owner", "co_lead"}:
                    self._mark_task_status(
                        room_id,
                        d_tid,
                        status="done",
                        artifacts_produced=d.get("artifacts_produced") or [],
                        summary=d.get("message") or "",
                    )
                    reported_any_done = True
                if role in {"lead", "co_lead"}:
                    # Lead / Co-Lead reports directly to specified peer Lead(s) (or Primary Lead fallback for co_lead)
                    rep_targets = [t for t in (d.get("to") or []) if t in members and t != member and _is_any_lead(room, t)]
                    if not rep_targets and role == "co_lead" and lead and lead != member:
                        rep_targets = [lead]
                    ev_list = [str(x).strip() for x in (d.get("evidence") or []) if str(x).strip()]
                    rep_msg = d.get("message") or clean_text
                    if ev_list and "证据锚点" not in rep_msg:
                        rep_msg = rep_msg.rstrip() + "\n\n证据锚点：\n" + "\n".join(f"- {item}" for item in ev_list)
                    for tgt in rep_targets:
                        self._enqueue_auto_hop(
                            room_id,
                            member=tgt,
                            sender=member,
                            intent="report",
                            task_id=d_tid,
                            message=rep_msg,
                            clarify_depth=0,
                            verify_depth=verify_depth,
                        )
                elif role == "owner":
                    explicit_co_targets = [t for t in (d.get("to") or []) if t in co_leads and t != member]
                    if not d.get("to") and trigger_sender in co_leads and trigger_sender != member:
                        explicit_co_targets = [trigger_sender]
                    for tgt in explicit_co_targets:
                        routed_co_lead_targets.add(tgt)
                        self._enqueue_auto_hop(
                            room_id,
                            member=tgt,
                            sender=member,
                            intent="report",
                            task_id=d_tid,
                            message=d.get("message") or clean_text,
                            clarify_depth=0,
                            verify_depth=verify_depth,
                        )
                    if not explicit_co_targets and not d_tid and clarify_depth > 0:
                        # Clarify answer round-trip back to the requesting peer
                        for tgt in d.get("to") or []:
                            if tgt in members and tgt != member and tgt != lead:
                                self._enqueue_auto_hop(
                                    room_id,
                                    member=tgt,
                                    sender=member,
                                    intent="report",
                                    task_id=d_tid,
                                    message=d.get("message") or clean_text,
                                    clarify_depth=clarify_depth,
                                    verify_depth=verify_depth,
                                )

        # 3.5 Handle `intent == "watch"` dispatches (register zero-token monitor and release worker)
        for d in dispatches:
            if d.get("intent") != "watch":
                continue
            if self._monitor_engine is None:
                continue
            w_cfg = dict(d.get("watch") or {})
            # If the agent already registered monitors via `ffa-watch` CLI and only emitted
            # `{"intent":"watch", "to":["user"], "message":"..."}` as a clean wait-state signoff,
            # do not attempt a redundant create_monitor call without a probe spec.
            if not isinstance(w_cfg.get("probe"), dict):
                continue
            from flowforge.monitors.models import MonitorActor

            w_target = dict(w_cfg.get("target") or {})
            w_target.setdefault("type", "room")
            w_target.setdefault("room_id", room_id)
            if not w_target.get("member"):
                raw_to = [
                    t for t in (d.get("to") or [])
                    if isinstance(t, str) and t.strip() and t.strip().lower() not in {"user", "all", "system", "monitor"}
                ]
                w_target["member"] = raw_to[0] if raw_to else member
            if not w_target.get("task_id") and (d.get("task_id") or task_id):
                w_target["task_id"] = d.get("task_id") or task_id
            w_cfg["target"] = w_target
            if not w_cfg.get("note") and d.get("message"):
                w_cfg["note"] = d["message"]
            actor = MonitorActor(source="agent", room_id=room_id, member=member, role=role)
            try:
                created_mon = self._monitor_engine.create_monitor(w_cfg, actor=actor)
                self.post_system_event(
                    room_id,
                    kind="watchdog_done",
                    sender="monitor",
                    content=(
                        f"[已挂起零 Token 监控] `{created_mon['name']}`（ID: `{created_mon['id']}` · "
                        f"探针: `{created_mon['probe']['kind']}` · 命中后唤醒 `{created_mon['target'].get('member')}`）"
                    ),
                    meta={"monitor_id": created_mon["id"]},
                )
            except Exception as exc:
                self.post_system_event(
                    room_id,
                    kind="watchdog_alert",
                    sender="monitor",
                    content=f"[监控注册失败 · {member}] {exc}",
                )

        # Artifact-centric DAG trigger: wake ready downstream owners directly when deps are done
        triggered_dag = False
        if reported_any_done or (role == "owner" and not dispatches):
            triggered_dag = self._trigger_ready_dag_tasks(room_id, trigger_sender=member)

        # If owner finished and did NOT trigger downstream DAG tasks and wasn't blocked/waiting,
        # wake Primary Lead for Fan-in check only if reporting to Lead (not solely to a Co-Lead)
        if role == "owner" and not triggered_dag:
            explicit_to_lead = [
                d for d in dispatches
                if d["intent"] == "report"
                and (
                    lead in (d.get("to") or [])
                    or (not d.get("to") and trigger_sender not in co_leads)
                )
            ]
            if explicit_to_lead and lead and lead != member:
                combined = "\n".join(d.get("message") or clean_text for d in explicit_to_lead)
                last_tid = explicit_to_lead[-1].get("task_id") or task_id
                # Fan-in guard: if other members are genuinely running right now, buffer report & wait for last finisher
                if self._other_owners_busy_or_in_progress(room_id, exclude_member=member):
                    with self._lock:
                        self._pending_fanin_reports.setdefault(room_id, []).append(
                            f"【并行任务先行回报 · {member}" + (f" / {last_tid}" if last_tid else "") + f"】\n{combined}"
                        )
                else:
                    with self._lock:
                        prior = self._pending_fanin_reports.pop(room_id, [])
                    if prior:
                        full_msg = "\n\n---\n\n".join(
                            prior + [f"【最终回报 · {member}" + (f" / {last_tid}" if last_tid else "") + f"】\n{combined}"]
                        )
                    else:
                        full_msg = combined
                    self._enqueue_auto_hop(
                        room_id,
                        member=lead,
                        sender=member,
                        intent="report",
                        task_id=last_tid,
                        message=full_msg,
                        clarify_depth=0,
                        verify_depth=verify_depth,
                    )

        self._publish_state(room_id)

    def _enqueue_auto_hop(
        self,
        room_id: str,
        *,
        member: str,
        sender: str,
        intent: str,
        message: str,
        task_id: str | None = None,
        read_only_clarify: bool = False,
        read_only_task: bool = False,
        upstream_artifacts: list[dict[str, Any]] | None = None,
        clarify_depth: int = 0,
        verify_depth: int = 0,
    ) -> bool:
        room = self.store.load_room(room_id)
        if room.get("status") in {"paused", "archived", "waiting_user", "completed"}:
            return False
        used = int(room.get("auto_hops_used") or 0) + 1
        max_hops = int(room.get("max_auto_hops") or 16)
        if used > max_hops:
            self.store.save_room({**room, "status": "paused"})
            cb_ev = self.store.append_timeline_event(
                room_id,
                {
                    "type": "system",
                    "kind": "circuit_breaker",
                    "sender": "system",
                    "content": f"已触发自动路由跳数熔断（{used - 1}/{max_hops} 跳），作战群已自动暂停等待人工介入或续派。",
                },
            )
            self._publish(room_id, {"type": "timeline_event", "event": cb_ev})
            self._publish_state(room_id)
            return False

        self.store.save_room({**room, "status": "running", "auto_hops_used": used})
        self._schedule_member_turn(
            room_id,
            member=member,
            sender=sender,
            intent=intent,
            message=message,
            task_id=task_id,
            read_only_clarify=read_only_clarify,
            read_only_task=read_only_task,
            upstream_artifacts=upstream_artifacts,
            auto_hop=True,
            clarify_depth=clarify_depth,
            verify_depth=verify_depth,
        )
        return True

    def _merge_spec_tasks(
        self,
        existing: list[dict[str, Any]],
        incoming: list[Any],
    ) -> list[dict[str, Any]]:
        by_id = {str(t.get("id")): dict(t) for t in existing if isinstance(t, dict) and t.get("id")}
        order = [str(t.get("id")) for t in existing if isinstance(t, dict) and t.get("id")]
        for raw in incoming:
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            tid = str(raw["id"]).strip()
            if tid in by_id:
                cur = by_id[tid]
                for key in ("title", "owner", "depends_on", "artifacts_expected"):
                    if key in raw and raw[key] is not None:
                        cur[key] = raw[key]
                cur["updated_at"] = self.store.now_iso()
            else:
                order.append(tid)
                by_id[tid] = dict(raw)
        return [by_id[tid] for tid in order]

    def _mark_task_status(
        self,
        room_id: str,
        task_id: str,
        *,
        status: str,
        owner: str | None = None,
        artifacts_produced: list[str] | None = None,
        blocker: str | None = None,
        summary: str | None = None,
    ) -> None:
        spec = self.store.load_spec(room_id)
        tasks = [dict(t) for t in (spec.get("tasks") or []) if isinstance(t, dict)]
        matched = False
        for t in tasks:
            if t.get("id") != task_id:
                continue
            t["status"] = status
            if owner:
                t["owner"] = owner
            if artifacts_produced:
                merged_arts = list(dict.fromkeys([*(t.get("artifacts_produced") or []), *artifacts_produced]))
                t["artifacts_produced"] = merged_arts
            if blocker is not None:
                t["blocker"] = blocker or None
            elif status == "done":
                t["blocker"] = None
            if summary:
                t["summary"] = summary[:400]
            t["updated_at"] = self.store.now_iso()
            matched = True
            break
        if matched:
            self.store.save_spec(room_id, {**spec, "tasks": tasks})

    def _are_task_deps_satisfied(self, room_id: str, task_id: str) -> bool:
        spec = self.store.load_spec(room_id)
        by_id = {str(t.get("id")): t for t in (spec.get("tasks") or []) if isinstance(t, dict)}
        task = by_id.get(task_id)
        if not task:
            return True
        for dep in task.get("depends_on") or []:
            d_obj = by_id.get(dep)
            if not d_obj or d_obj.get("status") != "done":
                return False
        return True

    def _trigger_ready_dag_tasks(self, room_id: str, *, trigger_sender: str) -> bool:
        spec = self.store.load_spec(room_id)
        room = self.store.load_room(room_id)
        members = set(room.get("members") or [])
        tasks = [dict(t) for t in (spec.get("tasks") or []) if isinstance(t, dict)]
        by_id = {str(t.get("id")): t for t in tasks if t.get("id")}

        ready_tasks: list[dict[str, Any]] = []
        for t in tasks:
            if t.get("status") != "pending":
                continue
            deps = [str(d) for d in (t.get("depends_on") or []) if str(d).strip()]
            if not deps:
                continue
            if all(by_id.get(d, {}).get("status") == "done" for d in deps):
                owner = str(t.get("owner") or "").strip()
                if owner in members:
                    ready_tasks.append(t)

        if not ready_tasks:
            return False

        triggered_any = False
        for t in ready_tasks:
            tid = str(t["id"])
            owner = str(t["owner"])
            upstream = [
                {
                    "task_id": d,
                    "artifacts_produced": by_id[d].get("artifacts_produced") or [],
                    "summary": by_id[d].get("summary") or "",
                }
                for d in (t.get("depends_on") or [])
                if d in by_id
            ]
            self._mark_task_status(room_id, tid, status="in_progress")
            dag_ev = self.store.append_timeline_event(
                room_id,
                {
                    "type": "system",
                    "kind": "task_dag_triggered",
                    "sender": "system",
                    "task_id": tid,
                    "target": owner,
                    "content": f"前序依赖已完成，DAG 自动唤醒 `{owner}` 执行任务 `[{tid}] {t.get('title', '')}`（跳过 Lead 中转）。",
                },
            )
            self._publish(room_id, {"type": "timeline_event", "event": dag_ev})
            msg = (
                f"前序依赖任务已全部完成，请开始执行任务 `[{tid}] {t.get('title', '')}`。\n"
                f"预期产物：{', '.join(t.get('artifacts_expected') or []) or '按 Spec 约定'}。"
            )
            enq = self._enqueue_auto_hop(
                room_id,
                member=owner,
                sender=trigger_sender,
                intent="task",
                task_id=tid,
                message=msg,
                upstream_artifacts=upstream,
                clarify_depth=0,
            )
            triggered_any = triggered_any or enq
        return triggered_any

    def _other_owners_busy_or_in_progress(self, room_id: str, *, exclude_member: str) -> bool:
        with self._lock:
            active = {m for m in self._active_members.get(room_id, set()) if m != exclude_member}
        if active:
            return True
        if self._monitor_engine is not None:
            try:
                room = self.store.load_room(room_id)
                lead = str(room.get("lead") or "")
                co_leads = set(str(x) for x in (room.get("co_leads") or []) if x)
                owners = {
                    str(m)
                    for m in (room.get("members") or [])
                    if m and str(m) != lead and str(m) not in co_leads
                }
                if self._monitor_engine.has_active_owner_monitor(
                    room_id, exclude_member=exclude_member, owner_members=owners
                ):
                    return True
            except Exception:
                pass
        return False

    def _finalize_room_idle_if_done(self, room_id: str, *, still_active: bool) -> None:
        if still_active:
            self._publish_state(room_id)
            return
        try:
            room = self.store.load_room(room_id)
            if room.get("status") == "running":
                self.store.save_room({**room, "status": "idle"})
        except Exception:
            pass
        self._publish_state(room_id)
        self._publish(room_id, {"type": "worker_done", "room_id": room_id})
