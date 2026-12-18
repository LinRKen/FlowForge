"""D5 Local & Remote (955) Shadow-Git Checkpoints and Hard-Block Rewind Safety Engine."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ssh_shim import read_ssh_audit_entries


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class ShadowSnapshot:
    snapshot_id: str
    tree_hash: str
    location: str  # "local" | "remote"
    cwd: str
    remote_host: str | None
    created_at: str
    label: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _shadow_git_dir_local(store_dir: Path, project_key: str) -> Path:
    d = store_dir / "shadow_git" / f"{project_key}.git"
    d.mkdir(parents=True, exist_ok=True)
    if not (d / "HEAD").is_file():
        subprocess.run(["git", "--git-dir", str(d), "init", "--bare"], capture_output=True, check=True, timeout=10)
    return d


def capture_local_shadow_snapshot(
    cwd: Path,
    *,
    store_dir: Path,
    project_key: str,
    label: str = "",
) -> ShadowSnapshot:
    """Capture a non-invasive Shadow-Git tree hash of a local Build workspace without touching real .git."""
    work_tree = Path(cwd).expanduser().resolve()
    git_dir = _shadow_git_dir_local(store_dir, project_key)
    idx_file = git_dir / "ffa_shadow_index"
    env = {**os.environ, "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(work_tree), "GIT_INDEX_FILE": str(idx_file)}
    subprocess.run(["git", "add", "-A"], env=env, cwd=str(work_tree), capture_output=True, check=True, timeout=20)
    tree = subprocess.run(["git", "write-tree"], env=env, cwd=str(work_tree), capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    snap_id = f"snap-{tree[:10]}"
    return ShadowSnapshot(
        snapshot_id=snap_id,
        tree_hash=tree,
        location="local",
        cwd=str(work_tree),
        remote_host=None,
        created_at=_now_iso(),
        label=label,
    )


def restore_local_shadow_snapshot(
    cwd: Path,
    *,
    store_dir: Path,
    project_key: str,
    tree_hash: str,
) -> None:
    work_tree = Path(cwd).expanduser().resolve()
    git_dir = _shadow_git_dir_local(store_dir, project_key)
    idx_file = git_dir / "ffa_shadow_index"
    env = {**os.environ, "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(work_tree), "GIT_INDEX_FILE": str(idx_file)}
    subprocess.run(["git", "read-tree", "--reset", "-u", tree_hash], env=env, cwd=str(work_tree), capture_output=True, check=True, timeout=20)


def _run_remote_ssh(host: str, script: str, *, control_path: str | None = None, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    ssh_bin = shutil.which("ssh") or "/usr/bin/ssh"
    cmd = [ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    if control_path:
        cmd.extend(["-o", f"ControlPath={control_path}", "-o", "ControlMaster=auto", "-o", "ControlPersist=60"])
    cmd.extend([host, script])
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def capture_remote_shadow_snapshot(
    *,
    remote_host: str,
    remote_cwd: str,
    project_key: str,
    control_path: str | None = None,
    label: str = "",
) -> ShadowSnapshot:
    """Capture a non-invasive Shadow-Git tree hash on a remote SSH host (e.g., 955)."""
    q_cwd = shlex.quote(remote_cwd)
    q_gdir = shlex.quote(f"$HOME/.flowforge/shadow_git/{project_key}.git")
    script = (
        f"set -e; "
        f"GDIR={q_gdir}; "
        f"mkdir -p \"$GDIR\"; "
        f"[ -f \"$GDIR/HEAD\" ] || git --git-dir=\"$GDIR\" init --bare >/dev/null; "
        f"GIT_DIR=\"$GDIR\" GIT_WORK_TREE={q_cwd} GIT_INDEX_FILE=\"$GDIR/idx\" git add -A; "
        f"GIT_DIR=\"$GDIR\" GIT_WORK_TREE={q_cwd} GIT_INDEX_FILE=\"$GDIR/idx\" git write-tree"
    )
    res = _run_remote_ssh(remote_host, script, control_path=control_path)
    if res.returncode != 0:
        raise RuntimeError(f"远端 {remote_host} Shadow-Git 快照失败：{(res.stderr or res.stdout).strip()[:300]}")
    tree = res.stdout.strip().splitlines()[-1].strip()
    return ShadowSnapshot(
        snapshot_id=f"rsnap-{tree[:10]}",
        tree_hash=tree,
        location="remote",
        cwd=remote_cwd,
        remote_host=remote_host,
        created_at=_now_iso(),
        label=label,
    )


def evaluate_rewind_safety(
    *,
    target_snapshot: dict[str, Any],
    expected_post_tree: str | None = None,
    current_tree: str | None = None,
    remote_reachable: bool = True,
    ssh_audit_log: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """D5 Hard-Block Rewind Safety Check.

    NEVER silently discard code on:
    1) remote host unreachable;
    2) human edits diverged from recorded post-turn tree;
    3) unbound write SSH commands occurred since target_snapshot.created_at.
    """
    blockers: list[dict[str, str]] = []

    if target_snapshot.get("location") == "remote" and not remote_reachable:
        blockers.append(
            {
                "code": "remote_unreachable",
                "message": f"远端主机 `{target_snapshot.get('remote_host')}` 当前不可达，拒绝静默回撤以免对话历史与远端代码脱节。",
            }
        )

    if expected_post_tree and current_tree and expected_post_tree != current_tree:
        blockers.append(
            {
                "code": "human_edit_conflict",
                "message": (
                    f"工作区文件在上一轮结束后被外部修改（记录树 `{expected_post_tree[:10]}` != 当前树 `{current_tree[:10]}`），"
                    "请先手动保留改动或显式确认强制覆盖。"
                ),
            }
        )

    if ssh_audit_log and ssh_audit_log.is_file():
        since = str(target_snapshot.get("created_at") or "")
        entries = read_ssh_audit_entries(ssh_audit_log, since_iso=since or None)
        write_cmds = [e for e in entries if e.get("allowed") and e.get("is_write")]
        if write_cmds:
            sample = str(write_cmds[0].get("remote_cmd") or write_cmds[0].get("tool") or "ssh")[:120]
            blockers.append(
                {
                    "code": "unbound_write_ssh",
                    "message": (
                        f"自该检查点以来检测到 {len(write_cmds)} 条远端写操作 SSH 命令（如 `{sample}`），"
                        "本地回撤无法自动撤销远端副作用，已强拦截。"
                    ),
                }
            )

    if blockers and not force:
        return {
            "allowed": False,
            "hard_blocked": True,
            "blockers": blockers,
            "override_hint": "如需强制回撤（丢弃未追踪改动 / 忽略远端副作用），请显式传入 force=true 确认。",
        }

    return {
        "allowed": True,
        "hard_blocked": False,
        "forced": bool(blockers and force),
        "blockers": blockers,
    }
