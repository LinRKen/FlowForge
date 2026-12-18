"""Reserved headless runner for DeepSeek official harness (`dsh`)."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from flowforge.agy.runner import AgyTurnResult
from flowforge.config import FlowForgeConfig
from .base import make_result, resolve_binary, run_streaming_cli


def run_dsh_turn(
    prompt: str,
    *,
    conversation_id: str,
    cwd: Path,
    config: FlowForgeConfig,
    profile: dict[str, Any],
    mode: str | None = None,
    model: str | None = None,
    dangerously_skip_permissions: bool = False,
    print_timeout: str | None = None,
    warn_after: str | None = None,
    idle_timeout: str | float | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> AgyTurnResult:
    raw_bin = str(profile.get("binary") or "dsh")
    binary = resolve_binary(raw_bin)
    now = datetime.now(config.timezone).isoformat(timespec="seconds")
    if not binary:
        return make_result(
            invocation_id="dsh-missing",
            conversation_id=conversation_id,
            cwd=str(cwd),
            command=[raw_bin],
            returncode=127,
            response_text="",
            error=f"DeepSeek 官方 CLI (`{raw_bin}`) 尚未安装；历史适配器与预留驱动已就绪。",
            outcome="failed",
            started_at=now,
            completed_at=now,
        )

    cmd = [binary, "--resume", conversation_id, "--print", prompt]
    state: dict[str, Any] = {"response_text": "", "error": None, "usage": None, "step_idx": 0}

    def _on_line(raw_line: str) -> None:
        s = raw_line.strip()
        if not s:
            return
        if s.startswith("{"):
            try:
                ev = json.loads(s)
                rtxt = ev.get("reasoning_content") or ev.get("thinking")
                if isinstance(rtxt, str) and rtxt.strip():
                    state["step_idx"] += 1
                    if on_event:
                        on_event(
                            {
                                "event": "step_update",
                                "step_update": {
                                    "step_type": "thought",
                                    "step_index": f"dsh-thought-{state['step_idx']}",
                                    "text": rtxt.strip(),
                                },
                            }
                        )
                tname = ev.get("tool_name")
                if isinstance(tname, str) and tname.strip():
                    state["step_idx"] += 1
                    params = ev.get("parameters") if isinstance(ev.get("parameters"), dict) else {}
                    if on_event:
                        on_event(
                            {
                                "event": "step_update",
                                "step_update": {
                                    "step_type": "tool",
                                    "step_index": state["step_idx"],
                                    "tool_name": tname.strip(),
                                    "state": str(ev.get("state") or "ACTIVE"),
                                    "tool_info": {"name": tname.strip(), "parameters": params},
                                },
                            }
                        )
                txt = ev.get("text") or ev.get("content") or ev.get("response")
                if isinstance(txt, str) and txt:
                    state["response_text"] = txt
                    if on_event:
                        on_event({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": txt}})
                return
            except json.JSONDecodeError:
                pass
        state["response_text"] = (state["response_text"] + "\n" + s).strip()

    env_overrides = {str(k): str(v) for k, v in (profile.get("env") or {}).items()}
    if profile.get("dsh_home") and "DSH_HOME" not in os.environ:
        env_overrides["DSH_HOME"] = str(Path(os.path.expanduser(str(profile["dsh_home"]))).resolve())

    return run_streaming_cli(
        harness="deepseek",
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
        idle_timeout=idle_timeout,
    )
