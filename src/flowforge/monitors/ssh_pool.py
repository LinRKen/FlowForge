"""Batched remote probing over SSH with ControlMaster connection pooling."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .models import MAX_DIGEST_BYTES, MAX_LOG_READ_BYTES

# Remote Python snippet executed once per host per tick for all due monitors on that host.
_REMOTE_BATCH_SCRIPT = r"""
import glob as _glob
import json
import os
import subprocess
from pathlib import Path

payload = json.loads(__PAYLOAD_JSON__)
jobs = payload.get("jobs") or []
want_gpus = bool(payload.get("want_gpus"))
max_read = int(payload.get("max_log_read_bytes") or 65536)
max_cmd_bytes = int(payload.get("max_cmd_bytes") or 1536)

gpu_map = {}
gpu_err = None
if want_gpus:
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.used,memory.total,utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8,
        )
        if r.returncode == 0:
            for ln in r.stdout.strip().splitlines():
                parts = [p.strip() for p in ln.split(",")]
                if len(parts) >= 4 and parts[0].isdigit():
                    gpu_map[int(parts[0])] = {
                        "index": int(parts[0]),
                        "mem_used_mb": int(parts[1]) if parts[1].isdigit() else parts[1],
                        "mem_total_mb": int(parts[2]) if parts[2].isdigit() else parts[2],
                        "util_pct": int(parts[3]) if parts[3].isdigit() else parts[3],
                    }
        else:
            gpu_err = (r.stderr or r.stdout or f"rc={r.returncode}").strip()[:200]
    except Exception as exc:
        gpu_err = str(exc)[:200]

results = {}
for job in jobs:
    jid = str(job.get("id") or "")
    kind = str(job.get("kind") or "")
    if kind == "process_log":
        pid = job.get("pid")
        alive = None
        ps_info = ""
        if isinstance(pid, int) and pid > 0:
            try:
                rp = subprocess.run(["ps", "-p", str(pid), "-o", "pid=,stat=,etime="], capture_output=True, text=True, timeout=5)
                if rp.returncode == 0 and rp.stdout.strip():
                    alive = True
                    ps_info = rp.stdout.strip()
                else:
                    alive = False
            except Exception as exc:
                alive = False
                ps_info = f"ps_err:{exc}"
        lp = job.get("log_path")
        log_info = {"exists": False}
        if lp:
            p = Path(lp)
            if p.is_file():
                try:
                    st = p.stat()
                    prev_inode = job.get("prev_inode")
                    prev_offset = int(job.get("prev_offset") or 0)
                    inode = int(st.st_ino)
                    size = int(st.st_size)
                    mtime = float(st.st_mtime)
                    if prev_inode != inode or prev_offset < 0 or prev_offset > size:
                        start_off = max(0, size - max_read)
                        reset = True
                    else:
                        start_off = prev_offset
                        if (size - start_off) > max_read:
                            start_off = size - max_read
                        reset = False
                    delta_text = ""
                    if size > start_off:
                        with p.open("rb") as fh:
                            fh.seek(start_off)
                            chunk = fh.read(min(max_read, size - start_off))
                        delta_text = chunk.decode("utf-8", errors="replace")
                    tail_lines = [ln for ln in delta_text.splitlines() if ln.strip()][-12:]
                    log_info = {
                        "exists": True,
                        "inode": inode,
                        "offset": size,
                        "size": size,
                        "mtime": mtime,
                        "reset": reset,
                        "delta_bytes": max(0, size - start_off),
                        "delta_text": delta_text,
                        "tail_lines": tail_lines,
                    }
                except Exception as exc:
                    log_info = {"exists": True, "error": str(exc)[:200]}
        req_gpus = job.get("gpus") or []
        gpus_out = [gpu_map[g] for g in req_gpus if g in gpu_map]
        results[jid] = {
            "kind": "process_log",
            "alive": alive,
            "ps_info": ps_info,
            "log": log_info,
            "gpus": gpus_out,
            "gpu_err": gpu_err if req_gpus else None,
        }
    elif kind == "artifact":
        path_s = job.get("path")
        dir_s = job.get("dir")
        glob_pat = job.get("glob") or "*"
        if path_s:
            p = Path(path_s)
            if p.exists():
                st = p.stat()
                results[jid] = {
                    "kind": "artifact",
                    "exists": True,
                    "count": 1,
                    "size": int(st.st_size),
                    "mtime": float(st.st_mtime),
                    "samples": [p.name],
                }
            else:
                results[jid] = {"kind": "artifact", "exists": False, "count": 0, "size": 0, "mtime": None, "samples": []}
        elif dir_s:
            base = Path(dir_s)
            if base.is_dir():
                matches = sorted(_glob.glob(str(base / glob_pat)))
                valid = []
                latest_mtime = None
                total_size = 0
                min_b = int(job.get("min_bytes") or 0)
                for mpath in matches:
                    mp = Path(mpath)
                    if mp.is_file():
                        st = mp.stat()
                        if st.st_size >= min_b:
                            valid.append(mp.name)
                            total_size += int(st.st_size)
                            if latest_mtime is None or st.st_mtime > latest_mtime:
                                latest_mtime = float(st.st_mtime)
                results[jid] = {
                    "kind": "artifact",
                    "exists": len(valid) > 0,
                    "count": len(valid),
                    "size": total_size,
                    "mtime": latest_mtime,
                    "samples": valid[-8:],
                }
            else:
                results[jid] = {"kind": "artifact", "exists": False, "count": 0, "size": 0, "mtime": None, "samples": []}
    elif kind == "command":
        cmd = str(job.get("command") or "")
        cwd = job.get("cwd") or None
        tsec = min(15, max(2, int(job.get("timeout_sec") or 15)))
        try:
            rp = subprocess.run(
                ["/bin/bash", "-lc", cmd],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=tsec,
            )
            out = (rp.stdout or "").encode("utf-8")[:max_cmd_bytes].decode("utf-8", errors="ignore")
            err = (rp.stderr or "").encode("utf-8")[:512].decode("utf-8", errors="ignore")
            results[jid] = {"kind": "command", "rc": rp.returncode, "stdout": out, "stderr": err}
        except subprocess.TimeoutExpired:
            results[jid] = {"kind": "command", "rc": 124, "stdout": "", "stderr": f"timeout after {tsec}s"}
        except Exception as exc:
            results[jid] = {"kind": "command", "rc": 127, "stdout": "", "stderr": str(exc)[:200]}

print(json.dumps({"results": results}, ensure_ascii=False))
""".strip()


class SshProbePool:
    """Async SSH ControlMaster pool with strict concurrency & timeout caps."""

    def __init__(self, control_dir: Path, *, max_concurrency: int = 2) -> None:
        self.control_dir = Path(control_dir).expanduser().resolve()
        self.control_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.control_dir, 0o700)
        except OSError:
            pass
        self._max_concurrency = max(1, int(max_concurrency))
        self._sem: asyncio.Semaphore | None = None

    def _get_sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._max_concurrency)
        return self._sem

    def _control_path_for(self, host: str) -> str:
        # Keep socket path short (Unix socket limit is 108 bytes)
        digest = hashlib.sha1(host.encode("utf-8")).hexdigest()[:12]
        return str(self.control_dir / f"ctl-{digest}")

    def build_ssh_command(self, host: str, remote_cmd: str) -> list[str]:
        ctl = self._control_path_for(host)
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            "-o",
            "ControlMaster=auto",
            "-o",
            "ControlPersist=120",
            "-o",
            f"ControlPath={ctl}",
            host,
            remote_cmd,
        ]

    async def run_batched_remote_probe(
        self,
        host: str,
        jobs: list[dict[str, Any]],
        *,
        timeout_sec: float = 15.0,
    ) -> dict[str, Any]:
        """Run one batched Python probe script over a pooled SSH connection."""
        if not jobs:
            return {"results": {}}
        want_gpus = any(bool(j.get("gpus")) for j in jobs if j.get("kind") == "process_log")
        payload = {
            "jobs": jobs,
            "want_gpus": want_gpus,
            "max_log_read_bytes": MAX_LOG_READ_BYTES,
            "max_cmd_bytes": MAX_DIGEST_BYTES,
        }
        script = _REMOTE_BATCH_SCRIPT.replace("__PAYLOAD_JSON__", repr(json.dumps(payload, ensure_ascii=False)))
        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        remote_cmd = f"python3 -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\""
        cmd = self.build_ssh_command(host, remote_cmd)

        async with self._get_sem():
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                return {"ssh_error": f"SSH 探测超时（>{int(timeout_sec)}s）", "results": {}}

        stdout_s = (stdout_b or b"").decode("utf-8", errors="replace").strip()
        stderr_s = (stderr_b or b"").decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            err = stderr_s or stdout_s or f"ssh rc={proc.returncode}"
            return {"ssh_error": err[:300], "results": {}}

        lines = [ln for ln in stdout_s.splitlines() if ln.strip()]
        if not lines:
            return {"ssh_error": "远端探针返回空输出", "results": {}}
        try:
            parsed = json.loads(lines[-1])
            if isinstance(parsed, dict) and isinstance(parsed.get("results"), dict):
                return parsed
            return {"ssh_error": "远端探针返回结构异常", "results": {}}
        except json.JSONDecodeError as exc:
            return {"ssh_error": f"远端探针 JSON 解析失败：{exc}", "results": {}}
