"""Reserved adapter for DeepSeek official harness (`dsh`) event-sourced session.jsonl (compression=none)."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from ..ledger import compute_turn_key
from ..models import CanonicalTurn, HarnessBinding, now_utc_iso
from .base import HarnessAdapter, render_assistant_with_tools, resolve_binary


class DeepSeekDshAdapter(HarnessAdapter):
    @property
    def dsh_home(self) -> Path:
        raw = os.environ.get("DSH_HOME") or str(self.cfg.get("dsh_home", "~/.deepseek-harness"))
        return Path(os.path.expanduser(raw)).resolve()

    def _session_path(self, binding_or_sid: HarnessBinding | str) -> Path:
        if isinstance(binding_or_sid, HarnessBinding):
            if binding_or_sid.native_path:
                return Path(binding_or_sid.native_path)
            sid = binding_or_sid.session_id
        else:
            sid = binding_or_sid
        return self.dsh_home / "sessions" / sid / "session.jsonl"

    def read_delta(self, binding: HarnessBinding, cwd: str) -> list[dict[str, Any]]:
        spath = self._session_path(binding)
        if not spath.exists():
            return []
        binding.native_path = str(spath)
        all_lines = [ln for ln in spath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        seen = int(binding.native_cursor.get("line_count", 0))
        if seen >= len(all_lines):
            return []

        injected = set(binding.injected_keys)
        out_turns: list[dict[str, Any]] = []
        cur_user: str | None = None
        cur_ts: str = ""

        for raw in all_lines[seen:]:
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if ev.get("type") != "message.append":
                continue
            role = ev.get("role")
            content = str(ev.get("content", "")).strip()
            if not content:
                continue
            if role == "user":
                cur_user = content
                cur_ts = str(ev.get("timestamp") or now_utc_iso())
            elif role == "assistant" and cur_user is not None:
                fp = compute_turn_key(cur_user, content)
                if fp not in injected:
                    out_turns.append(
                        {
                            "turn_id": str(ev.get("turn_id") or uuid.uuid4()),
                            "ts": str(ev.get("timestamp") or cur_ts or now_utc_iso()),
                            "user_text": cur_user,
                            "assistant_text": content,
                            "tool_summary": "",
                            "native_refs": {"dsh_session_id": binding.session_id},
                        }
                    )
                cur_user = None

        binding.native_cursor["line_count"] = len(all_lines)
        return out_turns

    def write_delta(
        self,
        binding: HarnessBinding,
        turns: list[CanonicalTurn],
        cwd: str,
        *,
        eager: bool = False,
        workspace_root: Path | None = None,
    ) -> None:
        if not turns:
            return
        spath = self._session_path(binding)
        spath.parent.mkdir(parents=True, exist_ok=True)
        existing_lines = [ln for ln in spath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()] if spath.exists() else []
        if not existing_lines:
            header = {
                "type": "session.header",
                "session_id": binding.session_id,
                "cwd": cwd,
                "compression": str(self.cfg.get("compression", "none")),
                "created_at": now_utc_iso(),
            }
            existing_lines = [json.dumps(header, ensure_ascii=False)]
            spath.write_text(existing_lines[0] + "\n", encoding="utf-8", newline="\n")

        records: list[dict[str, Any]] = []
        fps: list[str] = []
        for t in turns:
            ts = t.ts or now_utc_iso()
            u_text = t.user_text.strip()
            a_text = render_assistant_with_tools(t)
            records.append(
                {
                    "type": "message.append",
                    "turn_id": t.turn_id,
                    "role": "user",
                    "content": u_text,
                    "timestamp": ts,
                }
            )
            records.append(
                {
                    "type": "message.append",
                    "turn_id": t.turn_id,
                    "role": "assistant",
                    "content": a_text,
                    "timestamp": ts,
                }
            )
            fps.append(compute_turn_key(u_text, a_text))

        with open(spath, "a", encoding="utf-8", newline="\n") as fh:
            for r in records:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

        binding.native_path = str(spath)
        binding.native_cursor["line_count"] = len(existing_lines) + len(records)
        for fp in fps:
            if fp not in binding.injected_keys:
                binding.injected_keys.append(fp)
        binding.synced_up_to_seq = max(binding.synced_up_to_seq, turns[-1].seq)

    def create_cold_session(
        self,
        project_name: str,
        cwd: str,
        turns: list[CanonicalTurn],
        *,
        eager: bool = False,
        workspace_root: Path | None = None,
    ) -> HarnessBinding:
        sid = str(uuid.uuid4())
        spath = self._session_path(sid)
        spath.parent.mkdir(parents=True, exist_ok=True)
        header = {
            "type": "session.header",
            "session_id": sid,
            "project": project_name,
            "cwd": cwd,
            "compression": str(self.cfg.get("compression", "none")),
            "created_at": now_utc_iso(),
        }
        spath.write_text(json.dumps(header, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        binding = HarnessBinding(session_id=sid, native_path=str(spath), native_cursor={"line_count": 1})
        if turns:
            self.write_delta(binding, turns, cwd, eager=eager, workspace_root=workspace_root)
        return binding

    def build_tui_cmd(
        self,
        binding: HarnessBinding,
        cwd: str,
        workspace_root: Path,
    ) -> tuple[list[str], dict[str, str]]:
        binary = resolve_binary(self.binary) or self.binary
        return [binary, "--resume", binding.session_id], {"DSH_HOME": str(self.dsh_home)}
