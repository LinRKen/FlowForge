"""Data models, validation, permission checks, and digest clipping for FFa Monitors."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

VALID_PROBE_KINDS = ("process_log", "artifact", "http", "room_watchdog", "timer", "command")
VALID_STATUSES = ("active", "paused", "completed", "exhausted", "expired", "cancelled", "error")
ACTIVE_LIKE_STATUSES = ("active", "paused")
TERMINAL_STATUSES = ("completed", "exhausted", "expired", "cancelled", "error")
VALID_ACTIONS = ("wake_agent", "banner_only", "silent")
VALID_TARGET_TYPES = ("room", "chat", "build")

DEFAULT_INITIAL_INTERVAL_SEC = 30
DEFAULT_WARMUP_SEC = 120
DEFAULT_STEADY_INTERVAL_SEC = 180
DEFAULT_MAX_INTERVAL_SEC = 300
DEFAULT_CONFIRM_INTERVAL_SEC = 15
MIN_INTERVAL_SEC = 10
MAX_INTERVAL_SEC = 3600

DEFAULT_DEBOUNCE_SEC = 12
MAX_DEBOUNCE_SEC = 60
DEFAULT_COOLDOWN_SEC = 600
MIN_COOLDOWN_SEC = 10
DEFAULT_MAX_WAKES = 5
HARD_MAX_WAKES = 20
DEFAULT_TTL_SEC = 12 * 3600
HARD_MAX_TTL_SEC = 72 * 3600

DEFAULT_COMMAND_TIMEOUT_SEC = 15
HARD_MAX_COMMAND_TIMEOUT_SEC = 15
DEFAULT_HTTP_TIMEOUT_SEC = 10
HARD_MAX_HTTP_TIMEOUT_SEC = 15

MAX_ACTIVE_PER_TARGET = 10
MAX_ACTIVE_GLOBAL = 30
MAX_DIGEST_LINES = 25
MAX_DIGEST_BYTES = 1536
MAX_LOG_READ_BYTES = 65536
MAX_RECENT_EVENTS = 20

DEFAULT_DONE_REGEX = r"(VRAM_PROBE_DONE|ALL DONE|Pipeline completed|Training completed|Evaluation completed|Eval completed)"
DEFAULT_ERROR_REGEX = r"(CUDA out of memory|torch\.(?:cuda\.)?OutOfMemoryError|OutOfMemoryError|Traceback \(most recent call last\):|RuntimeError:\s*CUDA|NCCL error|\bKilled\b)"


class MonitorError(Exception):
    """Base error for monitor operations."""


class MonitorValidationError(MonitorError, ValueError):
    """Invalid monitor specification or parameters."""


class MonitorPermissionError(MonitorError, PermissionError):
    """Caller is not allowed to create/modify/cancel the requested monitor."""


class MonitorNotFoundError(MonitorError, KeyError):
    """Monitor ID does not exist."""


class MonitorConflictError(MonitorError):
    """Monitor limit reached or invalid state transition."""


@dataclass(frozen=True)
class MonitorActor:
    """Caller identity for enforcing monitor ownership & anti-privilege-escalation checks."""

    source: str = "user"  # "user" (Web UI/admin) or "agent" (CLI/ffa-dispatch)
    room_id: str | None = None
    chat_id: str | None = None
    member: str | None = None
    role: str | None = None  # "lead" | "co_lead" | "owner" | None

    @classmethod
    def from_headers_or_dict(cls, raw: dict[str, Any] | None) -> "MonitorActor":
        if not isinstance(raw, dict):
            return cls(source="user")
        src = str(raw.get("source") or "").strip().lower()
        room_id = str(raw.get("room_id") or "").strip() or None
        chat_id = str(raw.get("chat_id") or "").strip() or None
        member = str(raw.get("member") or "").strip() or None
        role = str(raw.get("role") or "").strip().lower() or None
        if not src:
            src = "agent" if (room_id or chat_id or member or role) else "user"
        return cls(source=src, room_id=room_id, chat_id=chat_id, member=member, role=role)


def now_dt() -> datetime:
    return datetime.now().astimezone()


def now_iso() -> str:
    return now_dt().isoformat(timespec="seconds")


def parse_iso(val: str | None) -> datetime | None:
    if not val or not isinstance(val, str):
        return None
    try:
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt
    except ValueError:
        return None


def make_monitor_id() -> str:
    stamp = now_dt().strftime("%Y%m%d-%H%M%S")
    return f"mon-{stamp}-{uuid.uuid4().hex[:6]}"


def clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, iv))


def clip_digest(text: str, *, max_lines: int = MAX_DIGEST_LINES, max_bytes: int = MAX_DIGEST_BYTES) -> str:
    """Hard-clip any probe output so oversized logs can never enter LLM context."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return ""
    lines = raw.splitlines()
    clipped = False
    if len(lines) > max_lines:
        # Keep head 6 lines + tail lines so both header & latest lines survive
        head_n = min(6, max_lines // 3)
        tail_n = max_lines - head_n - 1
        lines = lines[:head_n] + [f"... ({len(lines) - head_n - tail_n} lines omitted) ..."] + lines[-tail_n:]
        clipped = True
    joined = "\n".join(lines)
    encoded = joined.encode("utf-8")
    if len(encoded) > max_bytes:
        suffix = "\n... (truncated)"
        budget = max(64, max_bytes - len(suffix.encode("utf-8")))
        joined = encoded[:budget].decode("utf-8", errors="ignore").rstrip() + suffix
        clipped = True
    return joined


def _validate_regex(pattern: str | None, field: str) -> str | None:
    if pattern is None:
        return None
    s = str(pattern).strip()
    if not s:
        return None
    if len(s) > 500:
        raise MonitorValidationError(f"{field} 长度不能超过 500 字符")
    try:
        re.compile(s)
    except re.error as exc:
        raise MonitorValidationError(f"{field} 正则非法：{exc}") from exc
    return s


def target_key_for_monitor(mon: dict[str, Any]) -> str:
    target = mon.get("target") if isinstance(mon.get("target"), dict) else {}
    ttype = str(target.get("type") or "")
    if ttype == "room":
        return f"room:{target.get('room_id') or ''}:{target.get('member') or ''}"
    if ttype == "build":
        return f"build:{target.get('build_target') or target.get('chat_id') or ''}"
    return f"chat:{target.get('chat_id') or ''}"


def target_scope_key(mon: dict[str, Any]) -> str:
    target = mon.get("target") if isinstance(mon.get("target"), dict) else {}
    ttype = str(target.get("type") or "")
    if ttype == "room":
        return f"room:{target.get('room_id') or ''}"
    if ttype == "build":
        return f"build:{target.get('build_target') or target.get('chat_id') or ''}"
    return f"chat:{target.get('chat_id') or ''}"


def check_actor_permission(
    actor: MonitorActor,
    target: dict[str, Any],
    *,
    room_members: set[str] | None = None,
) -> None:
    """Enforce strict scope ownership when an agent creates or mutates a monitor."""
    if actor.source != "agent":
        return
    ttype = str(target.get("type") or "")
    if actor.room_id:
        if ttype != "room" or str(target.get("room_id") or "") != actor.room_id:
            raise MonitorPermissionError("禁止跨作战群或跨会话操作监控")
        target_member = str(target.get("member") or "").strip()
        role = (actor.role or "owner").lower()
        if role == "owner":
            if actor.member and target_member and target_member != actor.member:
                raise MonitorPermissionError(
                    f"Owner（{actor.member}）仅允许为自己创建或管理监控，不能指定唤醒 {target_member}"
                )
        elif role in {"lead", "co_lead"}:
            if room_members is not None and target_member and target_member not in room_members:
                raise MonitorPermissionError(f"目标成员 {target_member} 不属于当前作战群")
        else:
            if actor.member and target_member and target_member != actor.member:
                raise MonitorPermissionError("无权操作其他成员的监控")
    elif actor.chat_id:
        if ttype != "chat" or str(target.get("chat_id") or "") != actor.chat_id:
            raise MonitorPermissionError("单聊/项目线程仅允许操作本会话的监控，禁止越权跨会话")
    else:
        raise MonitorPermissionError("Agent 调用缺少上下文标识（FFA_ROOM_ID 或 FFA_CHAT_ID）")


def _normalize_probe(raw: dict[str, Any], *, target: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise MonitorValidationError("缺少 probe 配置")
    kind = str(raw.get("kind") or raw.get("type") or "").strip().lower()
    if kind not in VALID_PROBE_KINDS:
        raise MonitorValidationError(f"不支持的探针类型：{kind}（可选：{', '.join(VALID_PROBE_KINDS)}）")

    host = str(raw.get("host") or raw.get("server") or "").strip() or None
    if host and not re.fullmatch(r"[A-Za-z0-9._:@-]+", host):
        raise MonitorValidationError(f"非法主机名：{host}")

    if kind == "process_log":
        pid_raw = raw.get("pid")
        pid: int | None = None
        if pid_raw is not None and str(pid_raw).strip() != "":
            try:
                pid = int(pid_raw)
                if pid <= 0:
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise MonitorValidationError("process_log 的 pid 必须为正整数") from exc
        log_path = str(raw.get("log_path") or "").strip() or None
        if pid is None and not log_path:
            raise MonitorValidationError("process_log 探针至少需要提供 pid 或 log_path 之一")
        gpus_raw = raw.get("gpus")
        gpus: list[int] = []
        if isinstance(gpus_raw, list):
            for g in gpus_raw:
                try:
                    gi = int(g)
                    if 0 <= gi <= 64 and gi not in gpus:
                        gpus.append(gi)
                except (TypeError, ValueError):
                    pass
        elif isinstance(gpus_raw, str) and gpus_raw.strip():
            for part in gpus_raw.split(","):
                part = part.strip()
                if part.isdigit():
                    gi = int(part)
                    if 0 <= gi <= 64 and gi not in gpus:
                        gpus.append(gi)
        done_regex = _validate_regex(
            raw.get("done_regex") if "done_regex" in raw else DEFAULT_DONE_REGEX,
            "done_regex",
        )
        error_regex = _validate_regex(
            raw.get("error_regex") if "error_regex" in raw else DEFAULT_ERROR_REGEX,
            "error_regex",
        )
        stall_sec = clamp_int(raw.get("stall_sec"), 900, 0, 86400)
        return {
            "kind": "process_log",
            "host": host,
            "pid": pid,
            "log_path": log_path,
            "gpus": gpus,
            "done_regex": done_regex,
            "error_regex": error_regex,
            "stall_sec": stall_sec,
        }

    if kind == "artifact":
        path = str(raw.get("path") or "").strip() or None
        directory = str(raw.get("dir") or raw.get("directory") or "").strip() or None
        glob_pat = str(raw.get("glob") or "").strip() or None
        if not path and not directory:
            raise MonitorValidationError("artifact 探针需要提供 path 或 dir")
        min_count = clamp_int(raw.get("min_count"), 1, 1, 10000)
        min_bytes = clamp_int(raw.get("min_bytes"), 1, 0, 10**12)
        stable_sec = clamp_int(raw.get("stable_sec"), 0, 0, 3600)
        return {
            "kind": "artifact",
            "host": host,
            "path": path,
            "dir": directory,
            "glob": glob_pat or ("*" if directory else None),
            "min_count": min_count,
            "min_bytes": min_bytes,
            "stable_sec": stable_sec,
        }

    if kind == "http":
        url = str(raw.get("url") or "").strip()
        if not url or not (url.startswith("http://") or url.startswith("https://")):
            raise MonitorValidationError("http 探针需要合法的 http:// 或 https:// URL")
        method = str(raw.get("method") or "GET").strip().upper()
        if method not in {"GET", "HEAD"}:
            raise MonitorValidationError("http 探针仅允许只读 GET 或 HEAD 方法")
        exp_raw = raw.get("expect_status")
        expect_status: list[int] = [200]
        if isinstance(exp_raw, list) and exp_raw:
            parsed = [int(x) for x in exp_raw if str(x).isdigit()]
            if parsed:
                expect_status = parsed
        elif isinstance(exp_raw, int):
            expect_status = [exp_raw]
        expect_text = str(raw.get("expect_text") or "").strip() or None
        forbid_text = str(raw.get("forbid_text") or "").strip() or None
        timeout_sec = clamp_int(raw.get("timeout_sec"), DEFAULT_HTTP_TIMEOUT_SEC, 2, HARD_MAX_HTTP_TIMEOUT_SEC)
        return {
            "kind": "http",
            "url": url,
            "method": method,
            "expect_status": expect_status,
            "expect_text": expect_text,
            "forbid_text": forbid_text,
            "timeout_sec": timeout_sec,
        }

    if kind == "room_watchdog":
        watch_room_id = str(raw.get("room_id") or target.get("room_id") or "").strip()
        if not watch_room_id:
            raise MonitorValidationError("room_watchdog 探针需要指定 room_id")
        member_stall_sec = clamp_int(raw.get("member_stall_sec"), 600, 60, 7200)
        waiting_user_sec = clamp_int(raw.get("waiting_user_sec"), 1800, 120, 86400)
        return {
            "kind": "room_watchdog",
            "room_id": watch_room_id,
            "member_stall_sec": member_stall_sec,
            "waiting_user_sec": waiting_user_sec,
        }

    if kind == "timer":
        delay_sec = clamp_int(raw.get("delay_sec"), 300, MIN_INTERVAL_SEC, HARD_MAX_TTL_SEC)
        repeat = bool(raw.get("repeat", False))
        prompt = str(raw.get("prompt") or "").strip()[:800] or None
        return {
            "kind": "timer",
            "delay_sec": delay_sec,
            "repeat": repeat,
            "prompt": prompt,
        }

    # kind == "command"
    command = str(raw.get("command") or raw.get("cmd") or "").strip()
    if not command:
        raise MonitorValidationError("command 探针必须提供 command 字符串")
    if len(command) > 2000:
        raise MonitorValidationError("command 探针长度不能超过 2000 字符")
    cwd = str(raw.get("cwd") or "").strip() or None
    timeout_sec = clamp_int(raw.get("timeout_sec"), DEFAULT_COMMAND_TIMEOUT_SEC, 2, HARD_MAX_COMMAND_TIMEOUT_SEC)
    return {
        "kind": "command",
        "host": host,
        "command": command,
        "cwd": cwd,
        "timeout_sec": timeout_sec,
    }


def normalize_monitor_create(
    payload: dict[str, Any],
    *,
    actor: MonitorActor | None = None,
    default_member: str | None = None,
    room_members: set[str] | None = None,
) -> dict[str, Any]:
    """Validate and construct a canonical Monitor record ready to persist."""
    if not isinstance(payload, dict):
        raise MonitorValidationError("请求体必须为 JSON 对象")
    eff_actor = actor or MonitorActor(source="user")

    raw_target = payload.get("target") if isinstance(payload.get("target"), dict) else {}
    ttype = str(raw_target.get("type") or "").strip().lower()
    room_id = str(raw_target.get("room_id") or payload.get("room_id") or eff_actor.room_id or "").strip() or None
    chat_id = str(raw_target.get("chat_id") or payload.get("chat_id") or eff_actor.chat_id or "").strip() or None
    if not ttype:
        ttype = "room" if room_id else ("chat" if chat_id else "")
    if ttype not in VALID_TARGET_TYPES:
        raise MonitorValidationError("target.type 必须为 room 或 chat（或提供 room_id / chat_id）")

    if ttype == "room":
        if not room_id:
            raise MonitorValidationError("room 类型监控必须提供 target.room_id")
        member = (
            str(raw_target.get("member") or payload.get("member") or "").strip()
            or eff_actor.member
            or default_member
            or None
        )
        target = {
            "type": "room",
            "room_id": room_id,
            "chat_id": None,
            "member": member,
            "task_id": str(raw_target.get("task_id") or payload.get("task_id") or "").strip() or None,
            "created_by": eff_actor.member or eff_actor.source,
            "created_role": eff_actor.role or ("user" if eff_actor.source == "user" else "agent"),
        }
    elif ttype == "build":
        build_target = str(raw_target.get("build_target") or payload.get("build_target") or chat_id or "").strip()
        if not build_target:
            raise MonitorValidationError("build 类型监控必须提供 target.build_target（如 group/project/thread）")
        target = {
            "type": "build",
            "room_id": None,
            "chat_id": chat_id or build_target,
            "build_target": build_target,
            "member": str(raw_target.get("member") or "").strip() or None,
            "task_id": str(raw_target.get("task_id") or payload.get("task_id") or "").strip() or None,
            "created_by": eff_actor.member or eff_actor.source,
            "created_role": eff_actor.role or ("user" if eff_actor.source == "user" else "agent"),
        }
    else:
        if not chat_id:
            raise MonitorValidationError("chat 类型监控必须提供 target.chat_id")
        target = {
            "type": "chat",
            "room_id": None,
            "chat_id": chat_id,
            "member": None,
            "task_id": str(raw_target.get("task_id") or payload.get("task_id") or "").strip() or None,
            "created_by": eff_actor.member or eff_actor.source,
            "created_role": eff_actor.role or ("user" if eff_actor.source == "user" else "agent"),
        }

    check_actor_permission(eff_actor, target, room_members=room_members)

    raw_probe = payload.get("probe") if isinstance(payload.get("probe"), dict) else {}
    probe = _normalize_probe(raw_probe, target=target)

    raw_sched = payload.get("schedule") if isinstance(payload.get("schedule"), dict) else {}
    if probe["kind"] == "timer":
        delay = int(probe["delay_sec"])
        sched = {
            "mode": "fixed",
            "initial_interval_sec": delay,
            "warmup_sec": 0,
            "steady_interval_sec": delay,
            "max_interval_sec": delay,
            "confirm_interval_sec": DEFAULT_CONFIRM_INTERVAL_SEC,
        }
    else:
        mode = str(raw_sched.get("mode") or "adaptive").strip().lower()
        if mode not in {"adaptive", "fixed"}:
            mode = "adaptive"
        fixed_iv = raw_sched.get("interval_sec")
        if mode == "fixed" and fixed_iv is not None:
            iv = clamp_int(fixed_iv, 60, MIN_INTERVAL_SEC, MAX_INTERVAL_SEC)
            sched = {
                "mode": "fixed",
                "initial_interval_sec": iv,
                "warmup_sec": 0,
                "steady_interval_sec": iv,
                "max_interval_sec": iv,
                "confirm_interval_sec": clamp_int(
                    raw_sched.get("confirm_interval_sec"), DEFAULT_CONFIRM_INTERVAL_SEC, 5, 120
                ),
            }
        else:
            init_iv = clamp_int(
                raw_sched.get("initial_interval_sec"),
                DEFAULT_INITIAL_INTERVAL_SEC,
                MIN_INTERVAL_SEC,
                MAX_INTERVAL_SEC,
            )
            steady_iv = clamp_int(
                raw_sched.get("steady_interval_sec"),
                max(init_iv, DEFAULT_STEADY_INTERVAL_SEC),
                init_iv,
                MAX_INTERVAL_SEC,
            )
            max_iv = clamp_int(
                raw_sched.get("max_interval_sec"),
                max(steady_iv, DEFAULT_MAX_INTERVAL_SEC),
                steady_iv,
                MAX_INTERVAL_SEC,
            )
            sched = {
                "mode": "adaptive",
                "initial_interval_sec": init_iv,
                "warmup_sec": clamp_int(raw_sched.get("warmup_sec"), DEFAULT_WARMUP_SEC, 0, 3600),
                "steady_interval_sec": steady_iv,
                "max_interval_sec": max_iv,
                "confirm_interval_sec": clamp_int(
                    raw_sched.get("confirm_interval_sec"), DEFAULT_CONFIRM_INTERVAL_SEC, 5, 120
                ),
            }

    raw_pol = payload.get("policy") if isinstance(payload.get("policy"), dict) else {}

    def _act(k: str, default: str) -> str:
        v = str(raw_pol.get(k) or default).strip().lower()
        return v if v in VALID_ACTIONS else default

    default_max_wakes = 1 if (probe["kind"] == "timer" and not probe.get("repeat")) else DEFAULT_MAX_WAKES
    default_auto_disarm = probe["kind"] in {"process_log", "artifact", "timer", "command"} and not (
        probe["kind"] == "timer" and probe.get("repeat")
    )
    webhook_url = str(raw_pol.get("webhook_url") or "").strip() or None
    if webhook_url and not (webhook_url.startswith("http://") or webhook_url.startswith("https://")):
        raise MonitorValidationError("webhook_url 必须以 http:// 或 https:// 开头")

    ttl_sec = clamp_int(raw_pol.get("ttl_sec"), DEFAULT_TTL_SEC, 60, HARD_MAX_TTL_SEC)
    created_dt = now_dt()
    expires_dt = created_dt + timedelta(seconds=ttl_sec)
    if probe["kind"] == "timer":
        first_check_dt = created_dt + timedelta(seconds=int(probe["delay_sec"]))
    else:
        # First probe happens quickly (5s) so initial baseline / inode / PID is captured promptly
        first_check_dt = created_dt + timedelta(seconds=5)

    name = str(payload.get("name") or "").strip()[:120]
    if not name:
        host_tag = f"@{probe['host']}" if probe.get("host") else ""
        name = f"{probe['kind']}{host_tag}"
        if probe["kind"] == "process_log" and probe.get("pid"):
            name = f"PID {probe['pid']}{host_tag}"
        elif probe["kind"] == "http":
            name = f"HTTP {probe['url'][:48]}"
        elif probe["kind"] == "room_watchdog":
            name = f"群巡检 {probe['room_id'][-6:]}"
        elif probe["kind"] == "timer":
            name = f"定时 {probe['delay_sec']}s"

    note = str(payload.get("note") or payload.get("message") or "").strip()[:600] or None

    policy = {
        "on_done": _act("on_done", "wake_agent"),
        "on_error": _act("on_error", "wake_agent"),
        "on_stall": _act("on_stall", "wake_agent"),
        "on_heartbeat": _act("on_heartbeat", "silent"),
        "debounce_sec": clamp_int(raw_pol.get("debounce_sec"), DEFAULT_DEBOUNCE_SEC, 0, MAX_DEBOUNCE_SEC),
        "cooldown_sec": clamp_int(raw_pol.get("cooldown_sec"), DEFAULT_COOLDOWN_SEC, MIN_COOLDOWN_SEC, 86400),
        "max_wakes": clamp_int(raw_pol.get("max_wakes"), default_max_wakes, 1, HARD_MAX_WAKES),
        "ttl_sec": ttl_sec,
        "auto_disarm_on_done": bool(raw_pol.get("auto_disarm_on_done", default_auto_disarm)),
        "webhook_url": webhook_url,
    }

    return {
        "id": make_monitor_id(),
        "name": name,
        "note": note,
        "status": "active",
        "created_at": created_dt.isoformat(timespec="seconds"),
        "updated_at": created_dt.isoformat(timespec="seconds"),
        "expires_at": expires_dt.isoformat(timespec="seconds"),
        "target": target,
        "probe": probe,
        "schedule": sched,
        "policy": policy,
        "runtime": {
            "phase": "init",
            "wakes_used": 0,
            "checks_count": 0,
            "consecutive_probe_errors": 0,
            "pending_confirm": None,
            "log_inode": None,
            "log_offset": 0,
            "last_activity_at": created_dt.isoformat(timespec="seconds"),
            "last_checked_at": None,
            "next_check_at": first_check_dt.isoformat(timespec="seconds"),
            "last_state_change_at": created_dt.isoformat(timespec="seconds"),
            "last_wake_at": None,
            "last_alert_key": None,
            "last_alert_at": None,
            "last_reason": "已创建，等待首次探测",
            "last_digest": "",
            "last_metrics": {},
            "recent_events": [],
        },
    }
