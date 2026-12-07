"""Core plan execution engine, breakpoints, inspection reports, and explicit resume."""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from flowforge.agy.ids import validate_conversation_id
from flowforge.agy.runner import run_prompt
from flowforge.config import FlowForgeConfig, load_config
from flowforge.defaults import REPOSITORY_ROOT
from flowforge.executor.plan import ExecutionPlan, PlanUnit, load_plan, validate_plan_mapping
from flowforge.executor.plan_sync import collapse_script_to_command
from flowforge.executor.reality import capture_reality
from flowforge.executor.state import RunStore, atomic_write_json
from flowforge.interfaces.logs import InterfaceError
from flowforge.interfaces.turns import load_conversation_turns

EDITABLE_RUN_STATUSES = frozenset({"pending", "paused", "failed", "interrupted"})


class ExecutorError(ValueError):
    """Invalid executor state transition, missing run, or confirmation violation."""


class RunConflictError(ExecutorError):
    """Operation conflicts with the current run lifecycle state."""


def _generate_run_id(timezone: ZoneInfo) -> str:
    stamp = datetime.now(timezone).strftime("%Y%m%d-%H%M%S")
    return f"run-{stamp}-{uuid4().hex[:6]}"


def _emit(on_event: Callable[[dict[str, Any]], None] | None, payload: dict[str, Any]) -> None:
    if on_event is not None:
        on_event(payload)


def run_script(
    script: str,
    *,
    cwd: Path,
    timezone: ZoneInfo,
    issue_exit_codes: Sequence[int] = (),
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
    on_output: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Execute a plan unit's bash command string in cwd without automatic retries."""
    started_at = datetime.now(timezone).isoformat(timespec="milliseconds")
    command = ["bash", "-lc", script]
    proc = subprocess.Popen(
        command,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    if on_process is not None:
        on_process(proc)
    assert proc.stdout is not None
    assert proc.stderr is not None

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def _drain(stream: Any, target: list[str], stream_name: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                target.append(line)
                if on_output is not None:
                    on_output(stream_name, line)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks, "stdout"), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks, "stderr"), daemon=True)
    t_out.start()
    t_err.start()

    interrupted = False
    try:
        returncode = proc.wait()
    except KeyboardInterrupt:
        interrupted = True
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
            except OSError:
                pass
        try:
            returncode = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                returncode = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                returncode = proc.wait()
    finally:
        if on_process is not None:
            on_process(None)

    t_out.join(timeout=5)
    t_err.join(timeout=5)
    try:
        proc.stdout.close()
        proc.stderr.close()
    except Exception:
        pass

    completed_at = datetime.now(timezone).isoformat(timespec="milliseconds")
    stdout_text = "".join(stdout_chunks)
    stderr_text = "".join(stderr_chunks)

    if interrupted or returncode in {-signal.SIGINT, 130}:
        outcome = "interrupted_or_unknown"
        error = "script interrupted"
    elif returncode in set(issue_exit_codes):
        outcome = "issue_detected"
        error = f"script reported issues (exit code {returncode})"
    elif returncode != 0:
        outcome = "failed"
        error = f"script exited with code {returncode}"
    else:
        outcome = "completed"
        error = None

    return {
        "mode": "script",
        "command": command,
        "script": script,
        "cwd": str(cwd),
        "returncode": returncode,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "outcome": outcome,
        "error": error,
        "started_at": started_at,
        "completed_at": completed_at,
    }


def resolve_template_prompt_for_unit(unit: PlanUnit) -> tuple[str, str] | None:
    """Render @commit_* template script units into agy prompts enriched with unit metadata."""
    if unit.prompt is not None or unit.script is None:
        return None
    placeholder = collapse_script_to_command(unit.script)
    if placeholder is None or not placeholder.startswith("@commit_"):
        return None
    template_name = placeholder[1:]
    render_script = REPOSITORY_ROOT / "template" / "scripts" / "render_template.py"
    proc = subprocess.run(
        [sys.executable, str(render_script), template_name],
        cwd=str(REPOSITORY_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ExecutorError(f"渲染提交模板 {placeholder} 失败：{proc.stderr.strip() or proc.returncode}")

    header = (
        "[执行单元上下文]\n"
        f"- unit_id: {unit.id}\n"
        f"- caption: {unit.caption}\n"
        f"- template: {placeholder}\n"
        f"- scope: {unit.scope if unit.scope is not None else 'null'}\n"
        f"- source_branch: {unit.source_branch if unit.source_branch is not None else 'null'}\n"
        f"- target_branch: {unit.target_branch if unit.target_branch is not None else 'null'}\n"
        f"- note: {unit.note if unit.note is not None else 'null'}\n"
    )
    return placeholder, f"{header}\n{proc.stdout.strip()}\n"


def _drive_run(
    store: RunStore,
    plan: ExecutionPlan,
    *,
    config: FlowForgeConfig,
    issue_exit_codes: Sequence[int] = (),
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> dict[str, Any]:
    meta = store.read_meta()
    project_root = Path(meta["project_root"])
    conversation_id = meta["conversation_id"]
    tz = config.timezone

    while True:
        state = store.read_state()
        idx = int(state["next_unit_index"])
        if idx >= len(plan.units):
            state["status"] = "completed"
            state["needs_state_confirmation"] = False
            store.write_state(state, timezone=tz)
            store.append_event("run_completed", {"next_unit_index": idx}, timezone=tz)
            _emit(on_event, {"type": "run_completed", "run_id": store.run_id, "status": "completed"})
            return state

        unit = plan.units[idx]
        breakpoints = set(state.get("breakpoints") or [])
        tpl_resolved = resolve_template_prompt_for_unit(unit)
        effective_prompt = (
            unit.prompt
            if unit.prompt is not None
            else (tpl_resolved[1] if tpl_resolved is not None else None)
        )
        unit_mode = (
            "prompt"
            if unit.prompt is not None
            else ("template_prompt" if tpl_resolved is not None else "script")
        )

        state["status"] = "running"
        store.write_state(state, timezone=tz)
        store.append_event("unit_start", {"unit_id": unit.id, "unit_index": idx}, timezone=tz)
        _emit(
            on_event,
            {
                "type": "unit_start",
                "run_id": store.run_id,
                "unit_id": unit.id,
                "unit_index": idx,
                "caption": unit.caption,
                "mode": unit_mode,
                "prompt": effective_prompt,
                "script": unit.script,
            },
        )

        reality_before = capture_reality(project_root, timezone=tz)
        attempt_num = store.next_attempt_number(unit.id)

        if effective_prompt is not None:
            def _forward_agy(ev: dict[str, Any]) -> None:
                _emit(
                    on_event,
                    {
                        "type": "stream_event",
                        "run_id": store.run_id,
                        "unit_id": unit.id,
                        "payload": ev,
                    },
                )

            agy_res = run_prompt(
                effective_prompt,
                conversation_id=conversation_id,
                cwd=project_root,
                agy_executable=config.agy_executable,
                log_dir=config.protocol_log_dir,
                timezone=tz,
                mode=config.agy_mode,
                model=config.agy_model,
                dangerously_skip_permissions=config.dangerously_skip_permissions,
                print_timeout=config.print_timeout,
                warn_after=config.agy_warn_after,
                on_event=_forward_agy if on_event is not None else None,
                on_process=on_process,
            )
            exec_record: dict[str, Any] = {
                "mode": unit_mode,
                "prompt": effective_prompt,
                **({"script": unit.script, "template": tpl_resolved[0]} if tpl_resolved is not None else {}),
                **agy_res.as_dict(),
            }
            outcome = agy_res.outcome
        else:
            assert unit.script is not None

            def _forward_script(stream_name: str, chunk: str) -> None:
                _emit(
                    on_event,
                    {
                        "type": "script_output",
                        "run_id": store.run_id,
                        "unit_id": unit.id,
                        "stream": stream_name,
                        "text": chunk,
                    },
                )

            exec_record = run_script(
                unit.script,
                cwd=project_root,
                timezone=tz,
                issue_exit_codes=issue_exit_codes,
                on_process=on_process,
                on_output=_forward_script if on_event is not None else None,
            )
            outcome = exec_record["outcome"]

        reality_after = capture_reality(project_root, timezone=tz)
        attempt_payload = {
            "run_id": store.run_id,
            "unit_index": idx,
            "attempt": attempt_num,
            "unit": unit.as_dict(),
            "execution": exec_record,
            "reality_before": reality_before,
            "reality_after": reality_after,
            "outcome": outcome,
        }
        attempt_path = store.write_unit_attempt(unit.id, attempt_num, attempt_payload)
        rel_attempt = str(attempt_path.relative_to(store.run_dir))

        pause_requested = store.consume_pause_flag()

        state["last_unit_index"] = idx
        state["last_unit_id"] = unit.id
        state["last_outcome"] = outcome
        state["last_attempt_file"] = rel_attempt

        if outcome == "interrupted_or_unknown":
            state["status"] = "interrupted"
            state["next_unit_index"] = idx
            state["needs_state_confirmation"] = True
            store.write_state(state, timezone=tz)
            store.append_event(
                "unit_end",
                {"unit_id": unit.id, "outcome": outcome, "status": "interrupted"},
                timezone=tz,
            )
            _emit(
                on_event,
                {
                    "type": "unit_end",
                    "run_id": store.run_id,
                    "unit_id": unit.id,
                    "outcome": outcome,
                    "status": "interrupted",
                },
            )
            return state

        if outcome in {"failed", "issue_detected"}:
            state["status"] = "failed"
            state["next_unit_index"] = idx
            state["needs_state_confirmation"] = True
            store.write_state(state, timezone=tz)
            store.append_event(
                "unit_end",
                {"unit_id": unit.id, "outcome": outcome, "status": "failed"},
                timezone=tz,
            )
            _emit(
                on_event,
                {
                    "type": "unit_end",
                    "run_id": store.run_id,
                    "unit_id": unit.id,
                    "outcome": outcome,
                    "status": "failed",
                },
            )
            return state

        next_idx = idx + 1
        state["next_unit_index"] = next_idx
        state["needs_state_confirmation"] = False
        store.append_event(
            "unit_end",
            {"unit_id": unit.id, "outcome": outcome, "next_unit_index": next_idx},
            timezone=tz,
        )
        _emit(
            on_event,
            {
                "type": "unit_end",
                "run_id": store.run_id,
                "unit_id": unit.id,
                "outcome": outcome,
                "status": "completed",
                "next_unit_index": next_idx,
            },
        )

        if unit.id in breakpoints or pause_requested:
            reason = "soft_pause" if pause_requested and unit.id not in breakpoints else "breakpoint"
            state["status"] = "paused"
            store.write_state(state, timezone=tz)
            store.append_event(
                "pause",
                {"unit_id": unit.id, "reason": reason, "next_unit_index": next_idx},
                timezone=tz,
            )
            _emit(
                on_event,
                {
                    "type": "pause",
                    "run_id": store.run_id,
                    "unit_id": unit.id,
                    "reason": reason,
                    "next_unit_index": next_idx,
                },
            )
            return state

        if next_idx >= len(plan.units):
            state["status"] = "completed"
            store.write_state(state, timezone=tz)
            store.append_event("run_completed", {"next_unit_index": next_idx}, timezone=tz)
            _emit(
                on_event,
                {"type": "run_completed", "run_id": store.run_id, "status": "completed"},
            )
            return state

        store.write_state(state, timezone=tz)


def start_run(
    *,
    plan_path: Path | str,
    project_root: Path | str,
    conversation_id: str,
    pause_after: Sequence[int] = (),
    run_id: str | None = None,
    config: FlowForgeConfig | None = None,
    issue_exit_codes: Sequence[int] = (),
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> dict[str, Any]:
    """Initialize a new run ledger and execute sequentially until completion or stop."""
    cfg = config or load_config()
    conv_id = validate_conversation_id(conversation_id)
    resolved_project = Path(project_root).expanduser().resolve()
    if not resolved_project.is_dir():
        raise ExecutorError(f"目标项目目录不存在：{resolved_project}")

    resolved_plan_path = Path(plan_path).expanduser().resolve()
    plan = load_plan(resolved_plan_path)
    for bp_id in pause_after:
        plan.index_of_id(bp_id)

    rid = validate_conversation_id(run_id) if run_id is not None else _generate_run_id(cfg.timezone)
    store = RunStore(cfg.runs_dir, rid)
    store.initialize(
        project_root=resolved_project,
        conversation_id=conv_id,
        plan_source_path=resolved_plan_path,
        plan_raw=plan.raw,
        breakpoints=list(dict.fromkeys(pause_after)),
        timezone=cfg.timezone,
    )
    store.append_event(
        "run_started",
        {"project_root": str(resolved_project), "conversation_id": conv_id, "breakpoints": list(pause_after)},
        timezone=cfg.timezone,
    )
    return _drive_run(
        store,
        plan,
        config=cfg,
        issue_exit_codes=issue_exit_codes,
        on_event=on_event,
        on_process=on_process,
    )


def pause_run(run_id: str, *, config: FlowForgeConfig | None = None, reason: str | None = None) -> Path:
    """Request a soft pause after the current unit finishes."""
    cfg = config or load_config()
    store = RunStore(cfg.runs_dir, run_id)
    if not store.exists():
        raise ExecutorError(f"找不到 run：{run_id}")
    flag_path = store.set_pause_flag(reason=reason, timezone=cfg.timezone)
    store.append_event("pause_requested", {"reason": reason or "soft pause requested"}, timezone=cfg.timezone)
    return flag_path


def abort_run(run_id: str, *, config: FlowForgeConfig | None = None) -> dict[str, Any]:
    """Explicitly mark a run as aborted."""
    cfg = config or load_config()
    store = RunStore(cfg.runs_dir, run_id)
    if not store.exists():
        raise ExecutorError(f"找不到 run：{run_id}")
    state = store.read_state()
    if state.get("status") == "running":
        raise RunConflictError("该 run 正在运行中，请先停止或中断当前任务后再中止。")
    state["status"] = "aborted"
    store.write_state(state, timezone=cfg.timezone)
    store.append_event("run_aborted", {}, timezone=cfg.timezone)
    return state


def update_run_plan(
    run_id: str,
    *,
    raw_plan: dict[str, Any],
    breakpoints: Sequence[int] | None = None,
    config: FlowForgeConfig | None = None,
) -> dict[str, Any]:
    """Edit unexecuted trailing units and breakpoints of a stopped run without mutating source plan.json."""
    cfg = config or load_config()
    store = RunStore(cfg.runs_dir, run_id)
    if not store.exists():
        raise ExecutorError(f"找不到 run：{run_id}")

    state = store.read_state()
    status = state.get("status")
    if status not in EDITABLE_RUN_STATUSES:
        raise RunConflictError(
            f"当前 run 状态为 {status!r}，仅 pending/paused/failed/interrupted 状态允许编辑未执行单元。"
        )

    old_plan = validate_plan_mapping(store.read_plan_snapshot())
    new_plan = validate_plan_mapping(raw_plan)

    last_idx = state.get("last_unit_index")
    locked_count = (int(last_idx) + 1) if last_idx is not None else 0
    if len(new_plan.units) < locked_count:
        raise RunConflictError(
            f"已执行或已尝试的单元（前 {locked_count} 个）已锁定，不能被删除。"
        )
    for pos in range(locked_count):
        if new_plan.units[pos].as_dict() != old_plan.units[pos].as_dict():
            raise RunConflictError(
                f"第 {pos + 1} 个单元（id={old_plan.units[pos].id}）已执行锁定，禁止修改或调换顺序。"
            )

    new_ids = {u.id for u in new_plan.units}
    if breakpoints is not None:
        for bp_id in breakpoints:
            new_plan.index_of_id(bp_id)
        updated_breakpoints = list(dict.fromkeys(int(bp) for bp in breakpoints))
    else:
        updated_breakpoints = [
            int(bp) for bp in (state.get("breakpoints") or []) if int(bp) in new_ids
        ]

    atomic_write_json(store.plan_snapshot_path, new_plan.raw)
    state["breakpoints"] = updated_breakpoints
    store.write_state(state, timezone=cfg.timezone)
    store.append_event(
        "plan_edited",
        {
            "locked_count": locked_count,
            "total_units": len(new_plan.units),
            "breakpoints": updated_breakpoints,
        },
        timezone=cfg.timezone,
    )
    return {
        "state": state,
        "plan_snapshot": new_plan.raw,
        "locked_count": locked_count,
    }


def resume_run(
    run_id: str,
    *,
    action: str,
    goto_unit_id: int | None = None,
    confirm_state: bool = False,
    pause_after: Sequence[int] | None = None,
    config: FlowForgeConfig | None = None,
    issue_exit_codes: Sequence[int] = (),
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> dict[str, Any]:
    """Explicitly resume a stopped run (next / rerun / goto)."""
    if action not in {"next", "rerun", "goto"}:
        raise ExecutorError(f"不支持的放行动作：{action!r}")
    cfg = config or load_config()
    store = RunStore(cfg.runs_dir, run_id)
    if not store.exists():
        raise ExecutorError(f"找不到 run：{run_id}")

    meta = store.read_meta()
    state = store.read_state()
    plan = validate_plan_mapping(store.read_plan_snapshot())

    if state["status"] == "aborted":
        raise RunConflictError("该 run 已被中止（aborted），无法继续放行。")
    if state["status"] == "running":
        raise RunConflictError("该 run 状态仍为 running；请先核对是否仍在运行或先处理异常状态。")

    if state.get("needs_state_confirmation") and not confirm_state:
        reality_now = capture_reality(Path(meta["project_root"]), timezone=cfg.timezone)
        raise ExecutorError(
            "上次执行发生故障或中断，恢复前必须核对现实状态并显式传入 --confirm-state；"
            f"当前仓库快照：branch={reality_now.get('branch')}, head={reality_now.get('head')}, dirty={reality_now.get('dirty')}"
        )

    if pause_after is not None:
        for bp_id in pause_after:
            plan.index_of_id(bp_id)
        state["breakpoints"] = list(dict.fromkeys(pause_after))

    last_idx = state.get("last_unit_index")
    curr_next = int(state.get("next_unit_index") or 0)

    if action == "next":
        if state.get("needs_state_confirmation"):
            target_idx = curr_next + 1
        else:
            target_idx = curr_next
    elif action == "rerun":
        if last_idx is None:
            target_idx = 0
        else:
            target_idx = int(last_idx)
    else:
        if goto_unit_id is None:
            raise ExecutorError("使用 goto 动作时必须提供目标 unit_id。")
        target_idx = plan.index_of_id(goto_unit_id)

    state["next_unit_index"] = target_idx
    state["needs_state_confirmation"] = False
    store.write_state(state, timezone=cfg.timezone)
    store.append_event(
        "resume",
        {
            "action": action,
            "goto_unit_id": goto_unit_id,
            "target_unit_index": target_idx,
            "confirm_state": confirm_state,
        },
        timezone=cfg.timezone,
    )
    return _drive_run(
        store,
        plan,
        config=cfg,
        issue_exit_codes=issue_exit_codes,
        on_event=on_event,
        on_process=on_process,
    )


def build_inspection_report(
    run_id: str,
    *,
    unit_id: int | None = None,
    config: FlowForgeConfig | None = None,
) -> dict[str, Any]:
    """Assemble inspection evidence for human review or an external reviewer script."""
    cfg = config or load_config()
    store = RunStore(cfg.runs_dir, run_id)
    if not store.exists():
        raise ExecutorError(f"找不到 run：{run_id}")

    meta = store.read_meta()
    state = store.read_state()
    plan = validate_plan_mapping(store.read_plan_snapshot())
    project_root = Path(meta["project_root"])
    conversation_id = meta["conversation_id"]

    attempt_data: dict[str, Any] | None = None
    if unit_id is not None:
        prefix = f"unit-{unit_id}-attempt-"
        attempts = sorted(
            (
                p
                for p in store.units_dir.iterdir()
                if p.is_file() and p.name.startswith(prefix) and p.name.endswith(".json")
            ),
            key=lambda p: int(p.name[len(prefix) : -5]) if p.name[len(prefix) : -5].isdigit() else 0,
        )
        if attempts:
            attempt_data = store.read_unit_attempt(str(attempts[-1]))
    elif state.get("last_attempt_file"):
        attempt_data = store.read_unit_attempt(state["last_attempt_file"])

    next_idx = int(state.get("next_unit_index") or 0)
    next_unit = plan.units[next_idx].as_dict() if 0 <= next_idx < len(plan.units) else None

    recent_turns: list[dict[str, Any]] = []
    try:
        turns = load_conversation_turns(
            conversation_id,
            agy_data_dir=cfg.agy_data_dir,
            log_dir=cfg.protocol_log_dir,
        )
        recent_turns = [t.as_dict() for t in turns[-3:]]
    except InterfaceError:
        recent_turns = []

    reality_current = capture_reality(project_root, timezone=cfg.timezone)

    exec_info = attempt_data.get("execution", {}) if attempt_data else {}
    return {
        "run_id": store.run_id,
        "status": state.get("status"),
        "conversation_id": conversation_id,
        "project_root": str(project_root),
        "needs_state_confirmation": state.get("needs_state_confirmation"),
        "breakpoints": state.get("breakpoints"),
        "unit": attempt_data.get("unit") if attempt_data else None,
        "attempt": attempt_data.get("attempt") if attempt_data else None,
        "executed": {
            "mode": exec_info.get("mode"),
            "prompt": exec_info.get("prompt"),
            "script": exec_info.get("script"),
            "command": exec_info.get("command"),
        }
        if attempt_data
        else None,
        "received": {
            "outcome": exec_info.get("outcome"),
            "returncode": exec_info.get("returncode"),
            "result_status": exec_info.get("result_status"),
            "finished_reason": exec_info.get("finished_reason"),
            "response_text": exec_info.get("response_text"),
            "stdout": exec_info.get("stdout"),
            "stderr": exec_info.get("stderr") if "stderr" in exec_info else exec_info.get("stderr_text"),
            "permission_denied_detected": exec_info.get("permission_denied_detected"),
            "permission_denials": exec_info.get("permission_denials"),
            "tool_errors": exec_info.get("tool_errors"),
            "error": exec_info.get("error"),
            "log_path": exec_info.get("log_path"),
        }
        if attempt_data
        else None,
        "reality": {
            "before": attempt_data.get("reality_before") if attempt_data else None,
            "after": attempt_data.get("reality_after") if attempt_data else None,
            "current": reality_current,
        },
        "recent_conversation_turns": recent_turns,
        "next_unit_on_resume": next_unit,
    }


def format_inspection_text(report: dict[str, Any]) -> str:
    """Format an inspection report as concise human-readable text."""
    lines = [
        f"Run: {report['run_id']}  Status: {report['status']}  Conversation: {report['conversation_id']}",
        f"Project: {report['project_root']}  Needs confirmation: {report['needs_state_confirmation']}",
    ]
    unit = report.get("unit")
    if unit:
        lines.append(
            f"Unit #{unit['id']} ({unit['caption']}) | scope={unit['scope']} | "
            f"source={unit['source_branch']} -> target={unit['target_branch']}"
        )
    executed = report.get("executed")
    if executed:
        lines.append(f"Executed ({executed.get('mode')}): {executed.get('script') or executed.get('prompt')}")
    received = report.get("received")
    if received:
        lines.append(
            f"Outcome: {received.get('outcome')} | rc={received.get('returncode')} | "
            f"result_status={received.get('result_status')} | soft_deny={received.get('permission_denied_detected')}"
        )
        if received.get("error"):
            lines.append(f"Error: {received['error']}")
        body = received.get("response_text") or received.get("stdout") or ""
        if body:
            preview = body.strip().replace("\n", " ")[:240]
            lines.append(f"Output preview: {preview}")
    cur = (report.get("reality") or {}).get("current") or {}
    if cur.get("is_git_repo"):
        lines.append(
            f"Current Git: branch={cur.get('branch')} head={cur.get('head')} dirty={cur.get('dirty')}"
        )
    nxt = report.get("next_unit_on_resume")
    if nxt:
        lines.append(f"Next unit on resume: #{nxt['id']} ({nxt['caption']})")
    else:
        lines.append("Next unit on resume: <end of plan>")
    return "\n".join(lines)
