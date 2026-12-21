"""Shared streaming subprocess execution and dispatch for multi-harness runners."""

from __future__ import annotations

import hashlib
import os
import re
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

_TURN_ENV_LOCAL = threading.local()
_LEADING_SLASH_RE = re.compile(r"^\s*/([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(.*)$", re.DOTALL)


def _extract_usage_input_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    for key in ("input_tokens", "prompt_tokens", "inputTokens", "total_input_tokens"):
        val = usage.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return int(val)
    return None


def _strip_explicit_skill_slash(prompt: str, skill_names: set[str]) -> str:
    """Prevent native Codex/Claude slash-command collisions when FF activates an explicit skill."""
    m = _LEADING_SLASH_RE.match(prompt)
    if not m:
        return prompt
    cmd_name = m.group(1).strip().lower()
    if cmd_name not in skill_names:
        return prompt
    rest = (m.group(2) or "").strip()
    if rest:
        return f"[已激活 FlowForge 技能 /{cmd_name}] {rest}"
    return f"[已激活 FlowForge 技能 /{cmd_name}] 请按照上述技能流程执行。"


def _runtime_state_db_for_config(config: FlowForgeConfig):
    from flowforge.events_db import RuntimeStateDB

    db_path = config.runs_dir.expanduser().resolve().parent / "events.sqlite3"
    return RuntimeStateDB(db_path)


def get_current_turn_env() -> dict[str, str]:
    """Return FFa context env vars bound to the currently executing harness turn."""
    val = getattr(_TURN_ENV_LOCAL, "env", None)
    return dict(val) if isinstance(val, dict) else {}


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
    command_wrapper: Callable[[list[str]], list[str]] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
    warn_after: str | None = None,
    print_timeout: str | None = None,
    idle_timeout: str | float | None = None,
) -> AgyTurnResult:
    inv_id = f"{harness}-{uuid.uuid4().hex[:10]}"
    started_dt = datetime.now(config.timezone)
    started_at = started_dt.isoformat(timespec="seconds")
    t0 = time.monotonic()

    env = os.environ.copy()
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin:{env.get('PATH', '')}"
    turn_env = get_current_turn_env()
    if turn_env:
        env.update(turn_env)
    if env_overrides:
        env.update(env_overrides)

    exec_cmd = list(command_wrapper(cmd)) if command_wrapper is not None else cmd
    proc = subprocess.Popen(
        exec_cmd,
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
    if isinstance(idle_timeout, (int, float)):
        idle_secs: float | None = float(idle_timeout) if idle_timeout > 0 else None
    else:
        parsed_idle = parse_duration_seconds(idle_timeout)
        idle_secs = parsed_idle if (parsed_idle and parsed_idle > 0) else None
    stop_timers = threading.Event()
    timed_out = threading.Event()
    idle_timed_out = threading.Event()
    activity_lock = threading.Lock()
    last_activity = [time.monotonic()]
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

    def _idle_watchdog() -> None:
        if not idle_secs:
            return
        poll_interval = min(5.0, max(0.05, idle_secs / 4.0))
        while not stop_timers.wait(timeout=poll_interval):
            if proc.poll() is not None:
                return
            with activity_lock:
                idle_elapsed = time.monotonic() - last_activity[0]
            if idle_elapsed >= idle_secs:
                idle_timed_out.set()
                if on_event is not None:
                    on_event(
                        {
                            "event": "idle_timeout",
                            "conversation_id": conversation_id,
                            "harness": harness,
                            "idle_seconds": round(idle_elapsed, 1),
                            "message": (
                                f"{harness} 连续 {int(round(idle_secs))}s 无新输出"
                                "（疑似上游接口或大图请求卡死），已自动熔断中止。"
                            ),
                        }
                    )
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            try:
                                proc.kill()
                            except OSError:
                                pass
                return

    if warn_secs:
        initial_warn = threading.Timer(warn_secs, _warn_cb)
        initial_warn.daemon = True
        warn_timer = initial_warn
        initial_warn.start()
    to_timer = threading.Timer(timeout_secs, _timeout_cb) if timeout_secs else None
    if to_timer:
        to_timer.daemon = True
        to_timer.start()
    idle_thread: threading.Thread | None = None
    if idle_secs:
        idle_thread = threading.Thread(target=_idle_watchdog, daemon=True)
        idle_thread.start()

    try:
        if proc.stdout is not None:
            for raw_line in iter(proc.stdout.readline, ""):
                if raw_line.strip():
                    with activity_lock:
                        last_activity[0] = time.monotonic()
                line_handler(raw_line)
        rc = proc.wait()
    finally:
        with warn_lock:
            stop_timers.set()
            if warn_timer:
                warn_timer.cancel()
        if to_timer:
            to_timer.cancel()
        if idle_thread is not None:
            idle_thread.join(timeout=2.0)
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

    if idle_timed_out.is_set():
        outcome = "failed"
        idle_label = int(round(idle_secs)) if idle_secs else 0
        error_text = (
            f"{harness} 连续 {idle_label}s 无新输出（疑似上游接口或大图请求卡死），"
            "已自动熔断中止；可直接重试或切换模型。"
        )
    elif timed_out.is_set():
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
    enable_ui_questions: bool = False,
    enable_skills: bool = False,
    print_timeout: str | None = None,
    warn_after: str | None = None,
    idle_timeout: str | float | None = None,
    skip_ui_protocol_header: bool = False,
    extra_instructions: str | None = None,
    add_dirs: list[str] | None = None,
    no_server: bool = False,
    command_wrapper: Callable[[list[str]], list[str]] | None = None,
    state_db: Any | None = None,
    turn_meta: dict[str, Any] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> AgyTurnResult:
    prof = get_profile_cfg(config, harness)
    driver = str(prof.get("driver") or harness).strip().lower()
    is_chat = isinstance(thread_entry, dict) and (
        thread_entry.get("registry") in {"chat", "build"} or thread_entry.get("thread_type") == "chat"
    )
    prefix_blocks: list[str] = []
    disable_agy_slash = False
    skills_index_text = ""
    rules_text = ""
    ui_header_text = ""
    explicit_skills: list[Any] = []
    prompt_body = prompt

    if enable_skills:
        from flowforge.rules import discover_rules, format_rules_text
        from flowforge.skills import (
            build_skills_index_text,
            discover_skills,
            get_disabled_skills,
            is_isolated_chat_workspace,
            match_explicit_skills,
            session_key_for_thread,
        )

        isolated_ws = is_isolated_chat_workspace(config, cwd, thread_entry)
        skey = session_key_for_thread(conversation_id, thread_entry)
        disabled = get_disabled_skills(config, skey)
        all_skills = discover_skills(
            cwd,
            global_skills_dir=config.skills_dir,
            isolated_cwd=isolated_ws,
        )
        enabled_skills = [s for s in all_skills if s.name.lower() not in disabled]
        explicit_skills = match_explicit_skills(prompt, enabled_skills)
        if not explicit_skills and isinstance(turn_meta, dict):
            raw_msg = str(turn_meta.get("message") or "").strip()
            if raw_msg:
                explicit_skills = match_explicit_skills(raw_msg, enabled_skills)
        # D7: NEVER exclude explicit skills from skills_index_text so developer_instructions /
        # --append-system-prompt stays byte-identical across turns (preserves upstream KV-Cache).
        skills_index_text = build_skills_index_text(enabled_skills)

        include_ws_rules = driver not in ("agy", "codex")
        active_rules = discover_rules(
            cwd,
            global_rules_dir=config.rules_dir,
            isolated_cwd=isolated_ws,
            include_workspace=include_ws_rules,
            include_global=True,
        )
        rules_text = format_rules_text(active_rules)

        if enable_ui_questions and not skip_ui_protocol_header:
            from .ui_protocol import build_ffa_ui_header

            ui_header_text, ui_dis_slash = build_ffa_ui_header(
                prompt,
                harness=driver,
                skip_grill_me_builtin=True,
            )
            disable_agy_slash = disable_agy_slash or ui_dis_slash

        if explicit_skills:
            disable_agy_slash = True
            if driver in ("codex", "claude", "claude_code"):
                prompt_body = _strip_explicit_skill_slash(
                    prompt_body,
                    {s.name.lower() for s in explicit_skills},
                )
    elif enable_ui_questions and not skip_ui_protocol_header:
        from .ui_protocol import build_ffa_ui_header

        ui_header_text, ui_dis_slash = build_ffa_ui_header(prompt, harness=driver)
        disable_agy_slash = ui_dis_slash

    # D7: For harnesses without a separate system/developer instruction channel (AGY/Kimi/DSH),
    # inject persistent instructions (UI protocol, rules, skills index, Build vault context) ONLY on
    # first turn, hash change, or after compaction detection.
    db_inst = state_db
    if db_inst is None and driver not in ("codex", "claude", "claude_code"):
        try:
            db_inst = _runtime_state_db_for_config(config)
        except Exception:
            db_inst = None

    inst_blocks_for_user_channel: list[str] = []
    if ui_header_text:
        inst_blocks_for_user_channel.append(ui_header_text)
    if driver not in ("codex", "claude", "claude_code"):
        from flowforge.rules import wrap_rules_block
        from flowforge.skills import wrap_skills_index_block

        if extra_instructions and extra_instructions.strip():
            inst_blocks_for_user_channel.append(f"<ffa-build-context>\n{extra_instructions.strip()}\n</ffa-build-context>")
        if rules_text:
            wrapped_rules = wrap_rules_block(rules_text)
            if wrapped_rules:
                inst_blocks_for_user_channel.append(wrapped_rules)
        if skills_index_text:
            wrapped_idx = wrap_skills_index_block(skills_index_text)
            if wrapped_idx:
                inst_blocks_for_user_channel.append(wrapped_idx)

        inst_payload = "\n\n".join(inst_blocks_for_user_channel)
        inst_hash = hashlib.sha256(inst_payload.encode("utf-8")).hexdigest()[:24] if inst_payload else ""
        inst_session_key = f"{driver}:{conversation_id}"
        should_inject_once = True
        if inst_payload and db_inst is not None:
            prev_st = db_inst.get_instruction_state(inst_session_key)
            if prev_st is not None and prev_st.get("instruction_hash") == inst_hash:
                should_inject_once = False
        if should_inject_once and inst_blocks_for_user_channel:
            prefix_blocks.extend(inst_blocks_for_user_channel)
    else:
        inst_hash = ""
        inst_session_key = f"{driver}:{conversation_id}"

    if explicit_skills:
        from flowforge.skills import build_skill_activation_block

        for explicit_skill in explicit_skills:
            prefix_blocks.append(build_skill_activation_block(explicit_skill))

    effective_prompt = "\n\n".join([*prefix_blocks, prompt_body]) if prefix_blocks else prompt_body
    sys_parts = [
        part
        for part in (
            extra_instructions.strip() if isinstance(extra_instructions, str) and extra_instructions.strip() else None,
            ui_header_text if (driver in ("codex", "claude", "claude_code") and ui_header_text) else None,
            rules_text or None,
            skills_index_text or None,
        )
        if part
    ]
    combined_sys_extras = "\n\n".join(sys_parts) or None

    from flowforge.plugins import UNSET, TurnHookContext, get_active_plugin_manager

    plugin_mgr = get_active_plugin_manager(config)
    meta_dict = dict(turn_meta or {})
    scope = str(meta_dict.get("scope") or ("chat" if is_chat else "ra"))

    turn_env: dict[str, str] = {
        "FFA_BASE_URL": os.environ.get("FFA_BASE_URL") or "http://127.0.0.1:8765",
    }
    if scope == "room":
        if meta_dict.get("room_id"):
            turn_env["FFA_ROOM_ID"] = str(meta_dict["room_id"])
        if meta_dict.get("member"):
            turn_env["FFA_MEMBER"] = str(meta_dict["member"])
        if meta_dict.get("role"):
            turn_env["FFA_ROLE"] = str(meta_dict["role"])
        if meta_dict.get("task_id"):
            turn_env["FFA_TASK_ID"] = str(meta_dict["task_id"])
    else:
        cid_val = (
            str(meta_dict.get("chat_id") or "").strip()
            or (str(thread_entry.get("name") or "").strip() if isinstance(thread_entry, dict) else "")
            or str(conversation_id or "").strip()
        )
        if cid_val:
            turn_env["FFA_CHAT_ID"] = cid_val

    def _dispatch_driver(
        call_prompt: str,
        call_conv_id: str | None,
        *,
        force_ledger_replay: bool = False,
    ) -> AgyTurnResult:
        prev_env = getattr(_TURN_ENV_LOCAL, "env", None)
        _TURN_ENV_LOCAL.env = turn_env
        try:
            return _dispatch_driver_inner(
                call_prompt,
                call_conv_id,
                force_ledger_replay=force_ledger_replay,
            )
        finally:
            _TURN_ENV_LOCAL.env = prev_env

    def _dispatch_driver_inner(
        call_prompt: str,
        call_conv_id: str | None,
        *,
        force_ledger_replay: bool = False,
    ) -> AgyTurnResult:
        if driver == "agy":
            from .agy_runner import run_agy_turn

            return run_agy_turn(
                call_prompt,
                conversation_id=call_conv_id,
                cwd=cwd,
                config=config,
                thread_entry=thread_entry,
                mode=mode,
                model=model,
                effort=effort,
                dangerously_skip_permissions=dangerously_skip_permissions,
                disable_slash_commands=disable_agy_slash,
                no_server=no_server,
                add_dirs=add_dirs,
                command_wrapper=command_wrapper,
                print_timeout=print_timeout,
                warn_after=warn_after,
                idle_timeout=idle_timeout,
                force_ledger_replay=force_ledger_replay,
                on_event=on_event,
                on_process=on_process,
            )
        if driver == "codex":
            from .codex import run_codex_turn

            return run_codex_turn(
                call_prompt,
                conversation_id=call_conv_id or conversation_id,
                cwd=cwd,
                config=config,
                profile=prof,
                mode=mode,
                model=model,
                effort=effort,
                images=images,
                dangerously_skip_permissions=dangerously_skip_permissions,
                allow_r1_fallback=not is_chat,
                extra_developer_instructions=combined_sys_extras,
                command_wrapper=command_wrapper,
                print_timeout=print_timeout,
                warn_after=warn_after,
                idle_timeout=idle_timeout,
                on_event=on_event,
                on_process=on_process,
            )
        if driver in ("claude", "claude_code"):
            from .claude import run_claude_turn

            return run_claude_turn(
                call_prompt,
                conversation_id=call_conv_id or conversation_id,
                cwd=cwd,
                config=config,
                profile=prof,
                mode=mode,
                model=model,
                dangerously_skip_permissions=dangerously_skip_permissions,
                append_system_prompt=combined_sys_extras,
                add_dirs=add_dirs,
                command_wrapper=command_wrapper,
                print_timeout=print_timeout,
                warn_after=warn_after,
                idle_timeout=idle_timeout,
                on_event=on_event,
                on_process=on_process,
            )
        if driver == "kimi":
            from .kimi import run_kimi_turn

            return run_kimi_turn(
                call_prompt,
                conversation_id=call_conv_id or conversation_id,
                cwd=cwd,
                config=config,
                profile=prof,
                mode=mode,
                model=model,
                dangerously_skip_permissions=dangerously_skip_permissions,
                print_timeout=print_timeout,
                warn_after=warn_after,
                idle_timeout=idle_timeout,
                on_event=on_event,
                on_process=on_process,
            )
        if driver in ("deepseek_dsh", "dsh"):
            from .deepseek_dsh import run_dsh_turn

            return run_dsh_turn(
                call_prompt,
                conversation_id=call_conv_id or conversation_id,
                cwd=cwd,
                config=config,
                profile=prof,
                mode=mode,
                model=model,
                dangerously_skip_permissions=dangerously_skip_permissions,
                print_timeout=print_timeout,
                warn_after=warn_after,
                idle_timeout=idle_timeout,
                on_event=on_event,
                on_process=on_process,
            )
        raise ValueError(f"Unsupported harness driver {driver!r} for harness {harness!r}")

    def _record_post_turn_instruction_state(res: AgyTurnResult) -> AgyTurnResult:
        if db_inst is None or driver in ("codex", "claude", "claude_code"):
            return res
        final_cid = res.conversation_id or conversation_id
        keys = {f"{driver}:{final_cid}", inst_session_key}
        if res.outcome == "completed" and inst_hash:
            for k in keys:
                try:
                    db_inst.record_instruction_delivered(k, harness=driver, instruction_hash=inst_hash)
                except Exception:
                    pass
        in_tok = _extract_usage_input_tokens(res.usage)
        if in_tok is not None:
            for k in keys:
                try:
                    db_inst.record_turn_input_tokens(k, harness=driver, input_tokens=in_tok)
                except Exception:
                    pass
        return res

    if plugin_mgr is None:
        return _record_post_turn_instruction_state(_dispatch_driver(effective_prompt, conversation_id))

    call_conv_id: str | None = conversation_id
    call_prompt = effective_prompt
    force_replay = False

    for attempt in (1, 2):
        hook_ctx = TurnHookContext(
            scope=scope,
            harness=harness,
            driver=driver,
            conversation_id=call_conv_id,
            cwd=cwd,
            prompt=prompt,
            effective_prompt=call_prompt,
            model=model,
            effort=effort,
            mode=mode,
            images=images,
            thread_entry=thread_entry,
            attempt=attempt,
            force_ledger_replay=force_replay,
            metadata=meta_dict,
        )
        before_act = plugin_mgr.run_before_turn(hook_ctx)
        if before_act is not None:
            if before_act.note and on_event is not None:
                try:
                    on_event({"type": "plugin_notice", "message": before_act.note})
                except Exception:
                    pass
            if not before_act.allow or before_act.suspend_reason or before_act.block_reason:
                reason = before_act.suspend_reason or before_act.block_reason or "被插件暂停执行"
                now_iso = datetime.now(config.timezone).isoformat(timespec="seconds")
                return AgyTurnResult(
                    invocation_id=f"plugin-blocked-{uuid.uuid4().hex[:8]}",
                    conversation_id=call_conv_id,
                    cwd=str(cwd),
                    command=(),
                    returncode=None,
                    result_status="SUSPENDED" if before_act.suspend_reason else "BLOCKED",
                    finished_reason="plugin_suspended" if before_act.suspend_reason else "plugin_blocked",
                    response_text="",
                    error=reason,
                    observed_step_indices=(),
                    user_step_indices=(),
                    tool_errors=(),
                    permission_denied_detected=False,
                    permission_denials=(),
                    outcome="interrupted" if before_act.suspend_reason else "failed",
                    log_path=None,
                    stderr_text="",
                    usage=None,
                    duration_seconds=0.0,
                    started_at=now_iso,
                    completed_at=now_iso,
                )
            if before_act.override_conversation_id is not UNSET:
                call_conv_id = before_act.override_conversation_id
            if before_act.override_prompt is not None:
                call_prompt = before_act.override_prompt
            if before_act.force_ledger_replay:
                force_replay = True

        res = _dispatch_driver(call_prompt, call_conv_id, force_ledger_replay=force_replay)
        after_act = plugin_mgr.run_on_turn_result(hook_ctx, res)
        if after_act is not None:
            if after_act.note and on_event is not None:
                try:
                    on_event({"type": "plugin_notice", "message": after_act.note})
                except Exception:
                    pass
            if after_act.retry and attempt == 1:
                if after_act.override_conversation_id is not UNSET:
                    call_conv_id = after_act.override_conversation_id
                if after_act.override_prompt is not None:
                    call_prompt = after_act.override_prompt
                if after_act.force_ledger_replay:
                    force_replay = True
                continue
        return _record_post_turn_instruction_state(res)
    return _record_post_turn_instruction_state(_dispatch_driver(call_prompt, call_conv_id, force_ledger_replay=force_replay))
