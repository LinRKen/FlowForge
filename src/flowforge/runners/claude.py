"""Claude Code headless runner (also supports deepseek-cc)."""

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
from .base import make_result, resolve_binary, run_streaming_cli


def _normalize_claude_tool_params(name: str, inp: dict[str, Any]) -> dict[str, Any]:
    """Normalize Claude Code tool_use input parameters to unified FlowForge keys."""
    params = dict(inp) if isinstance(inp, dict) else {}
    norm = name.strip().lower()

    if norm == "read":
        if "file_path" in params and "Path" not in params:
            params["Path"] = params["file_path"]
        offset = params.get("offset")
        limit = params.get("limit")
        if isinstance(offset, int) and not isinstance(offset, bool):
            params.setdefault("StartLine", offset)
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                params.setdefault("EndLine", offset + limit - 1)
    elif norm == "edit":
        if "file_path" in params and "Path" not in params:
            params["Path"] = params["file_path"]
        if "old_string" in params and "Target" not in params:
            params["Target"] = params["old_string"]
        if "new_string" in params and "Replacement" not in params:
            params["Replacement"] = params["new_string"]
    elif norm == "multiedit":
        if "file_path" in params and "Path" not in params:
            params["Path"] = params["file_path"]
        raw_edits = params.get("edits")
        if isinstance(raw_edits, list) and "Edits" not in params:
            params["Edits"] = [
                {
                    "Target": e.get("old_string", ""),
                    "Replacement": e.get("new_string", ""),
                }
                for e in raw_edits
                if isinstance(e, dict)
            ]
    elif norm == "write":
        if "file_path" in params and "Path" not in params:
            params["Path"] = params["file_path"]
        if "content" in params and "Content" not in params:
            params["Content"] = params["content"]
    elif norm == "bash":
        if "command" in params and "CommandLine" not in params:
            params["CommandLine"] = params["command"]
        if "description" in params and "toolSummary" not in params:
            params["toolSummary"] = params["description"]
    elif norm == "grep":
        if "pattern" in params and "Query" not in params:
            params["Query"] = params["pattern"]
        if "path" in params and "SearchPath" not in params:
            params["SearchPath"] = params["path"]
    elif norm == "glob":
        if "pattern" in params and "Pattern" not in params:
            params["Pattern"] = params["pattern"]
        if "path" in params and "SearchPath" not in params:
            params["SearchPath"] = params["path"]
    elif norm == "websearch":
        if "query" in params and "Query" not in params:
            params["Query"] = params["query"]

    return params


def _make_claude_line_handler(
    state: dict[str, Any],
    on_event: Callable[[dict[str, Any]], None] | None,
) -> Callable[[str], None]:
    last_ts = time.monotonic()
    thought_idx = 0
    tool_map: dict[str, tuple[int, str, dict[str, Any], float]] = {}

    def _emit(payload: dict[str, Any]) -> None:
        if on_event is not None:
            on_event(payload)

    def _on_line(raw_line: str) -> None:
        nonlocal last_ts, thought_idx
        s = raw_line.strip()
        if not s or not s.startswith("{"):
            return
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            return
        etype = ev.get("type")
        if etype == "assistant" and isinstance(ev.get("message"), dict):
            for b in ev["message"].get("content") or []:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "thinking":
                    txt = str(b.get("thinking") or b.get("text") or "").strip()
                    thought_idx += 1
                    now_m = time.monotonic()
                    dur = round(max(0.5, now_m - last_ts), 2)
                    last_ts = now_m
                    _emit(
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_type": "thought",
                                "step_index": f"cc-thought-{thought_idx}",
                                "text": txt or None,
                                "duration_seconds": dur,
                            },
                        }
                    )
                elif btype == "text" and isinstance(b.get("text"), str):
                    state["response_text"] = b["text"]
                    last_ts = time.monotonic()
                    _emit({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": b["text"]}})
                elif btype == "tool_use" and b.get("name"):
                    name = str(b["name"])
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    if name == "TodoWrite" and isinstance(inp.get("todos"), list):
                        status_map = {
                            "completed": "done",
                            "in_progress": "in_progress",
                            "pending": "pending",
                        }
                        mapped: list[dict[str, str]] = []
                        focus_title: str | None = None
                        for x in inp["todos"]:
                            if not isinstance(x, dict):
                                continue
                            st = status_map.get(str(x.get("status") or "").lower(), "pending")
                            title = str(x.get("content") or x.get("activeForm") or "")
                            if not title:
                                continue
                            mapped.append({"title": title, "status": st})
                            if st == "in_progress" and not focus_title:
                                focus_title = str(x.get("activeForm") or x.get("content") or "").strip() or None
                        last_ts = time.monotonic()
                        _emit({"event": "step_update", "step_update": {"step_type": "checklist", "steps": mapped}})
                        if focus_title:
                            _emit({"event": "step_update", "step_update": {"step_type": "focus", "focus": focus_title}})
                        continue

                    state["step_idx"] += 1
                    params = _normalize_claude_tool_params(name, inp)
                    now_m = time.monotonic()
                    last_ts = now_m
                    if b.get("id"):
                        tool_map[str(b["id"])] = (state["step_idx"], name, params, now_m)
                    _emit(
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_type": "tool",
                                "step_index": state["step_idx"],
                                "tool_name": name,
                                "state": "ACTIVE",
                                "tool_info": {"name": name, "parameters": params},
                            },
                        }
                    )
        elif etype == "user" and isinstance(ev.get("message"), dict):
            for b in ev["message"].get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    tid = str(b.get("tool_use_id") or "")
                    if tid in tool_map:
                        sidx, name, params, t0 = tool_map.pop(tid)
                        now_m = time.monotonic()
                        last_ts = now_m
                        _emit(
                            {
                                "event": "step_update",
                                "step_update": {
                                    "step_type": "tool",
                                    "step_index": sidx,
                                    "tool_name": name,
                                    "state": "ERROR" if b.get("is_error") else "DONE",
                                    "duration_seconds": round(max(0.0, now_m - t0), 2),
                                    "tool_info": {"name": name, "parameters": params},
                                },
                            }
                        )
        elif etype == "result":
            if isinstance(ev.get("result"), str) and ev["result"]:
                state["response_text"] = ev["result"]
            state["usage"] = ev.get("usage")
            if ev.get("is_error"):
                state["error"] = str(ev.get("result") or "claude error")

    return _on_line


def run_claude_turn(
    prompt: str,
    *,
    conversation_id: str,
    cwd: Path,
    config: FlowForgeConfig,
    profile: dict[str, Any],
    mode: str | None = None,
    model: str | None = None,
    dangerously_skip_permissions: bool = False,
    append_system_prompt: str | None = None,
    add_dirs: list[str] | None = None,
    command_wrapper: Callable[[list[str]], list[str]] | None = None,
    print_timeout: str | None = None,
    warn_after: str | None = None,
    idle_timeout: str | float | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> AgyTurnResult:
    raw_bin = str(profile.get("binary") or "claude")
    binary = resolve_binary(raw_bin)
    now = datetime.now(config.timezone).isoformat(timespec="seconds")
    if not binary:
        return make_result(
            invocation_id="claude-missing",
            conversation_id=conversation_id,
            cwd=str(cwd),
            command=[raw_bin],
            returncode=127,
            response_text="",
            error=f"Claude Code CLI 未安装：{raw_bin}（安装后即可直接使用，历史适配器已就绪）",
            outcome="failed",
            started_at=now,
            completed_at=now,
        )

    cmd = [binary, "-p", "--resume", conversation_id, "--output-format", "stream-json", "--verbose"]
    if mode == "plan":
        cmd.extend(["--permission-mode", "plan"])
    elif dangerously_skip_permissions or mode == "auto":
        cmd.extend(["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"])
    eff_model = (model or profile.get("default_model") or "").strip() if (model or profile.get("default_model")) else ""
    if eff_model:
        cmd.extend(["--model", eff_model])
    if isinstance(append_system_prompt, str) and append_system_prompt.strip():
        cmd.extend(["--append-system-prompt", append_system_prompt.strip()])
    for extra_dir in add_dirs or []:
        if extra_dir and str(extra_dir).strip():
            cmd.extend(["--add-dir", str(extra_dir).strip()])
    cmd.append(prompt)

    state: dict[str, Any] = {"response_text": "", "error": None, "usage": None, "step_idx": 0}
    _on_line = _make_claude_line_handler(state, on_event)

    env_overrides = {str(k): str(v) for k, v in (profile.get("env") or {}).items()}
    if profile.get("claude_home") and "CLAUDE_CONFIG_DIR" not in os.environ:
        env_overrides["CLAUDE_CONFIG_DIR"] = str(Path(os.path.expanduser(str(profile["claude_home"]))).resolve())

    return run_streaming_cli(
        harness="claude",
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
