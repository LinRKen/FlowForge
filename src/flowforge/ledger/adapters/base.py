"""Base interface and shared helpers for native harness adapters."""

from __future__ import annotations

import os
import shutil
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from ..ledger import compute_turn_key
from ..models import CanonicalTurn, HarnessBinding


def render_assistant_with_tools(turn: CanonicalTurn) -> str:
    """Format assistant text with D1 status annotation + D2 tool evidence / normalized tool summary."""
    body = turn.assistant_text.strip()
    parts: list[str] = []
    if body:
        parts.append(body)
    if turn.tool_evidence:
        ev_lines: list[str] = []
        for ev in turn.tool_evidence[:16]:
            if not isinstance(ev, dict):
                continue
            kind = str(ev.get("kind") or "")
            if kind == "file_change" and ev.get("path"):
                ev_lines.append(f"  - 文件变更: `{ev['path']}`")
            elif kind == "command" and ev.get("command"):
                rc = ev.get("exit_code")
                rc_s = f"exit={rc}" if rc is not None else str(ev.get("state") or "done")
                ev_lines.append(f"  - 命令: `{str(ev['command'])[:160]}` ({rc_s})")
        if ev_lines:
            parts.append("[关键行动证据]\n" + "\n".join(ev_lines))
    elif turn.tool_summary.strip():
        parts.append(f"[执行摘要: {turn.tool_summary.strip()}]")

    st = str(turn.status or "completed").strip().lower()
    if st in ("interrupted", "interrupted_or_unknown"):
        parts.append("[状态: 未完成/已中断，仅供参考和收拾残局]")
    elif st == "failed":
        err = f"（{turn.error[:180]}）" if turn.error else ""
        parts.append(f"[状态: 执行失败{err}]")
    return "\n\n".join(parts)


def resolve_binary(binary: str) -> str | None:
    if os.path.sep in binary or "/" in binary:
        p = Path(os.path.expanduser(binary))
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    extra_path = f"{Path.home() / '.local' / 'bin'}:/usr/local/bin:{os.environ.get('PATH', '')}"
    return shutil.which(binary, path=extra_path)


def format_delta_block(turns: list[CanonicalTurn]) -> str:
    lines = ["<synced-history-delta>"]
    for t in turns:
        st = str(t.status or "completed").strip().lower()
        st_note = " [已中断]" if st in ("interrupted", "interrupted_or_unknown") else (" [执行失败]" if st == "failed" else "")
        lines.append(f"### Turn {t.seq} ({t.origin_harness}){st_note}")
        lines.append(f"User: {t.user_text.strip()}")
        lines.append(f"Assistant: {render_assistant_with_tools(t)}")
    lines.append("</synced-history-delta>")
    return "\n".join(lines)


class HarnessAdapter(ABC):
    def __init__(self, profile_name: str, profile_cfg: dict[str, Any]) -> None:
        self.profile_name = profile_name
        self.cfg = profile_cfg

    @property
    def binary(self) -> str:
        return str(self.cfg.get("binary", self.profile_name))

    @abstractmethod
    def read_delta(self, binding: HarnessBinding, cwd: str) -> list[dict[str, Any]]:
        """Read unseen native turns after binding.native_cursor, skipping injected_keys, and update cursor."""

    @abstractmethod
    def write_delta(
        self,
        binding: HarnessBinding,
        turns: list[CanonicalTurn],
        cwd: str,
        *,
        eager: bool = False,
        workspace_root: Path | None = None,
    ) -> None:
        """Write delta turns into the target platform's native history without duplicating existing turns."""

    @abstractmethod
    def create_cold_session(
        self,
        project_name: str,
        cwd: str,
        turns: list[CanonicalTurn],
        *,
        eager: bool = False,
        workspace_root: Path | None = None,
    ) -> HarnessBinding:
        """Create a brand-new native session and optionally seed initial turns."""

    @abstractmethod
    def build_tui_cmd(
        self,
        binding: HarnessBinding,
        cwd: str,
        workspace_root: Path,
    ) -> tuple[list[str], dict[str, str]]:
        """Return (argv, env_overrides) to launch the interactive native TUI."""

    def check_lock(self, binding: HarnessBinding) -> tuple[bool, str]:
        return True, "ok"

    def check_env(self, workspace_root: Path) -> tuple[bool, str]:
        resolved = resolve_binary(self.binary)
        if not resolved:
            return False, f"CLI binary {self.binary!r} not found (adapter ready when installed)"
        return True, f"ok ({resolved})"

    @staticmethod
    def turn_fingerprint(user_text: str, assistant_text: str) -> str:
        return compute_turn_key(user_text, assistant_text)
