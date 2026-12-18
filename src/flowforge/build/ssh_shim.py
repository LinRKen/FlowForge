"""S1 & Guardrail #3: Transparent SSH/SCP/RSYNC shims mounted inside bwrap."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DANGEROUS_REMOTE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm_root_or_home", re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(/|~|\$HOME)(\s|$)")),
    ("git_force_push", re.compile(r"\bgit\s+push\b[^\n]*(\s--force\b|\s-f\b|\s--force-with-lease\b|\s--delete\b)")),
    ("git_delete_remote_ref", re.compile(r"\bgit\s+push\b[^\n]*\s+:[A-Za-z0-9._/-]+")),
    ("disk_wipe", re.compile(r"\b(mkfs\.[a-z0-9]+|dd\s+if=/dev/zero|wipefs)\b")),
)


def parse_ssh_invocation(argv: list[str]) -> tuple[str | None, str]:
    """Extract (target_host, remote_command) from ssh argv (without argv[0])."""
    opts_with_arg = set("bcDEeFIiJLlmOopQRSWw")
    host: str | None = None
    cmd_parts: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if host is None:
            if tok == "--":
                i += 1
                if i < len(argv):
                    host = argv[i]
                    cmd_parts = argv[i + 1 :]
                break
            if tok.startswith("-") and len(tok) >= 2:
                flag = tok[1]
                if flag in opts_with_arg and len(tok) == 2:
                    i += 2
                    continue
                i += 1
                continue
            host = tok
            cmd_parts = argv[i + 1 :]
            break
        i += 1
    if host and "@" in host:
        host = host.split("@", 1)[1]
    return host, " ".join(cmd_parts).strip()


def validate_ssh_request(
    *,
    tool: str,
    argv: list[str],
    allowed_hosts: set[str],
    allowed_remote_cwd: str | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Evaluate S1 host allowlist & dangerous-command policy for ssh/scp/rsync."""
    meta: dict[str, Any] = {"tool": tool, "argv": argv}
    if tool == "ssh":
        host, remote_cmd = parse_ssh_invocation(argv)
        meta["host"] = host
        meta["remote_cmd"] = remote_cmd
        if not host:
            return False, "SSH 目标主机为空", meta
        if allowed_hosts and host not in allowed_hosts:
            return False, f"S1 沙盒拦截：目标主机 `{host}` 不在允许白名单 {sorted(allowed_hosts)} 中。", meta
        for pat_name, pat in DANGEROUS_REMOTE_PATTERNS:
            if pat.search(remote_cmd):
                return False, f"S1 沙盒拦截：远端命令触发高危规则 `{pat_name}`。", meta
        # Flag whether command likely mutates remote files (used by D5 rewind safety check)
        read_only_prefixes = ("ls", "cat", "head", "tail", "git status", "git log", "git diff", "nvidia-smi", "ps ", "df ", "du ")
        low = remote_cmd.lower().lstrip()
        meta["is_write"] = bool(remote_cmd and not any(low.startswith(p) for p in read_only_prefixes))
        return True, "ok", meta

    # scp / rsync: check host prefixes like `host:/path`
    found_hosts: list[str] = []
    for tok in argv:
        if tok.startswith("-"):
            continue
        m = re.match(r"^(?:[^@:/]+@)?([A-Za-z0-9._-]+):(.*)$", tok)
        if m:
            h = m.group(1)
            rpath = m.group(2)
            found_hosts.append(h)
            if allowed_hosts and h not in allowed_hosts:
                meta["host"] = h
                return False, f"S1 沙盒拦截：{tool} 目标主机 `{h}` 不在白名单中。", meta
            if allowed_remote_cwd and rpath.startswith("/") and not rpath.startswith(allowed_remote_cwd):
                # Allow reading from shared data roots, block writing outside remote_cwd if target is last arg
                if tok == argv[-1]:
                    return False, f"S1 沙盒拦截：{tool} 禁止写入项目目录 `{allowed_remote_cwd}` 之外的路径 `{rpath}`。", meta
    meta["hosts"] = found_hosts
    meta["is_write"] = True
    return True, "ok", meta


def probe_remote_bwrap(host: str, *, timeout: float = 5.0) -> bool:
    """Auto-probe whether a remote SSH host supports unprivileged bwrap."""
    real_ssh = shutil.which("ssh") or "/usr/bin/ssh"
    try:
        res = subprocess.run(
            [
                real_ssh,
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=4",
                host,
                "command -v bwrap >/dev/null 2>&1 && bwrap --ro-bind / / --dev /dev --proc /proc -- /bin/true",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.returncode == 0
    except Exception:
        return False


def wrap_remote_cmd_with_bwrap(
    remote_cmd: str,
    *,
    remote_cwd: str,
    extra_writable_dirs: list[str] | None = None,
) -> str:
    """Wrap a remote shell command in remote bwrap (ro root, rw project + outputs + /dev/nvidia*)."""
    binds = [
        "bwrap",
        "--ro-bind", "/", "/",
        "--dev-bind", "/dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--bind", remote_cwd, remote_cwd,
    ]
    for extra in extra_writable_dirs or []:
        if extra and extra != remote_cwd:
            binds.extend(["--bind", extra, extra])
    binds.extend(["--chdir", remote_cwd, "--", "/bin/bash", "-lc", remote_cmd])
    return " ".join(shlex.quote(tok) for tok in binds)


def generate_ssh_shims(
    shim_dir: Path,
    *,
    allowed_hosts: list[str],
    allowed_remote_cwd: str | None = None,
    audit_log_path: Path | None = None,
    remote_bwrap_hosts: set[str] | None = None,
) -> dict[str, Path]:
    """Generate transparent ssh/scp/rsync shim executables for Guardrail #3 --ro-bind over /usr/bin/*."""
    sdir = Path(shim_dir).expanduser().resolve()
    sdir.mkdir(parents=True, exist_ok=True)
    cfg_file = sdir / "shim_policy.json"
    cfg_file.write_text(
        json.dumps(
            {
                "allowed_hosts": sorted(set(h.strip() for h in allowed_hosts if h and h.strip())),
                "allowed_remote_cwd": allowed_remote_cwd or "",
                "audit_log_path": str(audit_log_path) if audit_log_path else "",
                "remote_bwrap_hosts": sorted(remote_bwrap_hosts or set()),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    real_bins = {
        "ssh": shutil.which("ssh") or "/usr/bin/ssh",
        "scp": shutil.which("scp") or "/usr/bin/scp",
        "rsync": shutil.which("rsync") or "/usr/bin/rsync",
    }

    # The shim itself runs inside bwrap where /usr/bin/ssh is bind-mounted to this shim,
    # so we bind-mount the original real binary at /tmp/.ffa-real-bin/<tool> (ro-bind) inside bwrap!
    shim_paths: dict[str, Path] = {}
    for tool in ("ssh", "scp", "rsync"):
        real_in_sandbox = f"/tmp/.ffa-real-bin/{tool}"
        fallback_real = real_bins[tool]
        script = f"""#!/usr/bin/env python3
import json, os, re, shlex, sys
from datetime import datetime, timezone
from pathlib import Path

POLICY = json.loads(Path({str(cfg_file)!r}).read_text(encoding="utf-8"))
TOOL = {tool!r}
REAL_BIN = {real_in_sandbox!r} if os.path.exists({real_in_sandbox!r}) else {fallback_real!r}

DANGEROUS = [
    ("rm_root_or_home", re.compile(r"\\brm\\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\\s+(/|~|\\$HOME)(\\s|$)")),
    ("git_force_push", re.compile(r"\\bgit\\s+push\\b[^\\n]*(\\s--force\\b|\\s-f\\b|\\s--force-with-lease\\b|\\s--delete\\b)")),
    ("git_delete_remote_ref", re.compile(r"\\bgit\\s+push\\b[^\\n]*\\s+:[A-Za-z0-9._/-]+")),
    ("disk_wipe", re.compile(r"\\b(mkfs\\.[a-z0-9]+|dd\\s+if=/dev/zero|wipefs)\\b")),
]

def audit(rec):
    lp = POLICY.get("audit_log_path")
    if not lp:
        return
    try:
        Path(lp).parent.mkdir(parents=True, exist_ok=True)
        rec["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with open(lp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\\n")
    except OSError:
        pass

argv = sys.argv[1:]
allowed_hosts = set(POLICY.get("allowed_hosts") or [])
allowed_cwd = POLICY.get("allowed_remote_cwd") or ""

if TOOL == "ssh":
    opts_with_arg = set("bcDEeFIiJLlmOopQRSWw")
    host = None
    cmd_idx = len(argv)
    i = 0
    while i < len(argv):
        t = argv[i]
        if t == "--":
            i += 1
            if i < len(argv):
                host = argv[i]
                cmd_idx = i + 1
            break
        if t.startswith("-") and len(t) >= 2:
            if t[1] in opts_with_arg and len(t) == 2:
                i += 2
                continue
            i += 1
            continue
        host = t
        cmd_idx = i + 1
        break
    clean_host = host.split("@", 1)[1] if (host and "@" in host) else host
    remote_cmd = " ".join(argv[cmd_idx:]).strip()
    if not clean_host or (allowed_hosts and clean_host not in allowed_hosts):
        msg = f"S1 沙盒拦截：SSH 主机 {{clean_host!r}} 不在允许白名单 {{sorted(allowed_hosts)}} 中。"
        audit({{"tool": TOOL, "host": clean_host, "remote_cmd": remote_cmd, "allowed": False, "reason": msg}})
        sys.stderr.write(msg + "\\n")
        sys.exit(126)
    for pname, pat in DANGEROUS:
        if pat.search(remote_cmd):
            msg = f"S1 沙盒拦截：远端命令触发高危规则 {{pname}}。"
            audit({{"tool": TOOL, "host": clean_host, "remote_cmd": remote_cmd, "allowed": False, "reason": msg}})
            sys.stderr.write(msg + "\\n")
            sys.exit(126)
    low = remote_cmd.lower().lstrip()
    ro_prefixes = ("ls", "cat", "head", "tail", "git status", "git log", "git diff", "nvidia-smi", "ps ", "df ", "du ")
    is_write = bool(remote_cmd and not any(low.startswith(p) for p in ro_prefixes))
    audit({{"tool": TOOL, "host": clean_host, "remote_cmd": remote_cmd[:400], "allowed": True, "is_write": is_write}})
    exec_argv = [REAL_BIN] + argv
    os.execv(REAL_BIN, exec_argv)
else:
    for tok in argv:
        if tok.startswith("-"):
            continue
        m = re.match(r"^(?:[^@:/]+@)?([A-Za-z0-9._-]+):(.*)$", tok)
        if m:
            h, rpath = m.group(1), m.group(2)
            if allowed_hosts and h not in allowed_hosts:
                msg = f"S1 沙盒拦截：{{TOOL}} 主机 {{h!r}} 不在白名单中。"
                audit({{"tool": TOOL, "host": h, "path": rpath, "allowed": False, "reason": msg}})
                sys.stderr.write(msg + "\\n")
                sys.exit(126)
            if allowed_cwd and rpath.startswith("/") and not rpath.startswith(allowed_cwd) and tok == argv[-1]:
                msg = f"S1 沙盒拦截：{{TOOL}} 禁止写入项目目录 {{allowed_cwd}} 之外的路径 {{rpath}}。"
                audit({{"tool": TOOL, "host": h, "path": rpath, "allowed": False, "reason": msg}})
                sys.stderr.write(msg + "\\n")
                sys.exit(126)
    audit({{"tool": TOOL, "argv": argv[:12], "allowed": True, "is_write": True}})
    os.execv(REAL_BIN, [REAL_BIN] + argv)
"""
        sp = sdir / tool
        sp.write_text(script, encoding="utf-8")
        sp.chmod(sp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        shim_paths[tool] = sp
    return shim_paths


def read_ssh_audit_entries(audit_log_path: Path, *, since_iso: str | None = None) -> list[dict[str, Any]]:
    if not audit_log_path or not audit_log_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in audit_log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except json.JSONDecodeError:
            continue
        if since_iso and str(rec.get("ts") or "") < since_iso:
            continue
        out.append(rec)
    return out
