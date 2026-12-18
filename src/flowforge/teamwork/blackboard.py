"""Group Blackboard (`BLACKBOARD.json`) lookup and auto-refresh helpers."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from flowforge.config import FlowForgeConfig


def resolve_workspace_root(config: FlowForgeConfig) -> Path | None:
    """Resolve the remote-agy workspace root from harness config or registry."""
    if config.ra_harness_config is not None and config.ra_harness_config.is_file():
        try:
            raw = json.loads(config.ra_harness_config.read_text(encoding="utf-8"))
            ws = raw.get("workspace_root") if isinstance(raw, dict) else None
            if isinstance(ws, str) and ws.strip():
                p = Path(ws).expanduser()
                if not p.is_absolute():
                    p = (config.ra_harness_config.parent / p).resolve()
                return p
        except Exception:
            pass
    if config.threads_file is not None:
        p = config.threads_file.parent.parent
        if (p / "projects").is_dir():
            return p
    default_ws = Path("/home/lrk/remote-agy")
    if default_ws.is_dir():
        return default_ws
    return None


def blackboard_path(config: FlowForgeConfig, group: str) -> Path | None:
    """Return `<workspace_root>/projects/<group>/BLACKBOARD.json` if resolvable."""
    cleaned = str(group or "").strip()
    if not cleaned:
        return None
    ws = resolve_workspace_root(config)
    if ws is None:
        return None
    return ws / "projects" / cleaned / "BLACKBOARD.json"


def gen_dashboard_script(config: FlowForgeConfig) -> Path | None:
    """Return `<workspace_root>/scripts/gen_dashboard.py` when present."""
    ws = resolve_workspace_root(config)
    if ws is None:
        return None
    script = ws / "scripts" / "gen_dashboard.py"
    return script if script.is_file() else None


def refresh_group_blackboard(config: FlowForgeConfig, group: str, *, timeout: float = 15.0) -> dict[str, Any]:
    """Run `gen_dashboard.py --group <group>` and return the refreshed Blackboard payload."""
    cleaned = str(group or "").strip()
    if not cleaned:
        return {"ok": False, "group": cleaned, "error": "group 不能为空"}
    script = gen_dashboard_script(config)
    ws = resolve_workspace_root(config)
    if script is None or ws is None:
        return {"ok": False, "group": cleaned, "error": "未找到 remote-agy scripts/gen_dashboard.py"}

    group_dir = ws / "projects" / cleaned
    if not group_dir.is_dir():
        return {"ok": False, "group": cleaned, "error": f"项目群目录不存在：{group_dir}"}

    proc = subprocess.run(
        ["python3", str(script), "--group", cleaned],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return {"ok": False, "group": cleaned, "error": err}

    return load_group_blackboard(config, cleaned, refresh_if_missing=False)


def load_group_blackboard(
    config: FlowForgeConfig,
    group: str,
    *,
    refresh_if_missing: bool = True,
) -> dict[str, Any]:
    """Read `<workspace_root>/projects/<group>/BLACKBOARD.json` or refresh once if absent."""
    cleaned = str(group or "").strip()
    if not cleaned:
        return {"ok": False, "group": cleaned, "error": "group 不能为空"}
    bpath = blackboard_path(config, cleaned)
    if bpath is None:
        return {"ok": False, "group": cleaned, "error": "无法定位 workspace_root"}

    if not bpath.is_file() and refresh_if_missing:
        return refresh_group_blackboard(config, cleaned)
    if not bpath.is_file():
        return {"ok": False, "group": cleaned, "path": str(bpath), "error": f"黑板文件不存在：{bpath}"}

    try:
        data = json.loads(bpath.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "group": cleaned, "path": str(bpath), "error": f"解析黑板失败：{exc}"}

    return {
        "ok": True,
        "group": cleaned,
        "path": str(bpath),
        "data": data,
    }


def maybe_refresh_group_blackboard(config: FlowForgeConfig, thread_entry: dict[str, Any] | None) -> dict[str, Any] | None:
    """Refresh the Blackboard for `thread_entry['group']` when applicable; never raises."""
    if not isinstance(thread_entry, dict):
        return None
    group = str(thread_entry.get("group") or "").strip()
    if not group:
        return None
    try:
        res = refresh_group_blackboard(config, group)
        return res if res.get("ok") else None
    except Exception:
        return None
