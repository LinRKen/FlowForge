"""Kimi Code headless runner."""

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


def run_kimi_turn(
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
    raw_bin = str(profile.get("binary") or "kimi")
    binary = resolve_binary(raw_bin)
    now = datetime.now(config.timezone).isoformat(timespec="seconds")
    if not binary:
        return make_result(
            invocation_id="kimi-missing",
            conversation_id=conversation_id,
            cwd=str(cwd),
            command=[raw_bin],
            returncode=127,
            response_text="",
            error=f"Kimi CLI 未安装：{raw_bin}（安装后即可直接使用，历史适配器已就绪）",
            outcome="failed",
            started_at=now,
            completed_at=now,
        )

    cmd = [binary, "--print", "--session", conversation_id, "--output-format", "stream-json"]
    if dangerously_skip_permissions or mode == "auto":
        cmd.append("--yolo")
    eff_model = (model or profile.get("default_model") or "").strip() if (model or profile.get("default_model")) else ""
    if eff_model:
        cmd.extend(["--model", eff_model])
    cmd.extend(["--prompt", prompt])

    state: dict[str, Any] = {"response_text": "", "error": None, "usage": None, "step_idx": 0}

    def _on_line(raw_line: str) -> None:
        s = raw_line.strip()
        if not s or not s.startswith("{"):
            return
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            return
        role = ev.get("role")
        if role == "assistant":
            for b in ev.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                    state["response_text"] = (state["response_text"] + b["text"]).strip()
                    if on_event:
                        on_event({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": b["text"]}})

    env_overrides = {str(k): str(v) for k, v in (profile.get("env") or {}).items()}
    if profile.get("kimi_home") and "KIMI_HOME" not in os.environ:
        env_overrides["KIMI_HOME"] = str(Path(os.path.expanduser(str(profile["kimi_home"]))).resolve())

    return run_streaming_cli(
        harness="kimi",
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
