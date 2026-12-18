"""S2 Managed Long-Lived Local Background Process Manager (`ffa-bg`)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class BackgroundProcessManager:
    """Runs & tracks long-lived local background services outside bwrap --die-with-parent (S2)."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.state_dir / "bg_processes.json"
        self.logs_dir = self.state_dir / "bg_logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.state_file.is_file():
            return {}
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)

    def start(
        self,
        *,
        name: str,
        command: str,
        cwd: Path | str,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        cmd = str(command or "").strip()
        if not cmd:
            raise ValueError("后台服务 command 不能为空。")
        work_dir = Path(cwd).expanduser().resolve()
        if not work_dir.is_dir():
            raise ValueError(f"工作目录不存在：{work_dir}")
        proc_id = f"bg-{uuid.uuid4().hex[:8]}"
        log_file = self.logs_dir / f"{proc_id}.log"
        fh = open(log_file, "ab")
        try:
            proc = subprocess.Popen(
                ["/bin/bash", "-lc", cmd],
                cwd=str(work_dir),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            fh.close()

        rec = {
            "id": proc_id,
            "name": str(name or proc_id).strip(),
            "command": cmd,
            "cwd": str(work_dir),
            "project_id": project_id or "",
            "pid": proc.pid,
            "log_file": str(log_file),
            "started_at": _now_iso(),
            "stopped_at": None,
            "status": "running",
        }
        with self._lock:
            data = self._load()
            data[proc_id] = rec
            self._save(data)
        return dict(rec)

    def list_processes(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load()
            changed = False
            items: list[dict[str, Any]] = []
            for pid_key, rec in data.items():
                alive = _pid_alive(int(rec.get("pid") or 0))
                if rec.get("status") == "running" and not alive:
                    rec["status"] = "exited"
                    rec["stopped_at"] = rec.get("stopped_at") or _now_iso()
                    changed = True
                if project_id and rec.get("project_id") != project_id:
                    continue
                items.append({**rec, "alive": alive})
            if changed:
                self._save(data)
            items.sort(key=lambda r: r.get("started_at", ""), reverse=True)
            return items

    def read_logs(self, proc_id: str, *, tail_lines: int = 120) -> str:
        with self._lock:
            rec = self._load().get(proc_id)
        if not rec:
            raise FileNotFoundError(f"未找到后台服务：{proc_id}")
        lf = Path(rec["log_file"])
        if not lf.is_file():
            return ""
        lines = lf.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max(1, int(tail_lines)) :])

    def stop(self, proc_id: str) -> dict[str, Any]:
        with self._lock:
            data = self._load()
            rec = data.get(proc_id)
            if not rec:
                raise FileNotFoundError(f"未找到后台服务：{proc_id}")
            pid = int(rec.get("pid") or 0)
            if _pid_alive(pid):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except OSError:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
            rec["status"] = "stopped"
            rec["stopped_at"] = _now_iso()
            data[proc_id] = rec
            self._save(data)
            return dict(rec)
