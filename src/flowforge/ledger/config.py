"""Configuration loader for ra_thread."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ADMIN_ROOT = Path(__file__).resolve().parents[2]


def _resolve_path(raw: str | Path, base: Path) -> Path:
    p = Path(os.path.expanduser(str(raw)))
    if not p.is_absolute():
        p = (base / p).resolve()
    return p


@dataclass
class HarnessConfig:
    admin_root: Path
    workspace_root: Path
    ledgers_dir: Path
    threads_file: Path
    default_harness: str
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)

    def get_profile(self, name: str) -> dict[str, Any]:
        if name not in self.profiles:
            raise KeyError(f"Unknown harness profile: {name!r} (available: {', '.join(sorted(self.profiles))})")
        return self.profiles[name]


def load_config(config_path: str | Path | None = None) -> HarnessConfig:
    env_cfg = os.environ.get("RA_HARNESS_CONFIG")
    if config_path is not None:
        cfg_file = Path(os.path.expanduser(str(config_path))).resolve()
    elif env_cfg:
        cfg_file = Path(os.path.expanduser(env_cfg)).resolve()
    elif (ADMIN_ROOT / "harnesses.json").exists():
        cfg_file = ADMIN_ROOT / "harnesses.json"
    else:
        cfg_file = ADMIN_ROOT / "harnesses.example.json"

    data = json.loads(cfg_file.read_text(encoding="utf-8"))
    base = cfg_file.parent
    return HarnessConfig(
        admin_root=base,
        workspace_root=_resolve_path(data.get("workspace_root", base.parent / "remote-agy"), base),
        ledgers_dir=_resolve_path(data.get("ledgers_dir", base / "ledgers"), base),
        threads_file=_resolve_path(data.get("threads_file", base / "threads.json"), base),
        default_harness=str(data.get("default_harness", "agy")),
        profiles=dict(data.get("profiles", {})),
    )
