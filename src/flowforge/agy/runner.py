"""Execute a single prompt turn via headless Antigravity CLI (agy -p --output-format stream-json)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from flowforge.agy.ids import validate_conversation_id
from flowforge.agy.log import EventLog
from flowforge.config import ALLOWED_AGY_MODES, parse_duration_seconds
from flowforge.defaults import DEFAULT_AGY_EXECUTABLE, DEFAULT_LOG_DIR, LOG_TIMEZONE

SOFT_DENY_STDERR_MARKERS = (
    "auto-denied",
    "permission that headless mode cannot prompt for",
)
INTERRUPTED_STATUSES = frozenset({"INTERRUPTED", "CANCELED", "WAITING", "RUNNING"})
INTERRUPTED_FINISH_REASONS = frozenset({"interrupted", "canceled"})
INTERRUPTED_ERRORS = frozenset({"interrupted", "context canceled"})


@dataclass(frozen=True)
class AgyTurnResult:
    """Structured outcome of a single headless agy -p invocation."""

    invocation_id: str
    conversation_id: str | None
    cwd: str
    command: tuple[str, ...]
    returncode: int | None
    result_status: str | None
    finished_reason: str | None
    response_text: str
    error: str | None
    observed_step_indices: tuple[int, ...]
    user_step_indices: tuple[int, ...]
    tool_errors: tuple[dict[str, Any], ...]
    permission_denied_detected: bool
    permission_denials: tuple[dict[str, Any], ...]
    outcome: str
    log_path: Path | None
    stderr_text: str
    usage: dict[str, Any] | None
    duration_seconds: float | None
    started_at: str
    completed_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "invocation_id": self.invocation_id,
            "conversation_id": self.conversation_id,
            "cwd": self.cwd,
            "command": list(self.command),
            "returncode": self.returncode,
            "result_status": self.result_status,
            "finished_reason": self.finished_reason,
            "response_text": self.response_text,
            "error": self.error,
            "observed_step_indices": list(self.observed_step_indices),
            "user_step_indices": list(self.user_step_indices),
            "tool_errors": list(self.tool_errors),
            "permission_denied_detected": self.permission_denied_detected,
            "permission_denials": list(self.permission_denials),
            "outcome": self.outcome,
            "log_path": str(self.log_path) if self.log_path is not None else None,
            "stderr_text": self.stderr_text,
            "usage": self.usage,
            "duration_seconds": self.duration_seconds,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }


def resolve_agy_executable(executable: str = DEFAULT_AGY_EXECUTABLE) -> str:
    """Resolve agy executable path, checking ~/.local/bin/agy for non-login shells."""
    if not isinstance(executable, str) or not executable.strip():
        raise ValueError("agy executable must be a non-empty string")
    raw = executable.strip()
    if "/" in raw or os.sep in raw:
        return str(Path(raw).expanduser())
    found = shutil.which(raw)
    if found is not None:
        return found
    if raw == "agy":
        fallback = Path.home() / ".local" / "bin" / "agy"
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return str(fallback)
    return raw


def _append_unique_int(target: list[int], value: Any) -> None:
    if isinstance(value, int) and not isinstance(value, bool) and value not in target:
        target.append(value)


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds:.1f}s"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h{minutes}m{secs}s"
    return f"{minutes}m{secs}s"


def _detect_stderr_denials(stderr_text: str) -> list[dict[str, Any]]:
    lowered = stderr_text.lower()
    if any(marker in lowered for marker in SOFT_DENY_STDERR_MARKERS):
        return [{"source": "stderr", "message": stderr_text.strip()}]
    return []


def run_prompt(
    prompt: str,
    *,
    conversation_id: str | None = None,
    cwd: Path | str | None = None,
    agy_executable: str = DEFAULT_AGY_EXECUTABLE,
    log_dir: Path = DEFAULT_LOG_DIR,
    timezone: ZoneInfo = LOG_TIMEZONE,
    mode: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    dangerously_skip_permissions: bool = False,
    disable_slash_commands: bool = False,
    no_server: bool = False,
    add_dirs: list[str] | None = None,
    command_wrapper: Callable[[list[str]], list[str]] | None = None,
    print_timeout: str | None = None,
    warn_after: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> AgyTurnResult:
    """Run one headless agy prompt turn without injecting any FlowForge markers."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 不能为空。")
    if conversation_id is not None:
        conversation_id = validate_conversation_id(conversation_id)
    if mode is not None and mode not in ALLOWED_AGY_MODES:
        allowed = ", ".join(sorted(ALLOWED_AGY_MODES))
        raise ValueError(f"mode 必须是 {allowed} 或 None，收到: {mode!r}")

    cwd_path = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd()
    if not cwd_path.is_dir():
        raise ValueError(f"工作目录不存在：{cwd_path}")

    exe = resolve_agy_executable(agy_executable)
    command_list = [exe, "-p", prompt, "--output-format", "stream-json"]
    if conversation_id is not None:
        command_list.extend(["--conversation", conversation_id])
    if mode is not None:
        command_list.extend(["--mode", mode])
    if model is not None:
        command_list.extend(["--model", model])
    if effort is not None:
        eff_clean = effort.strip().lower()
        model_lower = model.strip().lower() if model else ""
        model_has_suffix = bool(
            model_lower.endswith(("-low", "-medium", "-high", "-xhigh", "-max"))
        )
        model_is_orchestrator = "orchestrator" in model_lower
        if eff_clean and not model_has_suffix and not model_is_orchestrator:
            command_list.extend(["--effort", eff_clean])
    if print_timeout is not None:
        command_list.extend(["--print-timeout", print_timeout])
    if dangerously_skip_permissions:
        command_list.append("--dangerously-skip-permissions")
    if disable_slash_commands:
        command_list.append("--disable-slash-commands")
    if no_server:
        command_list.append("--no-server")
    for extra_dir in add_dirs or []:
        if extra_dir and str(extra_dir).strip():
            command_list.extend(["--add-dir", str(extra_dir).strip()])
    if command_wrapper is not None:
        command_list = list(command_wrapper(command_list))
    command = tuple(command_list)

    invocation_id = uuid4().hex
    started_dt = datetime.now(timezone)
    started_at = started_dt.isoformat(timespec="milliseconds")
    start_payload = {
        "conversation_id": conversation_id,
        "cwd": str(cwd_path),
        "command": list(command),
        "prompt": prompt,
    }

    event_log: EventLog | None = None
    log_path: Path | None = None
    if conversation_id is not None:
        event_log = EventLog(conversation_id, log_dir=log_dir, timezone=timezone)
        log_path = event_log.record(
            "invocation_start",
            start_payload,
            invocation_id=invocation_id,
            recorded_at=started_dt,
        )

    warn_seconds = parse_duration_seconds(warn_after) if warn_after is not None else None
    started_mono = time.monotonic()

    proc_env = os.environ.copy()
    try:
        from flowforge.runners.base import get_current_turn_env

        proc_env.update(get_current_turn_env())
    except Exception:
        pass

    proc = subprocess.Popen(
        command,
        cwd=str(cwd_path),
        env=proc_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    if on_process is not None:
        on_process(proc)
    assert proc.stdout is not None
    assert proc.stderr is not None

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        try:
            for chunk in iter(lambda: proc.stderr.read(4096), ""):
                stderr_chunks.append(chunk)
        except Exception:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    effective_conv_id = conversation_id
    observed_steps: list[int] = []
    user_steps: list[int] = []
    tool_errors: list[dict[str, Any]] = []
    result_payload: dict[str, Any] | None = None
    interrupted_by_signal = False
    pending_events: list[tuple[str, Any, datetime]] = []
    io_lock = threading.Lock()
    warn_stopped = False
    warn_timer: threading.Timer | None = None

    def _record_line(kind: str, payload: Any) -> None:
        nonlocal event_log, log_path
        now = datetime.now(timezone)
        with io_lock:
            if event_log is None:
                pending_events.append((kind, payload, now))
                return
            log_path = event_log.record(
                kind,
                payload,
                invocation_id=invocation_id,
                recorded_at=now,
            )

    def _on_warn() -> None:
        nonlocal warn_timer
        with io_lock:
            if warn_stopped or proc.poll() is not None:
                return
            elapsed = max(0.0, time.monotonic() - started_mono)
            conv_snap = effective_conv_id
        warn_ev = {
            "event": "timeout_warning",
            "conversation_id": conv_snap,
            "elapsed_seconds": round(elapsed, 2),
            "warn_after": warn_after,
            "message": f"本轮已运行 {_format_elapsed(elapsed)}（超过警告阈值 {warn_after}），进程仍在继续执行，未自动中断；如需人工干预请点击「停止 (SIGINT)」。",
        }
        _record_line("stream_event", warn_ev)
        if on_event is not None:
            on_event(warn_ev)
        if warn_seconds is not None:
            with io_lock:
                if not warn_stopped and proc.poll() is None:
                    t = threading.Timer(warn_seconds, _on_warn)
                    t.daemon = True
                    warn_timer = t
                    t.start()

    if warn_seconds is not None:
        initial_timer = threading.Timer(warn_seconds, _on_warn)
        initial_timer.daemon = True
        warn_timer = initial_timer
        initial_timer.start()

    def _process_stdout_line(raw_line: str) -> None:
        nonlocal effective_conv_id, event_log, log_path, result_payload
        stripped = raw_line.strip()
        if not stripped:
            return
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            _record_line("stream_invalid", {"raw": stripped})
            return
        if not isinstance(obj, dict):
            _record_line("stream_invalid", {"raw": stripped})
            return

        if obj.get("event") == "init":
            init_cid = obj.get("conversation_id")
            if isinstance(init_cid, str) and init_cid.strip():
                with io_lock:
                    if event_log is None:
                        effective_conv_id = validate_conversation_id(init_cid.strip())
                        event_log = EventLog(effective_conv_id, log_dir=log_dir, timezone=timezone)
                        start_payload_with_id = dict(start_payload)
                        start_payload_with_id["conversation_id"] = effective_conv_id
                        log_path = event_log.record(
                            "invocation_start",
                            start_payload_with_id,
                            invocation_id=invocation_id,
                            recorded_at=started_dt,
                        )
                        for p_kind, p_payload, p_ts in pending_events:
                            log_path = event_log.record(
                                p_kind,
                                p_payload,
                                invocation_id=invocation_id,
                                recorded_at=p_ts,
                            )
                        pending_events.clear()

        _record_line("stream_event", obj)
        if on_event is not None:
            on_event(obj)

        ev_type = obj.get("event")
        if ev_type == "step_update":
            su = obj.get("step_update")
            if isinstance(su, dict):
                step_idx = su.get("step_index")
                _append_unique_int(observed_steps, step_idx)
                if su.get("step_type") == "user_input":
                    _append_unique_int(user_steps, step_idx)
                elif su.get("step_type") == "tool" and su.get("state") == "DONE":
                    ti = su.get("tool_info")
                    if isinstance(ti, dict) and ti.get("error"):
                        tool_errors.append(
                            {
                                "step_index": step_idx,
                                "tool_name": su.get("tool_name") or ti.get("name"),
                                "error": ti.get("error"),
                            }
                        )
        elif ev_type == "result":
            res = obj.get("result")
            if isinstance(res, dict):
                result_payload = res

    try:
        for line in proc.stdout:
            _process_stdout_line(line)
    except KeyboardInterrupt:
        interrupted_by_signal = True
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
            except OSError:
                pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        try:
            for remaining in proc.stdout:
                _process_stdout_line(remaining)
        except Exception:
            pass
    finally:
        with io_lock:
            warn_stopped = True
            active_timer = warn_timer
            warn_timer = None
        if active_timer is not None:
            active_timer.cancel()
        try:
            proc.stdout.close()
        except Exception:
            pass

    returncode = proc.wait()
    if on_process is not None:
        on_process(None)
    stderr_thread.join(timeout=5)
    try:
        proc.stderr.close()
    except Exception:
        pass
    stderr_text = "".join(stderr_chunks)

    completed_dt = datetime.now(timezone)
    completed_at = completed_dt.isoformat(timespec="milliseconds")

    result_status = None
    finished_reason = None
    response_text = ""
    error_text = None
    usage = None
    duration_seconds = None
    denied_actions: list[dict[str, Any]] = []

    if result_payload is not None:
        raw_status = result_payload.get("status")
        result_status = raw_status if isinstance(raw_status, str) else None
        raw_reason = result_payload.get("finished_reason")
        finished_reason = raw_reason if isinstance(raw_reason, str) else None
        raw_resp = result_payload.get("response")
        response_text = raw_resp if isinstance(raw_resp, str) else ""
        raw_err = result_payload.get("error")
        error_text = raw_err if isinstance(raw_err, str) and raw_err else None
        raw_usage = result_payload.get("usage")
        usage = raw_usage if isinstance(raw_usage, dict) else None
        raw_dur = result_payload.get("duration_seconds")
        duration_seconds = float(raw_dur) if isinstance(raw_dur, (int, float)) else None
        raw_denied = result_payload.get("denied_actions")
        if isinstance(raw_denied, list):
            for item in raw_denied:
                if isinstance(item, dict):
                    denied_actions.append(item)
                else:
                    denied_actions.append({"action": str(item)})

    stderr_denials = _detect_stderr_denials(stderr_text)
    all_denials = denied_actions + stderr_denials
    permission_denied_detected = bool(all_denials)

    err_lower = error_text.lower() if isinstance(error_text, str) else ""
    if (
        interrupted_by_signal
        or result_payload is None
        or result_status in INTERRUPTED_STATUSES
        or finished_reason in INTERRUPTED_FINISH_REASONS
        or err_lower in INTERRUPTED_ERRORS
    ):
        outcome = "interrupted_or_unknown"
    elif (
        returncode != 0
        or result_status != "SUCCESS"
        or permission_denied_detected
        or bool(tool_errors)
    ):
        outcome = "failed"
    else:
        outcome = "completed"

    if error_text is None and permission_denied_detected:
        error_text = "headless permission denied (soft-deny detected)"
    elif error_text is None and tool_errors:
        error_text = f"tool execution error ({len(tool_errors)} tool step(s) failed)"

    if event_log is not None:
        log_path = event_log.record(
            "invocation_end",
            {
                "conversation_id": effective_conv_id,
                "returncode": returncode,
                "result_status": result_status,
                "finished_reason": finished_reason,
                "outcome": outcome,
                "observed_step_indices": observed_steps,
                "user_step_indices": user_steps,
                "permission_denied_detected": permission_denied_detected,
                "permission_denials": all_denials,
                "tool_errors": tool_errors,
                "error": error_text,
                "stderr_text": stderr_text,
                "duration_seconds": duration_seconds,
                "usage": usage,
            },
            invocation_id=invocation_id,
            recorded_at=completed_dt,
        )

    return AgyTurnResult(
        invocation_id=invocation_id,
        conversation_id=effective_conv_id,
        cwd=str(cwd_path),
        command=command,
        returncode=returncode,
        result_status=result_status,
        finished_reason=finished_reason,
        response_text=response_text,
        error=error_text,
        observed_step_indices=tuple(observed_steps),
        user_step_indices=tuple(user_steps),
        tool_errors=tuple(tool_errors),
        permission_denied_detected=permission_denied_detected,
        permission_denials=tuple(all_denials),
        outcome=outcome,
        log_path=log_path,
        stderr_text=stderr_text,
        usage=usage,
        duration_seconds=duration_seconds,
        started_at=started_at,
        completed_at=completed_at,
    )
