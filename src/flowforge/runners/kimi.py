"""Kimi Code headless runner."""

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


def _make_kimi_line_handler(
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
        role = ev.get("role")
        if role == "assistant":
            content = ev.get("content")
            if isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    btype = b.get("type")
                    if btype in ("think", "thinking"):
                        txt = str(b.get("think") or b.get("thinking") or b.get("text") or "").strip()
                        thought_idx += 1
                        now_m = time.monotonic()
                        dur = round(max(0.5, now_m - last_ts), 2)
                        last_ts = now_m
                        _emit(
                            {
                                "event": "step_update",
                                "step_update": {
                                    "step_type": "thought",
                                    "step_index": f"kimi-thought-{thought_idx}",
                                    "text": txt or None,
                                    "duration_seconds": dur,
                                },
                            }
                        )
                    elif btype == "text" and isinstance(b.get("text"), str):
                        state["response_text"] = (state["response_text"] + b["text"]).strip()
                        last_ts = time.monotonic()
                        _emit({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": b["text"]}})
            if isinstance(ev.get("tool_calls"), list):
                for tc in ev["tool_calls"]:
                    if not isinstance(tc, dict):
                        continue
                    tid = str(tc.get("id") or "")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = str(fn.get("name") or tc.get("name") or "tool")
                    raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments")
                    params: dict[str, Any] = {}
                    if isinstance(raw_args, dict):
                        params = dict(raw_args)
                    elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
                        try:
                            parsed = json.loads(raw_args)
                            if isinstance(parsed, dict):
                                params = parsed
                        except json.JSONDecodeError:
                            pass
                    state["step_idx"] += 1
                    now_m = time.monotonic()
                    last_ts = now_m
                    if tid:
                        tool_map[tid] = (state["step_idx"], name, params, now_m)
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
        elif role == "tool":
            tid = str(ev.get("tool_call_id") or "")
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
                            "state": "ERROR" if ev.get("is_error") else "DONE",
                            "duration_seconds": round(max(0.0, now_m - t0), 2),
                            "tool_info": {"name": name, "parameters": params},
                        },
                    }
                )

    return _on_line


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
    idle_timeout: str | float | None = None,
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
    _on_line = _make_kimi_line_handler(state, on_event)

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
        idle_timeout=idle_timeout,
    )
