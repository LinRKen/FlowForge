"""Deterministic verification gates & 3-strike circuit breaker for Build (B5)."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


@dataclass(frozen=True)
class VerificationCommandResult:
    """Result of one deterministic verification command."""

    command: str
    returncode: int
    passed: bool
    duration_seconds: float
    stdout_tail: str
    stderr_tail: str
    timed_out: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "returncode": self.returncode,
            "passed": self.passed,
            "duration_seconds": self.duration_seconds,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "timed_out": self.timed_out,
        }


@dataclass(frozen=True)
class VerificationGateResult:
    """Aggregate result of running all configured verification commands."""

    passed: bool
    cwd: str
    results: tuple[VerificationCommandResult, ...]
    ran_at: str
    consecutive_failures: int = 0
    circuit_open: bool = False
    max_consecutive_failures: int = 3

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "cwd": self.cwd,
            "results": [r.as_dict() for r in self.results],
            "ran_at": self.ran_at,
            "consecutive_failures": self.consecutive_failures,
            "circuit_open": self.circuit_open,
            "max_consecutive_failures": self.max_consecutive_failures,
        }


@dataclass
class CircuitBreakerState:
    """Tracks consecutive verification failures per thread/worktree."""

    key: str
    consecutive_failures: int = 0
    max_failures: int = 3
    last_failed_at: str | None = None
    last_summary: str = ""

    @property
    def is_open(self) -> bool:
        return self.consecutive_failures >= self.max_failures

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "consecutive_failures": self.consecutive_failures,
            "max_failures": self.max_failures,
            "circuit_open": self.is_open,
            "last_failed_at": self.last_failed_at,
            "last_summary": self.last_summary,
        }


def _clip_tail(text: str, max_chars: int = 1800) -> str:
    cleaned = str(text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return "[...truncated...]\n" + cleaned[-max_chars:]


def run_verification_gate(
    commands: Sequence[str],
    *,
    cwd: Path | str,
    timeout_seconds: float = 180.0,
    env_extra: dict[str, str] | None = None,
    stop_on_first_failure: bool = True,
) -> VerificationGateResult:
    """Execute deterministic verification commands (pytest/lint/git checks) before commit/merge."""
    work_dir = Path(cwd).expanduser().resolve()
    ran_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    clean_cmds = [str(c).strip() for c in commands if isinstance(c, str) and str(c).strip()]
    if not clean_cmds:
        return VerificationGateResult(passed=True, cwd=str(work_dir), results=(), ran_at=ran_at)

    env = os.environ.copy()
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin:{env.get('PATH', '')}"
    if env_extra:
        env.update(env_extra)

    outcomes: list[VerificationCommandResult] = []
    all_passed = True
    for cmd in clean_cmds:
        t0 = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.run(
                ["bash", "-lc", cmd],
                cwd=str(work_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )
            rc = proc.returncode
            out_tail = _clip_tail(proc.stdout)
            err_tail = _clip_tail(proc.stderr)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            rc = 124
            out_raw = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err_raw = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            out_tail = _clip_tail(out_raw)
            err_tail = _clip_tail(f"{err_raw}\n[verification timeout after {timeout_seconds}s]".strip())
        dt = round(max(0.0, time.monotonic() - t0), 2)
        ok = (rc == 0) and not timed_out
        outcomes.append(
            VerificationCommandResult(
                command=cmd,
                returncode=rc,
                passed=ok,
                duration_seconds=dt,
                stdout_tail=out_tail,
                stderr_tail=err_tail,
                timed_out=timed_out,
            )
        )
        if not ok:
            all_passed = False
            if stop_on_first_failure:
                break

    return VerificationGateResult(
        passed=all_passed,
        cwd=str(work_dir),
        results=tuple(outcomes),
        ran_at=ran_at,
    )


def format_verification_feedback(result: VerificationGateResult) -> str:
    """Format a compact append-only error digest to feed back into the same thread (preserving KV-Cache)."""
    if result.passed:
        return "自动验收门禁全部通过。"
    lines = [
        f"[Build 自动验收门禁未通过 · 第 {result.consecutive_failures}/{result.max_consecutive_failures} 次连续失败]",
        "请基于以下报错直接修复代码（修复后将重新触发验收）：",
    ]
    for item in result.results:
        if item.passed:
            continue
        lines.append(f"- 命令: `{item.command}` (exit={item.returncode}, {item.duration_seconds}s)")
        body = item.stderr_tail or item.stdout_tail
        if body:
            lines.append("```text")
            lines.append(body)
            lines.append("```")
    if result.circuit_open:
        lines.append(
            f"已连续失败 {result.consecutive_failures} 次，触发自动熔断暂停——已通知用户介入检查，禁止继续自动合并。"
        )
    return "\n".join(lines)


class VerificationTracker:
    """Persistent 3-strike circuit breaker tracker per Build thread/worktree."""

    def __init__(self, state_file: Path, *, default_max_failures: int = 3) -> None:
        self.state_file = Path(state_file).expanduser().resolve()
        self.default_max_failures = max(1, int(default_max_failures))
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
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)

    def get_state(self, key: str, *, max_failures: int | None = None) -> CircuitBreakerState:
        limit = max(1, int(max_failures or self.default_max_failures))
        with self._lock:
            row = self._load().get(key) or {}
            return CircuitBreakerState(
                key=key,
                consecutive_failures=int(row.get("consecutive_failures") or 0),
                max_failures=limit,
                last_failed_at=row.get("last_failed_at"),
                last_summary=str(row.get("last_summary") or ""),
            )

    def reset(self, key: str) -> CircuitBreakerState:
        with self._lock:
            data = self._load()
            data.pop(key, None)
            self._save(data)
        return CircuitBreakerState(key=key, consecutive_failures=0, max_failures=self.default_max_failures)

    def record_and_evaluate(
        self,
        key: str,
        gate_result: VerificationGateResult,
        *,
        max_failures: int | None = None,
    ) -> VerificationGateResult:
        limit = max(1, int(max_failures or self.default_max_failures))
        with self._lock:
            data = self._load()
            if gate_result.passed:
                data.pop(key, None)
                self._save(data)
                return VerificationGateResult(
                    passed=True,
                    cwd=gate_result.cwd,
                    results=gate_result.results,
                    ran_at=gate_result.ran_at,
                    consecutive_failures=0,
                    circuit_open=False,
                    max_consecutive_failures=limit,
                )
            prev = data.get(key) or {}
            fails = int(prev.get("consecutive_failures") or 0) + 1
            failed_cmds = [r.command for r in gate_result.results if not r.passed]
            data[key] = {
                "consecutive_failures": fails,
                "max_failures": limit,
                "last_failed_at": gate_result.ran_at,
                "last_summary": "; ".join(failed_cmds)[:300],
            }
            self._save(data)
            return VerificationGateResult(
                passed=False,
                cwd=gate_result.cwd,
                results=gate_result.results,
                ran_at=gate_result.ran_at,
                consecutive_failures=fails,
                circuit_open=fails >= limit,
                max_consecutive_failures=limit,
            )
