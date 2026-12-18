"""Read-only reality snapshot capture for local and remote Git project repositories."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flowforge.defaults import LOG_TIMEZONE


def _git_output(project_root: Path, args: list[str]) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", "-C", str(project_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout.rstrip("\r\n")


def capture_reality(
    project_root: Path | str,
    *,
    timezone: ZoneInfo = LOG_TIMEZONE,
) -> dict[str, Any]:
    """Capture a read-only Git/filesystem snapshot without altering repository state."""
    root = Path(project_root).expanduser().resolve()
    captured_at = datetime.now(timezone).isoformat(timespec="milliseconds")
    if not root.is_dir():
        return {
            "exists": False,
            "is_git_repo": False,
            "project_root": str(root),
            "captured_at": captured_at,
        }

    rc, inside = _git_output(root, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or inside.strip() != "true":
        return {
            "exists": True,
            "is_git_repo": False,
            "project_root": str(root),
            "captured_at": captured_at,
        }

    rc_branch, branch_out = _git_output(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    rc_head, head_out = _git_output(root, ["rev-parse", "HEAD"])
    rc_status, status_out = _git_output(root, ["status", "--porcelain=v1"])
    status_lines = [line for line in status_out.splitlines() if line] if rc_status == 0 else []
    return {
        "exists": True,
        "is_git_repo": True,
        "project_root": str(root),
        "branch": branch_out.strip() if rc_branch == 0 else None,
        "head": head_out.strip() if rc_head == 0 else None,
        "status_lines": status_lines,
        "dirty": bool(status_lines),
        "captured_at": captured_at,
    }
