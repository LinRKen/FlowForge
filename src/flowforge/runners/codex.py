"""Codex 0.174 headless runner emitting unified FlowForge SSE events."""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from flowforge.agy.runner import AgyTurnResult
from flowforge.config import FlowForgeConfig
from flowforge.ra_bridge import collect_r1_instructions_for_cwd
from .base import make_result, resolve_binary, run_streaming_cli


def _count_unified_diff(diff_text: str) -> tuple[int, int] | None:
    """Count added and deleted lines in a unified diff snippet."""
    if not isinstance(diff_text, str) or not diff_text.strip():
        return None
    add = 0
    delete = 0
    for line in diff_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            add += 1
        elif line.startswith("-"):
            delete += 1
    return (add, delete) if (add > 0 or delete > 0) else None


def _extract_codex_reasoning_text(item: dict[str, Any]) -> str:
    txt = item.get("text")
    if isinstance(txt, str) and txt.strip():
        return txt.strip()
    summary = item.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    if isinstance(summary, list):
        parts: list[str] = []
        for s in summary:
            if isinstance(s, str) and s.strip():
                parts.append(s.strip())
            elif isinstance(s, dict):
                t = s.get("text") or s.get("summary")
                if isinstance(t, str) and t.strip():
                    parts.append(t.strip())
        return "\n".join(parts)
    return ""


def _is_codex_nonfatal_notice(msg: str) -> bool:
    """Return True when a Codex item/stream error string is a non-fatal warning notice."""
    s = str(msg or "").strip()
    if not s:
        return False
    low = s.lower()
    return (
        s.startswith("Codex is ignoring")
        or "will be omitted from requests" in low
        or "not advertised as supported" in low
        or "reconnecting" in low
    )


def _make_codex_line_handler(
    state: dict[str, Any],
    on_event: Callable[[dict[str, Any]], None] | None,
) -> Callable[[str], None]:
    state.setdefault("warnings", [])
    state.setdefault("turn_failed", False)
    last_ts = time.monotonic()
    item_steps: dict[str, tuple[int, float]] = {}
    pending_msg: tuple[str, str] | None = None

    def _emit(payload: dict[str, Any]) -> None:
        if on_event is not None:
            on_event(payload)

    def _flush_pending_as_commentary() -> None:
        nonlocal pending_msg
        if pending_msg is not None:
            pkey, ptxt = pending_msg
            pending_msg = None
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "commentary",
                        "step_index": pkey,
                        "text": ptxt,
                    },
                }
            )

    def _alloc_step(key: str) -> tuple[int, float, bool]:
        if key in item_steps:
            idx, t0 = item_steps[key]
            return idx, t0, False
        state["step_idx"] += 1
        idx = state["step_idx"]
        t0 = time.monotonic()
        item_steps[key] = (idx, t0)
        return idx, t0, True

    def _on_line(raw_line: str) -> None:
        nonlocal last_ts, pending_msg
        s = raw_line.strip()
        if not s or not s.startswith("{"):
            return
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            return

        etype = ev.get("type")
        if etype in ("item.started", "item.updated", "item.completed"):
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            itype = item.get("type")
            item_id = str(item.get("id") or "")

            if itype == "agent_message" and etype == "item.completed":
                txt = str(item.get("text") or "").strip()
                phase = str(item.get("phase") or "").strip().lower()
                if txt:
                    last_ts = time.monotonic()
                    if phase == "commentary":
                        _flush_pending_as_commentary()
                        state["step_idx"] += 1
                        _emit(
                            {
                                "event": "step_update",
                                "step_update": {
                                    "step_type": "commentary",
                                    "step_index": item_id or f"cx-cm-{state['step_idx']}",
                                    "text": txt,
                                },
                            }
                        )
                    elif phase == "final_answer":
                        _flush_pending_as_commentary()
                        state["response_text"] = txt
                        _emit({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": txt}})
                    else:
                        _flush_pending_as_commentary()
                        state["step_idx"] += 1
                        pending_msg = (item_id or f"cx-cm-{state['step_idx']}", txt)
                        state["response_text"] = txt
            elif itype == "reasoning":
                _flush_pending_as_commentary()
                rkey = f"r:{item_id}" if item_id else f"r-anon-{state['step_idx'] + 1}"
                if etype == "item.started":
                    if rkey not in item_steps:
                        state["step_idx"] += 1
                        item_steps[rkey] = (state["step_idx"], time.monotonic())
                    return
                txt = _extract_codex_reasoning_text(item)
                if etype == "item.updated" and not txt:
                    return
                sidx, t0, created = _alloc_step(rkey)
                now_m = time.monotonic()
                dur = round(max(0.5, now_m - (t0 if not created else last_ts)), 2)
                last_ts = now_m
                _emit(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "thought",
                            "step_index": f"cx-thought-{sidx}",
                            "text": txt or None,
                            "duration_seconds": dur,
                        },
                    }
                )
            elif itype == "todo_list":
                _flush_pending_as_commentary()
                raw_items = item.get("items")
                if isinstance(raw_items, list):
                    mapped: list[dict[str, str]] = []
                    focus_title: str | None = None
                    for x in raw_items:
                        if not isinstance(x, dict):
                            continue
                        title = str(x.get("text") or x.get("title") or "").strip()
                        if not title:
                            continue
                        if x.get("completed") is True:
                            st = "done"
                        else:
                            raw_st = str(x.get("status") or "pending").lower()
                            st = {
                                "completed": "done",
                                "done": "done",
                                "in_progress": "in_progress",
                                "failed": "failed",
                                "skipped": "skipped",
                            }.get(raw_st, "pending")
                        mapped.append({"title": title, "status": st})
                        if st == "in_progress" and not focus_title:
                            focus_title = title
                    if mapped:
                        last_ts = time.monotonic()
                        _emit({"event": "step_update", "step_update": {"step_type": "checklist", "steps": mapped}})
                        if focus_title:
                            _emit({"event": "step_update", "step_update": {"step_type": "focus", "focus": focus_title}})
            elif itype == "file_change":
                _flush_pending_as_commentary()
                changes = item.get("changes") if isinstance(item.get("changes"), list) else []
                is_done = etype == "item.completed"
                state_str = "DONE" if is_done else "ACTIVE"
                if changes:
                    for idx, ch in enumerate(changes):
                        if not isinstance(ch, dict):
                            continue
                        fkey = f"{item_id or 'fc'}:fc:{idx}"
                        sidx, t0, _created = _alloc_step(fkey)
                        kind = str(ch.get("kind") or "").lower()
                        tool_name = "write_file" if kind in ("add", "create") else "edit_file"
                        params: dict[str, Any] = {}
                        fpath = ch.get("path") or ch.get("file")
                        if fpath:
                            params["Path"] = str(fpath)
                        diff_raw = ch.get("diff") or ch.get("patch")
                        if isinstance(diff_raw, str):
                            counts = _count_unified_diff(diff_raw)
                            if counts is not None:
                                params["DiffAdd"], params["DiffDel"] = counts
                        now_m = time.monotonic()
                        last_ts = now_m
                        _emit(
                            {
                                "event": "step_update",
                                "step_update": {
                                    "step_type": "tool",
                                    "step_index": sidx,
                                    "tool_name": tool_name,
                                    "state": state_str,
                                    "duration_seconds": round(max(0.0, now_m - t0), 2) if is_done else None,
                                    "tool_info": {"name": tool_name, "parameters": params},
                                },
                            }
                        )
                else:
                    fkey = item_id or f"fc-anon-{state['step_idx'] + 1}"
                    sidx, t0, _ = _alloc_step(fkey)
                    now_m = time.monotonic()
                    last_ts = now_m
                    _emit(
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_type": "tool",
                                "step_index": sidx,
                                "tool_name": "edit_file",
                                "state": state_str,
                                "duration_seconds": round(max(0.0, now_m - t0), 2) if is_done else None,
                                "tool_info": {"name": "edit_file", "parameters": {}},
                            },
                        }
                    )
            elif itype == "error":
                msg = str(item.get("message") or "")
                if msg:
                    if _is_codex_nonfatal_notice(msg):
                        state["warnings"].append(msg)
                    else:
                        state["error"] = msg
            elif (
                itype
                in (
                    "command_execution",
                    "mcp_tool_call",
                    "web_search",
                    "custom_tool_call",
                    "dynamic_tool_call",
                    "collab_tool_call",
                    "collab_agent_tool_call",
                    "function_call",
                    "local_shell_call",
                    "tool_call",
                    "image_view",
                )
                or (
                    isinstance(itype, str)
                    and itype.strip()
                    and itype not in ("agent_message", "reasoning", "todo_list", "file_change", "error")
                    and etype in ("item.started", "item.completed")
                )
            ):
                _flush_pending_as_commentary()
                if (
                    itype == "mcp_tool_call"
                    and str(item.get("tool") or "").lower() == "update_plan"
                    and isinstance((item.get("arguments") or {}).get("plan"), list)
                ):
                    plan_items = (item.get("arguments") or {}).get("plan") or []
                    mapped_plan: list[dict[str, str]] = []
                    focus_plan: str | None = None
                    for x in plan_items:
                        if not isinstance(x, dict):
                            continue
                        title = str(x.get("step") or x.get("title") or "").strip()
                        if not title:
                            continue
                        raw_st = str(x.get("status") or "pending").lower()
                        st = {"completed": "done", "done": "done", "in_progress": "in_progress"}.get(raw_st, "pending")
                        mapped_plan.append({"title": title, "status": st})
                        if st == "in_progress" and not focus_plan:
                            focus_plan = title
                    if mapped_plan:
                        last_ts = time.monotonic()
                        _emit({"event": "step_update", "step_update": {"step_type": "checklist", "steps": mapped_plan}})
                        if focus_plan:
                            _emit({"event": "step_update", "step_update": {"step_type": "focus", "focus": focus_plan}})
                    return

                tkey = item_id or f"{itype}-{state['step_idx'] + 1 if etype == 'item.started' else state['step_idx']}"
                sidx, t0, _ = _alloc_step(tkey)
                if itype in ("command_execution", "local_shell_call"):
                    tool_name = "run_command"
                elif itype == "mcp_tool_call":
                    tool_name = str(item.get("tool") or item.get("name") or "mcp_tool")
                elif itype == "web_search":
                    tool_name = "web_search"
                elif itype in ("custom_tool_call", "dynamic_tool_call", "function_call", "tool_call"):
                    tool_name = str(item.get("name") or item.get("tool") or itype)
                elif itype in ("collab_tool_call", "collab_agent_tool_call"):
                    tool_name = str(item.get("tool") or item.get("name") or "subagent")
                else:
                    tool_name = str(item.get("name") or item.get("tool") or itype)

                params: dict[str, Any] = {}
                if item.get("command"):
                    params["CommandLine"] = str(item["command"])
                if item.get("query"):
                    params["Query"] = str(item["query"])
                if item.get("path"):
                    params["Path"] = str(item["path"])
                raw_args = item.get("arguments")
                if isinstance(raw_args, dict):
                    params.update(raw_args)
                elif isinstance(raw_args, str) and raw_args.strip():
                    try:
                        parsed_args = json.loads(raw_args)
                        if isinstance(parsed_args, dict):
                            params.update(parsed_args)
                        else:
                            params.setdefault("CommandLine", raw_args.strip()[:180])
                    except Exception:
                        params.setdefault("CommandLine", raw_args.strip()[:180])
                raw_input = item.get("input")
                if isinstance(raw_input, str) and raw_input.strip() and "CommandLine" not in params:
                    non_empty = [ln.strip() for ln in raw_input.splitlines() if ln.strip()]
                    preview_line = " | ".join(non_empty[:2])[:180]
                    if preview_line:
                        params["CommandLine"] = preview_line

                is_done = etype == "item.completed"
                raw_status = str(item.get("status") or "").strip().lower()
                if not is_done:
                    state_str = "ACTIVE"
                elif (
                    (itype == "command_execution" and item.get("exit_code") not in (None, 0))
                    or raw_status in ("failed", "error")
                    or bool(item.get("error"))
                ):
                    state_str = "ERROR"
                else:
                    state_str = "DONE"
                now_m = time.monotonic()
                last_ts = now_m
                _emit(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "step_index": sidx,
                            "tool_name": tool_name,
                            "state": state_str,
                            "duration_seconds": round(max(0.0, now_m - t0), 2) if is_done else None,
                            "tool_info": {"name": tool_name, "parameters": params},
                        },
                    }
                )
        elif etype == "turn.failed":
            err_obj = ev.get("error")
            if isinstance(err_obj, dict):
                msg = str(err_obj.get("message") or ev.get("message") or "codex turn failed")
            else:
                msg = str(err_obj or ev.get("message") or "codex turn failed")
            state["turn_failed"] = True
            state["error"] = msg
        elif etype == "turn.completed":
            if pending_msg is not None:
                _pkey, ptxt = pending_msg
                pending_msg = None
                state["response_text"] = ptxt
                _emit({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": ptxt}})
            if not state.get("turn_failed") and state.get("error"):
                state["warnings"].append(str(state["error"]))
                state["error"] = None
            usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else None
            state["usage"] = usage
            _emit(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": state["response_text"],
                        "usage": usage,
                    },
                }
            )
        elif etype == "error":
            msg = str(ev.get("message") or "")
            if msg:
                if _is_codex_nonfatal_notice(msg):
                    state["warnings"].append(msg)
                else:
                    state["error"] = msg

    return _on_line


def run_codex_turn(
    prompt: str,
    *,
    conversation_id: str,
    cwd: Path,
    config: FlowForgeConfig,
    profile: dict[str, Any],
    mode: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    images: list[str] | None = None,
    dangerously_skip_permissions: bool = False,
    allow_r1_fallback: bool = True,
    extra_developer_instructions: str | None = None,
    command_wrapper: Callable[[list[str]], list[str]] | None = None,
    print_timeout: str | None = None,
    warn_after: str | None = None,
    idle_timeout: str | float | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> AgyTurnResult:
    raw_bin = str(profile.get("binary") or "codex")
    binary = resolve_binary(raw_bin)
    now = datetime.now(config.timezone).isoformat(timespec="seconds")
    if not binary:
        return make_result(
            invocation_id="codex-missing",
            conversation_id=conversation_id,
            cwd=str(cwd),
            command=[raw_bin],
            returncode=127,
            response_text="",
            error=f"Codex CLI 未安装或不可执行：{raw_bin}",
            outcome="failed",
            started_at=now,
            completed_at=now,
        )

    codex_home = Path(
        os.environ.get("CODEX_HOME") or os.path.expanduser(str(profile.get("codex_home", "~/.codex")))
    ).resolve()

    cmd = [binary, "exec", "resume", "--json", "--skip-git-repo-check"]
    if mode == "plan":
        cmd.extend(["-c", 'sandbox_mode="read-only"'])
    elif dangerously_skip_permissions or mode == "auto":
        cmd.append("--dangerously-bypass-approvals-and-sandbox")

    r1_text = collect_r1_instructions_for_cwd(config, cwd, allow_workspace_fallback=allow_r1_fallback)
    dev_parts = [
        part.strip()
        for part in (r1_text, extra_developer_instructions)
        if isinstance(part, str) and part.strip()
    ]
    if dev_parts:
        combined_dev = "\n\n".join(dev_parts)
        cmd.extend(["-c", f"developer_instructions={json.dumps(combined_dev, ensure_ascii=False)}"])

    eff_model = (model or profile.get("default_model") or "").strip() if (model or profile.get("default_model")) else ""
    if eff_model:
        cmd.extend(["-m", eff_model])

    eff_level = (effort or profile.get("default_effort") or "").strip() if (effort or profile.get("default_effort")) else ""
    if eff_level:
        cmd.extend(["-c", f"model_reasoning_effort={json.dumps(eff_level)}"])

    for extra in profile.get("extra_args") or []:
        cmd.append(str(extra))

    for img in images or []:
        if img and Path(img).is_file():
            cmd.extend(["-i", str(img)])

    cmd.extend([conversation_id, prompt])

    state: dict[str, Any] = {
        "response_text": "",
        "error": None,
        "warnings": [],
        "turn_failed": False,
        "usage": None,
        "step_idx": 0,
    }
    _on_line = _make_codex_line_handler(state, on_event)

    env_overrides = dict(profile.get("env") or {})
    env_overrides["CODEX_HOME"] = str(codex_home)
    return run_streaming_cli(
        harness="codex",
        cmd=cmd,
        cwd=cwd,
        conversation_id=conversation_id,
        env_overrides=env_overrides,
        config=config,
        line_handler=_on_line,
        get_state=lambda: state,
        command_wrapper=command_wrapper,
        on_event=on_event,
        on_process=on_process,
        warn_after=warn_after,
        print_timeout=print_timeout,
        idle_timeout=idle_timeout,
    )
