"""FFa Universal Monitor Engine: adaptive scheduling, edge triggers, debounce, busy queue & webhooks."""

from __future__ import annotations

import asyncio
import copy
import time
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

from flowforge.config import FlowForgeConfig

from .models import (
    ACTIVE_LIKE_STATUSES,
    TERMINAL_STATUSES,
    MonitorActor,
    MonitorConflictError,
    MonitorNotFoundError,
    MonitorPermissionError,
    check_actor_permission,
    clip_digest,
    normalize_monitor_create,
    now_dt,
    now_iso,
    parse_iso,
    target_key_for_monitor,
)
from .probes import ProbeOutcome, execute_probe_batch
from .ssh_pool import SshProbePool
from .store import MonitorStore, monitors_root_for_config


def format_webhook_payload(url: str, *, title: str, body: str, meta: dict[str, Any]) -> dict[str, Any]:
    """Auto-adapt webhook JSON body for Feishu/Lark, WeCom, Bark, or generic HTTP webhooks."""
    low = url.lower()
    text = f"[{title}]\n{body}".strip()
    if "open.feishu.cn" in low or "open.larksuite.com" in low:
        return {"msg_type": "text", "content": {"text": text}}
    if "qyapi.weixin.qq.com" in low:
        return {"msgtype": "text", "text": {"content": text}}
    if "api.day.app" in low:
        return {"title": title, "body": body}
    return {"event": "ffa_monitor", "title": title, "body": body, "meta": meta}


class MonitorEngine:
    """Zero-token async scheduler coordinating probes, edge triggers, wakeups & UI broadcasts."""

    def __init__(
        self,
        config: FlowForgeConfig,
        *,
        store: MonitorStore | None = None,
        ssh_pool: SshProbePool | None = None,
        wake_room_member: Callable[[str, str | None, str, dict[str, Any]], Any] | None = None,
        post_room_event: Callable[[str, str, str, str | None, dict[str, Any] | None], Any] | None = None,
        wake_chat: Callable[[str, str, dict[str, Any]], Any] | None = None,
        is_room_paused: Callable[[str], bool] | None = None,
        is_room_member_busy: Callable[[str, str | None], bool] | None = None,
        is_chat_busy: Callable[[str], bool] | None = None,
        get_room_info: Callable[[str], dict[str, Any] | None] | None = None,
        inspect_room_health: Callable[[str, int, int], dict[str, Any]] | None = None,
        publish_ui_event: Callable[[dict[str, Any]], None] | None = None,
        tick_interval_sec: float = 3.0,
    ) -> None:
        self.config = config
        root = monitors_root_for_config(config)
        self.store = store or MonitorStore(root)
        cfg_data = self.store.get_config()
        ctl_dir = (config.runs_dir.expanduser().resolve().parent / "ssh-ctl").resolve()
        self.ssh_pool = ssh_pool or SshProbePool(
            ctl_dir, max_concurrency=int(cfg_data.get("max_ssh_concurrency") or 2)
        )
        self._wake_room_member = wake_room_member
        self._post_room_event = post_room_event
        self._wake_chat = wake_chat
        self._is_room_paused = is_room_paused
        self._is_room_member_busy = is_room_member_busy
        self._is_chat_busy = is_chat_busy
        self._get_room_info = get_room_info
        self._inspect_room_health = inspect_room_health
        self._publish_ui_event = publish_ui_event
        self.tick_interval_sec = float(tick_interval_sec)

        self._loop_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        # Debounce buffer: target_key -> {"ready_at": float, "items": list[dict]}
        self._debounce_buf: dict[str, dict[str, Any]] = {}
        # Busy-aware inbox: target_key -> list[dict]
        self._busy_inbox: dict[str, list[dict[str, Any]]] = defaultdict(list)
        # SSE subscribers for global monitor stream
        self._subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    # --- Lifecycle ---
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop_event = asyncio.Event()
        self._expire_stale_on_boot()
        self._loop_task = asyncio.create_task(self._scheduler_loop(), name="ffa-monitor-engine")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        self.store.flush(force=True)
        for q in list(self._subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()

    def _expire_stale_on_boot(self) -> None:
        now = now_dt()
        for mon in self.store.list(active_only=True):
            exp = parse_iso(mon.get("expires_at"))
            if exp and now >= exp:
                mon["status"] = "expired"
                mon["runtime"]["last_reason"] = "重启恢复时发现已超过 TTL，自动撤防"
                self.store.save(mon, flush_immediately=True)

    # --- SSE Pub/Sub ---
    def subscribe(self) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=128)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        self._subscribers.discard(q)

    def _emit_ui(self, event: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass
        if self._publish_ui_event is not None:
            try:
                self._publish_ui_event(event)
            except Exception:
                pass

    # --- Public CRUD API ---
    def get_config(self) -> dict[str, Any]:
        return self.store.get_config()

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        cfg = self.store.update_config(patch)
        self._emit_ui({"type": "monitor_config_updated", "config": cfg})
        return cfg

    def create_monitor(self, payload: dict[str, Any], *, actor: MonitorActor | None = None) -> dict[str, Any]:
        raw_target = payload.get("target") if isinstance(payload.get("target"), dict) else {}
        room_id = str(
            raw_target.get("room_id")
            or payload.get("room_id")
            or (actor.room_id if actor else "")
            or ""
        ).strip()
        default_member: str | None = None
        room_members: set[str] | None = None
        if room_id and self._get_room_info is not None:
            rinfo = self._get_room_info(room_id)
            if isinstance(rinfo, dict):
                default_member = str(rinfo.get("lead") or "").strip() or None
                mems = set(str(x) for x in (rinfo.get("members") or []) if x)
                if rinfo.get("lead"):
                    mems.add(str(rinfo["lead"]))
                for cl in rinfo.get("co_leads") or []:
                    if cl:
                        mems.add(str(cl))
                room_members = mems

        mon = normalize_monitor_create(
            payload,
            actor=actor,
            default_member=default_member,
            room_members=room_members,
        )
        saved = self.store.create(mon)
        self._emit_ui({"type": "monitor_updated", "action": "created", "monitor": saved})
        return saved

    def get_monitor(self, monitor_id: str) -> dict[str, Any]:
        return self.store.get(monitor_id)

    def list_monitors(
        self,
        *,
        room_id: str | None = None,
        chat_id: str | None = None,
        member: str | None = None,
        status: str | None = None,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        return self.store.list(
            room_id=room_id,
            chat_id=chat_id,
            member=member,
            status=status,
            active_only=active_only,
        )

    def _assert_can_mutate(self, mon: dict[str, Any], actor: MonitorActor | None) -> None:
        if actor is None or actor.source != "agent":
            return
        room_members: set[str] | None = None
        rid = str((mon.get("target") or {}).get("room_id") or "")
        if rid and self._get_room_info is not None:
            rinfo = self._get_room_info(rid)
            if isinstance(rinfo, dict):
                room_members = set(str(x) for x in (rinfo.get("members") or []) if x)
                if rinfo.get("lead"):
                    room_members.add(str(rinfo["lead"]))
                for cl in rinfo.get("co_leads") or []:
                    if cl:
                        room_members.add(str(cl))
        check_actor_permission(actor, mon["target"], room_members=room_members)

    def pause_monitor(self, monitor_id: str, *, actor: MonitorActor | None = None) -> dict[str, Any]:
        mon = self.store.get(monitor_id)
        self._assert_can_mutate(mon, actor)
        if mon["status"] in TERMINAL_STATUSES:
            raise MonitorConflictError(f"监控已处于终态（{mon['status']}），无法暂停")
        mon["status"] = "paused"
        mon["runtime"]["last_reason"] = "已手动暂停"
        saved = self.store.save(mon, flush_immediately=True)
        self._emit_ui({"type": "monitor_updated", "action": "paused", "monitor": saved})
        return saved

    def resume_monitor(self, monitor_id: str, *, actor: MonitorActor | None = None) -> dict[str, Any]:
        mon = self.store.get(monitor_id)
        self._assert_can_mutate(mon, actor)
        if mon["status"] != "paused":
            raise MonitorConflictError(f"仅 paused 状态可恢复（当前：{mon['status']}）")
        mon["status"] = "active"
        mon["runtime"]["next_check_at"] = (now_dt() + timedelta(seconds=2)).isoformat(timespec="seconds")
        mon["runtime"]["last_reason"] = "已恢复探测"
        saved = self.store.save(mon, flush_immediately=True)
        self._emit_ui({"type": "monitor_updated", "action": "resumed", "monitor": saved})
        return saved

    def cancel_monitor(self, monitor_id: str, *, actor: MonitorActor | None = None, reason: str = "已取消监控") -> dict[str, Any]:
        mon = self.store.get(monitor_id)
        self._assert_can_mutate(mon, actor)
        mon["status"] = "cancelled"
        mon["runtime"]["last_reason"] = reason
        saved = self.store.save(mon, flush_immediately=True)
        self._emit_ui({"type": "monitor_updated", "action": "cancelled", "monitor": saved})
        return saved

    def delete_monitor(self, monitor_id: str, *, actor: MonitorActor | None = None) -> dict[str, Any]:
        mon = self.store.get(monitor_id)
        self._assert_can_mutate(mon, actor)
        deleted = self.store.delete(monitor_id)
        self._emit_ui({"type": "monitor_updated", "action": "deleted", "monitor": deleted})
        return deleted

    # --- War Room / Chat Lifecycle Hooks ---
    def has_active_owner_monitor(
        self,
        room_id: str,
        *,
        exclude_member: str | None = None,
        owner_members: set[str] | None = None,
    ) -> bool:
        return self.store.has_active_for_room_owner(
            room_id, exclude_member=exclude_member, owner_members=owner_members
        )

    def on_room_paused(self, room_id: str) -> None:
        # Keep probes alive at low cost so terminal states are recorded, but suppress auto-wakes.
        for mon in self.store.list(room_id=room_id, active_only=True):
            mon["runtime"]["paused_room_suppressed"] = True
            self.store.save(mon, flush_immediately=False)

    def on_room_resumed(self, room_id: str) -> None:
        for mon in self.store.list(room_id=room_id, active_only=True):
            if mon["runtime"].pop("paused_room_suppressed", None):
                self.store.save(mon, flush_immediately=False)

    def on_room_closed(self, room_id: str, *, reason: str = "作战群已归档或删除，自动撤防") -> int:
        closed = 0
        for mon in self.store.list(room_id=room_id, active_only=True):
            mon["status"] = "cancelled"
            mon["runtime"]["last_reason"] = reason
            saved = self.store.save(mon, flush_immediately=True)
            self._emit_ui({"type": "monitor_updated", "action": "cancelled", "monitor": saved})
            closed += 1
        # Purge pending buffers for this room
        prefix = f"room:{room_id}:"
        for k in [key for key in self._debounce_buf if key.startswith(prefix)]:
            self._debounce_buf.pop(k, None)
        for k in [key for key in self._busy_inbox if key.startswith(prefix)]:
            self._busy_inbox.pop(k, None)
        return closed

    def on_chat_deleted(self, chat_id: str) -> int:
        closed = 0
        for mon in self.store.list(chat_id=chat_id, active_only=True):
            mon["status"] = "cancelled"
            mon["runtime"]["last_reason"] = "所属对话已删除，自动撤防"
            saved = self.store.save(mon, flush_immediately=True)
            self._emit_ui({"type": "monitor_updated", "action": "cancelled", "monitor": saved})
            closed += 1
        key = f"chat:{chat_id}"
        self._debounce_buf.pop(key, None)
        self._busy_inbox.pop(key, None)
        return closed

    def notify_target_idle(self, target_key: str) -> None:
        """Called from worker thread when a member or chat finishes a turn to flush busy inbox."""
        if not self._busy_inbox.get(target_key):
            return
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(lambda: asyncio.create_task(self.flush_deliveries(force_target=target_key)))

    # --- Scheduling & Adaptive Interval ---
    def _compute_next_interval(self, mon: dict[str, Any], *, confirming: bool = False) -> int:
        sched = mon["schedule"]
        if confirming:
            return int(sched.get("confirm_interval_sec") or 15)
        if sched.get("mode") == "fixed":
            return int(sched.get("steady_interval_sec") or 60)
        created = parse_iso(mon.get("created_at"))
        age = (now_dt() - created).total_seconds() if created else 0.0
        warmup = int(sched.get("warmup_sec") or 120)
        init_iv = int(sched.get("initial_interval_sec") or 30)
        steady_iv = int(sched.get("steady_interval_sec") or 180)
        max_iv = int(sched.get("max_interval_sec") or 300)
        if age < warmup:
            return init_iv
        if age < warmup * 4:
            return steady_iv
        return max_iv

    async def probe_now(self, monitor_id: str) -> dict[str, Any]:
        """Trigger an immediate out-of-band probe for one monitor."""
        mon = self.store.get(monitor_id)
        outcomes = await execute_probe_batch(
            [mon],
            ssh_pool=self.ssh_pool,
            inspect_room_health=self._inspect_room_health,
            manual=True,
        )
        outcome = outcomes.get(monitor_id)
        if outcome is not None:
            await self._apply_outcome(mon, outcome, manual=True)
        await self.flush_deliveries(force_all=True)
        return self.store.get(monitor_id)

    async def run_tick(self) -> dict[str, int]:
        """Execute one scheduler tick (also directly callable from unit tests)."""
        now = now_dt()
        due: list[dict[str, Any]] = []
        expired_count = 0
        for mon in self.store.list(status="active"):
            exp = parse_iso(mon.get("expires_at"))
            if exp and now >= exp:
                mon["status"] = "expired"
                mon["runtime"]["last_reason"] = "已达到 TTL 时限，自动撤防"
                saved = self.store.save(mon, flush_immediately=True)
                self._emit_ui({"type": "monitor_updated", "action": "expired", "monitor": saved})
                expired_count += 1
                continue
            nxt = parse_iso(mon["runtime"].get("next_check_at"))
            if nxt is None or now >= nxt:
                due.append(mon)

        probed = 0
        if due:
            outcomes = await execute_probe_batch(
                due,
                ssh_pool=self.ssh_pool,
                inspect_room_health=self._inspect_room_health,
            )
            for mon in due:
                out = outcomes.get(mon["id"])
                if out is not None:
                    await self._apply_outcome(mon, out, manual=False)
                    probed += 1

        delivered = await self.flush_deliveries()
        self.store.flush(force=False)
        return {"probed": probed, "expired": expired_count, "delivered": delivered}

    async def _scheduler_loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            try:
                await self.run_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never allow a single probe bug to kill the background monitor loop
                pass
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_interval_sec)
            except asyncio.TimeoutError:
                continue

    # --- Edge-Trigger Evaluation & Delivery ---
    async def _apply_outcome(self, mon: dict[str, Any], outcome: ProbeOutcome, *, manual: bool) -> None:
        now = now_dt()
        iso = now.isoformat(timespec="seconds")
        rt = mon["runtime"]
        pol = mon["policy"]
        probe = mon["probe"]
        prev_phase = str(rt.get("phase") or "init")

        rt["checks_count"] = int(rt.get("checks_count") or 0) + 1
        rt["last_checked_at"] = iso
        rt["last_reason"] = outcome.reason
        rt["last_digest"] = outcome.digest
        rt["last_metrics"] = outcome.metrics
        if outcome.log_inode is not None:
            rt["log_inode"] = outcome.log_inode
        if outcome.log_offset is not None:
            rt["log_offset"] = outcome.log_offset
        if outcome.had_activity:
            rt["last_activity_at"] = iso

        # Transient glitch confirmation: stalled / probe_error / http error confirms once after 15s
        needs_confirm = (
            not manual
            and outcome.state in {"stalled", "probe_error"}
            or (not manual and probe["kind"] == "http" and outcome.state == "error")
        )
        if needs_confirm and rt.get("pending_confirm") != outcome.state:
            rt["pending_confirm"] = outcome.state
            rt["next_check_at"] = (now + timedelta(seconds=self._compute_next_interval(mon, confirming=True))).isoformat(
                timespec="seconds"
            )
            saved = self.store.save(mon, flush_immediately=False)
            self._emit_ui({"type": "monitor_updated", "action": "confirming", "monitor": saved})
            return

        rt["pending_confirm"] = None

        if outcome.state == "probe_error":
            rt["consecutive_probe_errors"] = int(rt.get("consecutive_probe_errors") or 0) + 1
        else:
            rt["consecutive_probe_errors"] = 0

        # Edge-trigger decision
        state_changed = outcome.state != prev_phase
        trigger_kind: str | None = None
        if outcome.state == "done":
            if prev_phase != "done" or probe["kind"] == "timer":
                trigger_kind = "done"
        elif outcome.state == "error":
            if state_changed or self._cooldown_elapsed(mon, outcome.alert_key):
                trigger_kind = "error"
        elif outcome.state == "stalled":
            if state_changed or self._cooldown_elapsed(mon, outcome.alert_key):
                trigger_kind = "stall"
        elif outcome.state == "probe_error":
            if rt["consecutive_probe_errors"] >= 3 and self._cooldown_elapsed(mon, outcome.alert_key):
                trigger_kind = "error"
        elif outcome.state == "running" and prev_phase in {"error", "stalled", "probe_error"}:
            # Recovery banner (zero-token)
            trigger_kind = "recovered"

        if state_changed:
            rt["phase"] = outcome.state
            rt["last_state_change_at"] = iso
            rt.setdefault("recent_events", []).append(
                {"ts": iso, "from": prev_phase, "to": outcome.state, "reason": outcome.reason}
            )

        # Compute next schedule or auto-disarm
        if trigger_kind == "done" and bool(pol.get("auto_disarm_on_done")):
            mon["status"] = "completed"
            rt["next_check_at"] = None
        elif probe["kind"] == "timer" and probe.get("repeat") and mon["status"] == "active":
            rt["next_check_at"] = (now + timedelta(seconds=int(probe["delay_sec"]))).isoformat(timespec="seconds")
        elif mon["status"] == "active":
            iv = self._compute_next_interval(mon, confirming=False)
            rt["next_check_at"] = (now + timedelta(seconds=iv)).isoformat(timespec="seconds")

        saved = self.store.save(mon, flush_immediately=bool(state_changed or trigger_kind))
        self._emit_ui({"type": "monitor_updated", "action": trigger_kind or "checked", "monitor": saved})

        if trigger_kind is not None:
            await self._handle_trigger(saved, outcome, trigger_kind)

    def _cooldown_elapsed(self, mon: dict[str, Any], alert_key: str | None) -> bool:
        rt = mon["runtime"]
        pol = mon["policy"]
        last_key = rt.get("last_alert_key")
        last_at = parse_iso(rt.get("last_alert_at"))
        if not last_at:
            return True
        if alert_key and last_key and alert_key != last_key:
            return True
        return (now_dt() - last_at).total_seconds() >= int(pol.get("cooldown_sec") or 600)

    async def _handle_trigger(self, mon: dict[str, Any], outcome: ProbeOutcome, trigger_kind: str) -> None:
        pol = mon["policy"]
        rt = mon["runtime"]
        target = mon["target"]
        iso = now_iso()

        rt["last_alert_key"] = outcome.alert_key or trigger_kind
        rt["last_alert_at"] = iso

        if trigger_kind == "recovered":
            action = "banner_only"
        elif trigger_kind == "done":
            action = str(pol.get("on_done") or "wake_agent")
        elif trigger_kind == "stall":
            action = str(pol.get("on_stall") or "wake_agent")
        else:
            action = str(pol.get("on_error") or "wake_agent")

        # Room pause guardrail: never break manual room pause with auto-wake
        room_id = target.get("room_id")
        room_paused = bool(room_id and self._is_room_paused and self._is_room_paused(str(room_id)))
        suppressed_note = ""
        if action == "wake_agent" and room_paused:
            action = "banner_only"
            suppressed_note = "（作战群已手动暂停，仅记录终态/横幅，未自动唤醒）"

        # Budget circuit breaker
        max_wakes = int(pol.get("max_wakes") or 5)
        wakes_used = int(rt.get("wakes_used") or 0)
        exhausted = False
        if action == "wake_agent" and wakes_used >= max_wakes:
            action = "banner_only"
            exhausted = True
            mon["status"] = "exhausted"
            rt["last_reason"] = f"已达最大唤醒预算（{max_wakes} 次），挂起等待人工介入"
            suppressed_note = f"（已达唤醒上限 {wakes_used}/{max_wakes}，已自动熔断挂起，请人工介入）"

        saved = self.store.save(mon, flush_immediately=True)

        # Always emit zero-token banner for rooms when banner_only or alert/done
        banner_kind = "watchdog_done" if trigger_kind in {"done", "recovered"} else "watchdog_alert"
        banner_text = (
            f"[监控:{saved['name']}] {outcome.reason}{suppressed_note}"
            + (f"\n{outcome.digest}" if outcome.digest else "")
        )
        dedupe_key = f"mon:{saved['id']}:{trigger_kind}:{outcome.alert_key or ''}:{rt.get('checks_count')}"

        if target.get("type") == "room" and self._post_room_event is not None:
            if action == "banner_only" or exhausted or room_paused:
                self._post_room_event(
                    str(room_id),
                    banner_kind,
                    clip_digest(banner_text),
                    dedupe_key,
                    {"monitor_id": saved["id"], "trigger_kind": trigger_kind, "exhausted": exhausted},
                )

        # Fire optional webhook asynchronously for key events (done / error / stall / exhausted)
        if trigger_kind in {"done", "error", "stall"} or exhausted:
            webhook_url = str(pol.get("webhook_url") or "").strip()
            if not webhook_url:
                gcfg = self.store.get_config()
                if gcfg.get("webhook_enabled", True):
                    webhook_url = str(gcfg.get("default_webhook_url") or "").strip()
            if webhook_url:
                asyncio.create_task(
                    self._send_webhook(
                        webhook_url,
                        title=f"FFa 监控 {trigger_kind.upper()} · {saved['name']}",
                        body=clip_digest(f"{outcome.reason}{suppressed_note}\n{outcome.digest}"),
                        meta={
                            "monitor_id": saved["id"],
                            "name": saved["name"],
                            "trigger": trigger_kind,
                            "status": saved["status"],
                            "target": target,
                        },
                    )
                )

        self._emit_ui(
            {
                "type": "monitor_triggered",
                "monitor": saved,
                "trigger_kind": trigger_kind,
                "action": action,
                "exhausted": exhausted,
            }
        )

        if action != "wake_agent":
            return

        # Queue into debounce buffer so adjacent events coalesce into one wake turn
        tkey = target_key_for_monitor(saved)
        debounce_sec = int(pol.get("debounce_sec") or 0)
        entry = {
            "monitor_id": saved["id"],
            "name": saved["name"],
            "probe_kind": saved["probe"]["kind"],
            "trigger_kind": trigger_kind,
            "reason": outcome.reason,
            "digest": outcome.digest,
            "task_id": target.get("task_id"),
            "target": copy.deepcopy(target),
            "ts": iso,
        }
        buf = self._debounce_buf.get(tkey)
        if buf is None:
            self._debounce_buf[tkey] = {"ready_at": time.monotonic() + debounce_sec, "items": [entry]}
        else:
            buf["items"].append(entry)

    async def flush_deliveries(self, *, force_all: bool = False, force_target: str | None = None) -> int:
        now_m = time.monotonic()
        ready_keys: list[str] = []
        for tkey, buf in list(self._debounce_buf.items()):
            if force_all or (force_target and tkey == force_target) or now_m >= float(buf.get("ready_at") or 0):
                ready_keys.append(tkey)
        for tkey in ready_keys:
            buf = self._debounce_buf.pop(tkey, None)
            if buf and buf.get("items"):
                self._busy_inbox[tkey].extend(buf["items"])

        delivered = 0
        for tkey in list(self._busy_inbox.keys()):
            if force_target and tkey != force_target:
                continue
            items = self._busy_inbox.get(tkey)
            if not items:
                self._busy_inbox.pop(tkey, None)
                continue
            sample_target = items[0]["target"]
            ttype = sample_target.get("type")
            if ttype == "room":
                rid = str(sample_target.get("room_id") or "")
                mem = sample_target.get("member")
                if self._is_room_paused and self._is_room_paused(rid):
                    # Room got paused during debounce window -> downgrade to banner
                    self._busy_inbox.pop(tkey, None)
                    if self._post_room_event is not None:
                        self._post_room_event(
                            rid,
                            "watchdog_alert",
                            clip_digest(self._format_wake_message(items) + "\n（作战群已暂停，未自动唤醒）"),
                            None,
                            {"monitor_ids": [x["monitor_id"] for x in items]},
                        )
                    continue
                if self._is_room_member_busy and self._is_room_member_busy(rid, mem):
                    continue
                self._busy_inbox.pop(tkey, None)
                if self._wake_room_member is not None:
                    msg = self._format_wake_message(items)
                    self._increment_wakes(items)
                    self._wake_room_member(rid, mem, msg, {"items": items})
                    delivered += 1
            elif ttype == "chat":
                cid = str(sample_target.get("chat_id") or "")
                if self._is_chat_busy and self._is_chat_busy(cid):
                    continue
                self._busy_inbox.pop(tkey, None)
                if self._wake_chat is not None:
                    msg = self._format_wake_message(items)
                    self._increment_wakes(items)
                    self._wake_chat(cid, msg, {"items": items})
                    delivered += 1
        return delivered

    def _increment_wakes(self, items: list[dict[str, Any]]) -> None:
        iso = now_iso()
        seen: set[str] = set()
        for it in items:
            mid = str(it["monitor_id"])
            if mid in seen:
                continue
            seen.add(mid)
            try:
                mon = self.store.get(mid)
            except MonitorNotFoundError:
                continue
            mon["runtime"]["wakes_used"] = int(mon["runtime"].get("wakes_used") or 0) + 1
            mon["runtime"]["last_wake_at"] = iso
            saved = self.store.save(mon, flush_immediately=True)
            self._emit_ui({"type": "monitor_updated", "action": "woke", "monitor": saved})

    def _format_wake_message(self, items: list[dict[str, Any]]) -> str:
        if len(items) == 1:
            it = items[0]
            header = f"[监控触发 · {it['name']} · {it['trigger_kind']}]"
            body = f"触发原因：{it['reason']}"
            if it.get("digest"):
                body += f"\n\n{it['digest']}"
            return clip_digest(f"{header}\n{body}\n\n请核验最新状态并继续推进后续步骤（无需重复轮询）。")
        lines = [f"[监控聚合触发 · 共 {len(items)} 项事件]"]
        for i, it in enumerate(items, 1):
            lines.append(f"{i}. **{it['name']}**（`{it['trigger_kind']}`）：{it['reason']}")
            if it.get("digest"):
                first_two = " / ".join(ln.strip() for ln in str(it["digest"]).splitlines()[:3] if ln.strip())
                lines.append(f"   摘要：{first_two[:260]}")
        lines.append("\n请统一核验以上事件并推进后续步骤。")
        return clip_digest("\n".join(lines))

    async def _send_webhook(self, url: str, *, title: str, body: str, meta: dict[str, Any]) -> bool:
        payload = format_webhook_payload(url, title=title, body=body, meta=meta)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
                async with session.post(url, json=payload) as resp:
                    return 200 <= resp.status < 300
        except Exception:
            return False
