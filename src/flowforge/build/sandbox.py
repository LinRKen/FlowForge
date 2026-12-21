"""S0-S4 Single-Layer Bubblewrap (bwrap) Sandbox Engine for FlowForge Build."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .ssh_shim import generate_ssh_shims

# Guardrail #5: mount ONLY the active harness's own state directory
HARNESS_STATE_DIRS: dict[str, tuple[str, ...]] = {
    "agy": ("~/.gemini/antigravity-cli", "~/.gemini/antigravity"),
    "codex": ("~/.codex",),
    "deepseek-codex": ("~/.codex",),
    "claude": ("~/.claude", "~/.claude.json"),
    "deepseek-cc": ("~/.claude", "~/.claude.json"),
    "kimi": ("~/.kimi",),
    "deepseek": ("~/.dsh",),
    "deepseek_dsh": ("~/.dsh",),
}

STRICT_HIDDEN_PATHS: tuple[str, ...] = (
    "~/.ssh",
    "~/.aws",
    "~/.gnupg",
    "~/.config/gcloud",
    "/mnt/c",
)


@dataclass
class SandboxPolicy:
    tier: str = "workspace"  # "workspace" | "strict" | "host"
    cwd: Path = field(default_factory=Path.cwd)
    writable_workspace: bool = True
    harness: str = "agy"
    vault_dir: Path | None = None
    worktree_git_common_dir: Path | None = None
    extra_writable_roots: list[str] = field(default_factory=list)
    allowed_ssh_hosts: list[str] = field(default_factory=list)
    allowed_remote_cwd: str | None = None
    ssh_shim_dir: Path | None = None
    ssh_audit_log: Path | None = None
    unshare_pid: bool = True
    die_with_parent: bool = True


_BWRAP_CACHE: dict[str, bool] = {}


def is_bwrap_available(*, check_pid_ns: bool = False) -> bool:
    key = "pid" if check_pid_ns else "basic"
    if key in _BWRAP_CACHE:
        return _BWRAP_CACHE[key]
    bwrap = shutil.which("bwrap")
    if not bwrap:
        _BWRAP_CACHE[key] = False
        return False
    cmd = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    if check_pid_ns:
        cmd.append("--unshare-pid")
    cmd.extend(["--", "/bin/true"])
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=5)
        ok = res.returncode == 0
    except Exception:
        ok = False
    _BWRAP_CACHE[key] = ok
    return ok


def detect_git_common_dir(cwd: Path) -> Path | None:
    """When cwd is a git worktree, return the main repo's .git common dir so git commits work inside bwrap."""
    git_entry = cwd / ".git"
    if not git_entry.is_file():
        return None
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            p = Path(res.stdout.strip())
            return p.resolve() if p.is_absolute() else (cwd / p).resolve()
    except Exception:
        pass
    return None


def build_bwrap_argv(policy: SandboxPolicy, inner_cmd: list[str]) -> list[str]:
    """Construct the S0 single-layer bwrap argv wrapping `inner_cmd`."""
    bwrap = shutil.which("bwrap") or "/usr/bin/bwrap"
    cwd = Path(policy.cwd).expanduser().resolve()
    tier = (policy.tier or "workspace").strip().lower()
    if tier == "host":
        return list(inner_cmd)

    args: list[str] = [
        bwrap,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
    ]
    if policy.die_with_parent:
        args.append("--die-with-parent")
    if policy.unshare_pid and is_bwrap_available(check_pid_ns=True):
        args.append("--unshare-pid")
    if not policy.writable_workspace:
        args.extend(["--ro-bind", str(cwd), str(cwd)])

    # S3 strict tier: mask sensitive host credentials & Windows /mnt/c mount
    if tier == "strict":
        for raw_hidden in STRICT_HIDDEN_PATHS:
            hp = Path(os.path.expanduser(raw_hidden))
            if hp.is_dir():
                args.extend(["--tmpfs", str(hp)])

    # Collect writable bind mounts (cwd + worktree git common dir + vault + active harness state + extra roots)
    rw_paths: list[Path] = [cwd] if policy.writable_workspace else []
    git_common = (policy.worktree_git_common_dir or detect_git_common_dir(cwd)) if policy.writable_workspace else None
    if git_common and git_common.exists():
        rw_paths.append(git_common)
    if policy.vault_dir and Path(policy.vault_dir).exists():
        rw_paths.append(Path(policy.vault_dir).expanduser().resolve())

    # Guardrail #5: mount ONLY the active harness's own state dir (never cross-mount another harness)
    h_norm = (policy.harness or "agy").strip().lower()
    for raw_state in HARNESS_STATE_DIRS.get(h_norm, ()):
        sp = Path(os.path.expanduser(raw_state))
        if sp.exists():
            rw_paths.append(sp)

    for extra in policy.extra_writable_roots:
        ep = Path(os.path.expanduser(extra)).resolve()
        if ep.exists():
            rw_paths.append(ep)

    if policy.ssh_audit_log:
        audit_parent = Path(policy.ssh_audit_log).expanduser().resolve().parent
        audit_parent.mkdir(parents=True, exist_ok=True)
        rw_paths.append(audit_parent)

    seen: set[str] = set()
    for p in rw_paths:
        s = str(p)
        if s in seen or s == "/":
            continue
        seen.add(s)
        args.extend(["--bind", s, s])

    # Guardrail #3: transparently override /usr/bin/ssh, scp, rsync inside bwrap
    if policy.ssh_shim_dir is not None:
        sdir_resolved = Path(policy.ssh_shim_dir).expanduser().resolve()
        shims = generate_ssh_shims(
            sdir_resolved,
            allowed_hosts=policy.allowed_ssh_hosts,
            allowed_remote_cwd=policy.allowed_remote_cwd,
            audit_log_path=policy.ssh_audit_log,
        )
        # Ensure shim policy dir is readable even when located under host /tmp (masked by --tmpfs /tmp)
        args.extend(["--ro-bind", str(sdir_resolved), str(sdir_resolved)])
        args.extend(["--dir", "/tmp/.ffa-real-bin"])
        for tool, shim_path in shims.items():
            real_path = shutil.which(tool)
            if real_path and os.path.exists(real_path):
                args.extend(["--ro-bind", real_path, f"/tmp/.ffa-real-bin/{tool}"])
                args.extend(["--ro-bind", str(shim_path), real_path])

    args.extend(["--chdir", str(cwd), "--"])
    args.extend(inner_cmd)
    return args


def build_sandbox_runner_hooks(policy: SandboxPolicy) -> dict[str, Any]:
    """Return runner kwargs (`command_wrapper`, `no_server`, `sandbox_meta`) honoring S0 + Guardrail #1."""
    tier = (policy.tier or "workspace").strip().lower()
    if tier == "host" or not is_bwrap_available():
        return {
            "command_wrapper": None,
            "no_server": False,
            "sandbox_meta": {
                "active": False,
                "tier": tier,
                "bwrap_available": is_bwrap_available(),
                "warning": "当前运行在 Host 无沙盒模式" if tier == "host" else "宿主机未检测到可用 bwrap",
            },
        }

    def _wrap(cmd: list[str]) -> list[str]:
        return build_bwrap_argv(policy, cmd)

    return {
        "command_wrapper": _wrap,
        # Guardrail #1: AGY MUST use --no-server inside bwrap so it doesn't attach to an outer language server!
        "no_server": (policy.harness or "").strip().lower() == "agy",
        "sandbox_meta": {
            "active": True,
            "tier": tier,
            "bwrap_available": True,
            "unshare_pid": bool(policy.unshare_pid and is_bwrap_available(check_pid_ns=True)),
            "no_server_enforced": (policy.harness or "").strip().lower() == "agy",
        },
    }
