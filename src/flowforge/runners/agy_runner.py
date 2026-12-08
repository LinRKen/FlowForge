"""AGY runner delegating to flowforge.agy.runner with lazy pending delta injection."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable

from flowforge.agy.runner import AgyTurnResult, run_prompt
from flowforge.config import FlowForgeConfig
from flowforge.ra_bridge import build_pending_agy_prompt


def run_agy_turn(
    prompt: str,
    *,
    conversation_id: str,
    cwd: Path,
    config: FlowForgeConfig,
    thread_entry: dict[str, Any] | None = None,
    mode: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    dangerously_skip_permissions: bool = False,
    print_timeout: str | None = None,
    warn_after: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> AgyTurnResult:
    effective_prompt = prompt
    if isinstance(thread_entry, dict):
        bindings = thread_entry.get("bindings") or {}
        agy_b = bindings.get("agy") if isinstance(bindings, dict) else None
        pending_seq = agy_b.get("pending_delta_from_seq") if isinstance(agy_b, dict) else None
        ledger_file = thread_entry.get("ledger_file")
        if pending_seq is not None and isinstance(ledger_file, str) and ledger_file:
            effective_prompt = build_pending_agy_prompt(Path(ledger_file), int(pending_seq), prompt)

    return run_prompt(
        effective_prompt,
        conversation_id=conversation_id,
        cwd=cwd,
        agy_executable=config.agy_executable,
        log_dir=config.protocol_log_dir,
        timezone=config.timezone,
        mode=mode if mode is not None else config.agy_mode,
        model=model if model is not None else config.agy_model,
        effort=effort,
        dangerously_skip_permissions=dangerously_skip_permissions,
        print_timeout=print_timeout,
        warn_after=warn_after,
        on_event=on_event,
        on_process=on_process,
    )
