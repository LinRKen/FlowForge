"""Shared streaming subprocess execution and dispatch for multi-harness runners."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from flowforge.agy.runner import AgyTurnResult
from flowforge.config import FlowForgeConfig, parse_duration_seconds
from flowforge.ra_bridge import load_ra_config_data


def resolve_binary(binary: str) -> str | None:
    if os.path.sep in binary or "/" in binary:
        p = Path(os.path.expanduser(binary))
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    extra_path = f"{Path.home() / '.local' / 'bin'}:/usr/local/bin:{os.environ.get('PATH', '')}"
    return shutil.which(binary, path=extra_path)


def make_result(
    *,
    invocation_id: str,
    conversation_id: str,
    cwd: str,
    command: list[str],
    returncode: int | None,
    response_text: str,
    error: str | None,
    outcome: str,
    stderr_text: str = "",
    usage: dict[str, Any] | None = None,
    duration_seconds: float | None = None,
    started_at: str = "",
    completed_at: str = "",
) -> AgyTurnResult:
    return AgyTurnResult(
        invocation_id=invocation_id,
        conversation_id=conversation_id,
        cwd=cwd,
        command=tuple(command),
        returncode=returncode,
        result_status="SUCCESS" if outcome == "completed" else "ERROR",
        finished_reason="STOP" if outcome == "completed" else "ERROR",
        response_text=response_text,
        error=error,
        observed_step_indices=(),
        user_step_indices=(),
        tool_errors=(),
        permission_denied_detected=False,
        permission_denials=(),
        outcome=outcome,
        log_path=None,
        stderr_text=stderr_text,
        usage=usage,
        duration_seconds=duration_seconds,
        started_at=started_at,
        completed_at=completed_at,
    )


def run_streaming_cli(
    *,
    harness: str,
    cmd: list[str],
    cwd: Path,
    conversation_id: str,
    env_overrides: dict[str, str] | None,
    config: FlowForgeConfig,
    line_handler: Callable[[str], None],
    get_state: Callable[[], dict[str, Any]],
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
    warn_after: str | None = None,
    print_timeout: str | None = None,
) -> AgyTurnResult:
    inv_id = f"{harness}-{uuid.uuid4().hex[:10]}"
    started_dt = datetime.now(config.timezone)
    started_at = started_dt.isoformat(timespec="seconds")
    t0 = time.monotonic()

    env = os.environ.copy()
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin:{env.get('PATH', '')}"
    if env_overrides:
        env.update(env_overrides)

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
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

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        for chunk in iter(lambda: proc.stderr.readline(), ""):
            stderr_chunks.append(chunk)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    warn_secs = parse_duration_seconds(warn_after)
    timeout_secs = parse_duration_seconds(print_timeout)
    stop_timers = threading.Event()
    timed_out = threading.Event()
    warn_lock = threading.Lock()
    warn_timer: threading.Timer | None = None

    def _warn_cb() -> None:
        nonlocal warn_timer
        with warn_lock:
            if stop_timers.is_set() or proc.poll() is not None:
                return
            elapsed = max(0.0, time.monotonic() - t0)
        if on_event is not None:
            on_event(
                {
                    "event": "timeout_warning",
                    "conversation_id": conversation_id,
                    "harness": harness,
                    "elapsed_seconds": round(elapsed, 2),
                    "warn_after": warn_after,
                    "message": (
                        f"{harness} 本轮已运行 {round(elapsed, 1)}s（超过警告阈值 {warn_after}），"
                        "进程仍在继续执行，未自动中断；如需人工干预请点击「停止 (SIGINT)」。"
                    ),
                }
            )
        if warn_secs:
            with warn_lock:
                if not stop_timers.is_set() and proc.poll() is None:
                    nxt = threading.Timer(warn_secs, _warn_cb)
                    nxt.daemon = True
                    warn_timer = nxt
                    nxt.start()

    def _timeout_cb() -> None:
        if stop_timers.is_set() or proc.poll() is not None:
            return
        timed_out.set()
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass

    if warn_secs:
        initial_warn = threading.Timer(warn_secs, _warn_cb)
        initial_warn.daemon = True
        warn_timer = initial_warn
        initial_warn.start()
    to_timer = threading.Timer(timeout_secs, _timeout_cb) if timeout_secs else None
    if to_timer:
        to_timer.daemon = True
        to_timer.start()

    try:
        if proc.stdout is not None:
            for raw_line in iter(proc.stdout.readline, ""):
                line_handler(raw_line)
        rc = proc.wait()
    finally:
        with warn_lock:
            stop_timers.set()
            if warn_timer:
                warn_timer.cancel()
        if to_timer:
            to_timer.cancel()
        stderr_thread.join(timeout=2.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if on_process is not None:
            on_process(None)

    dt = round(time.monotonic() - t0, 3)
    completed_at = datetime.now(config.timezone).isoformat(timespec="seconds")
    st = get_state()
    stderr_text = "".join(stderr_chunks)
    response_text = str(st.get("response_text") or "").strip()
    error_text = st.get("error")
    usage = st.get("usage")

    if timed_out.is_set():
        outcome = "failed"
        error_text = error_text or f"{harness} 执行超时（{print_timeout}）。"
    elif rc in (-signal.SIGINT, -signal.SIGTERM, 130, 143):
        outcome = "interrupted_or_unknown"
        error_text = error_text or f"{harness} 回合已被用户停止。"
    elif rc != 0:
        outcome = "failed"
        if not error_text:
            error_text = (stderr_text.strip() or f"{harness} 退出码 {rc}")[:500]
    elif error_text:
        outcome = "failed"
    else:
        outcome = "completed"

    return make_result(
        invocation_id=inv_id,
        conversation_id=conversation_id,
        cwd=str(cwd),
        command=cmd,
        returncode=rc,
        response_text=response_text,
        error=error_text,
        outcome=outcome,
        stderr_text=stderr_text,
        usage=usage,
        duration_seconds=dt,
        started_at=started_at,
        completed_at=completed_at,
    )


def get_profile_cfg(config: FlowForgeConfig, harness: str) -> dict[str, Any]:
    data = load_ra_config_data(config) or {}
    profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
    prof = profiles.get(harness)
    return dict(prof) if isinstance(prof, dict) else {}


def run_harness_turn(
    harness: str,
    prompt: str,
    *,
    conversation_id: str,
    cwd: Path,
    config: FlowForgeConfig,
    thread_entry: dict[str, Any] | None = None,
    mode: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    images: list[str] | None = None,
    dangerously_skip_permissions: bool = False,
    print_timeout: str | None = None,
    warn_after: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> AgyTurnResult:
    prof = get_profile_cfg(config, harness)
    driver = str(prof.get("driver") or harness).strip().lower()

    if driver == "agy":
        from .agy_runner import run_agy_turn

        return run_agy_turn(
            prompt,
            conversation_id=conversation_id,
            cwd=cwd,
            config=config,
            thread_entry=thread_entry,
            mode=mode,
            model=model,
            effort=effort,
            dangerously_skip_permissions=dangerously_skip_permissions,
            print_timeout=print_timeout,
            warn_after=warn_after,
            on_event=on_event,
            on_process=on_process,
        )
    if driver == "codex":
        from .codex import run_codex_turn

        return run_codex_turn(
            prompt,
            conversation_id=conversation_id,
            cwd=cwd,
            config=config,
            profile=prof,
            mode=mode,
            model=model,
            effort=effort,
            images=images,
            dangerously_skip_permissions=dangerously_skip_permissions,
            print_timeout=print_timeout,
            warn_after=warn_after,
            on_event=on_event,
            on_process=on_process,
        )
    if driver in ("claude", "claude_code"):
        from .claude import run_claude_turn

        return run_claude_turn(
            prompt,
            conversation_id=conversation_id,
            cwd=cwd,
            config=config,
            profile=prof,
            mode=mode,
            model=model,
            dangerously_skip_permissions=dangerously_skip_permissions,
            print_timeout=print_timeout,
            warn_after=warn_after,
            on_event=on_event,
            on_process=on_process,
        )
    if driver == "kimi":
        from .kimi import run_kimi_turn

        return run_kimi_turn(
            prompt,
            conversation_id=conversation_id,
            cwd=cwd,
            config=config,
            profile=prof,
            mode=mode,
            model=model,
            dangerously_skip_permissions=dangerously_skip_permissions,
            print_timeout=print_timeout,
            warn_after=warn_after,
            on_event=on_event,
            on_process=on_process,
        )
    if driver in ("deepseek_dsh", "dsh"):
        from .deepseek_dsh import run_dsh_turn

        return run_dsh_turn(
            prompt,
            conversation_id=conversation_id,
            cwd=cwd,
            config=config,
            profile=prof,
            mode=mode,
            model=model,
            dangerously_skip_permissions=dangerously_skip_permissions,
            print_timeout=print_timeout,
            warn_after=warn_after,
            on_event=on_event,
            on_process=on_process,
        )
    raise ValueError(f"Unsupported harness driver {driver!r} for harness {harness!r}")
