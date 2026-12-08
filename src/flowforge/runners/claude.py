"""Claude Code headless runner (also supports deepseek-cc)."""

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
    print_timeout: str | None = None,
    warn_after: str | None = None,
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
    cmd.append(prompt)

    state: dict[str, Any] = {"response_text": "", "error": None, "usage": None, "step_idx": 0}

    def _on_line(raw_line: str) -> None:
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
                if b.get("type") == "text" and isinstance(b.get("text"), str):
                    state["response_text"] = b["text"]
                    if on_event:
                        on_event({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": b["text"]}})
                elif b.get("type") == "tool_use" and b.get("name"):
                    state["step_idx"] += 1
                    if on_event:
                        on_event({"event": "step_update", "step_update": {"step_type": "tool", "step_index": state["step_idx"], "tool_name": str(b["name"]), "state": "ACTIVE"}})
        elif etype == "result":
            if isinstance(ev.get("result"), str) and ev["result"]:
                state["response_text"] = ev["result"]
            state["usage"] = ev.get("usage")
            if ev.get("is_error"):
                state["error"] = str(ev.get("result") or "claude error")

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
        on_event=on_event,
        on_process=on_process,
        warn_after=warn_after,
        print_timeout=print_timeout,
    )
