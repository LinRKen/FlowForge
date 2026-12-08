"""Codex 0.174 headless runner emitting unified FlowForge SSE events."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from flowforge.agy.runner import AgyTurnResult
from flowforge.config import FlowForgeConfig
from flowforge.ra_bridge import collect_r1_instructions_for_cwd
from .base import make_result, resolve_binary, run_streaming_cli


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
    print_timeout: str | None = None,
    warn_after: str | None = None,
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

    r1_text = collect_r1_instructions_for_cwd(config, cwd)
    if r1_text:
        cmd.extend(["-c", f"developer_instructions={json.dumps(r1_text, ensure_ascii=False)}"])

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

    state: dict[str, Any] = {"response_text": "", "error": None, "usage": None, "step_idx": 0}

    def _emit(payload: dict[str, Any]) -> None:
        if on_event is not None:
            on_event(payload)

    def _on_line(raw_line: str) -> None:
        s = raw_line.strip()
        if not s or not s.startswith("{"):
            return
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            return

        etype = ev.get("type")
        if etype in ("item.started", "item.completed"):
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            itype = item.get("type")
            if itype == "agent_message" and etype == "item.completed":
                txt = str(item.get("text") or "")
                if txt:
                    state["response_text"] = txt
                    _emit({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": txt}})
            elif itype in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
                state["step_idx"] += 1
                tool_name = {
                    "command_execution": "run_command",
                    "file_change": "edit_file",
                    "mcp_tool_call": str(item.get("tool") or "mcp_tool"),
                    "web_search": "web_search",
                }.get(itype, str(itype))
                _emit(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "step_index": state["step_idx"],
                            "tool_name": tool_name,
                            "state": "ACTIVE" if etype == "item.started" else "DONE",
                        },
                    }
                )
            elif itype == "error":
                msg = str(item.get("message") or "")
                if msg and not msg.startswith("Codex is ignoring"):
                    state["error"] = msg
        elif etype == "turn.completed":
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
            if msg and "Reconnecting" not in msg:
                state["error"] = msg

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
        on_event=on_event,
        on_process=on_process,
        warn_after=warn_after,
        print_timeout=print_timeout,
    )
