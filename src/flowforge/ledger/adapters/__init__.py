"""Native history & TUI adapters for supported LLM harnesses."""

from __future__ import annotations

from typing import Any

from .agy import AgyAdapter
from .base import HarnessAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .deepseek_dsh import DeepSeekDshAdapter
from .kimi import KimiAdapter

DRIVER_MAP: dict[str, type[HarnessAdapter]] = {
    "agy": AgyAdapter,
    "codex": CodexAdapter,
    "claude_code": ClaudeAdapter,
    "kimi": KimiAdapter,
    "deepseek_dsh": DeepSeekDshAdapter,
}


def build_adapter(profile_name: str, profile_cfg: dict[str, Any]) -> HarnessAdapter:
    driver = str(profile_cfg.get("driver", profile_name))
    cls = DRIVER_MAP.get(driver)
    if cls is None:
        raise ValueError(f"Unsupported harness driver {driver!r} for profile {profile_name!r}")
    return cls(profile_name=profile_name, profile_cfg=profile_cfg)
