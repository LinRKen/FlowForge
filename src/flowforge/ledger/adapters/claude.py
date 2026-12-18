"""Claude Code native JSONL adapter (also serves deepseek-cc Anthropic endpoint)."""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from ..ledger import compute_turn_key
from ..models import CanonicalTurn, HarnessBinding, now_utc_iso
from .base import HarnessAdapter, render_assistant_with_tools, resolve_binary


def encode_claude_project_dir(cwd: str) -> str:
    return re.sub(r"[/\\]", "-", os.path.abspath(cwd))


class ClaudeAdapter(HarnessAdapter):
    @property
    def claude_home(self) -> Path:
        raw = os.environ.get("CLAUDE_CONFIG_DIR") or str(self.cfg.get("claude_home", "~/.claude"))
        return Path(os.path.expanduser(raw)).resolve()

    def _session_path(self, binding_or_sid: HarnessBinding | str, cwd: str) -> Path:
        if isinstance(binding_or_sid, HarnessBinding):
            if binding_or_sid.native_path:
                return Path(binding_or_sid.native_path)
            sid = binding_or_sid.session_id
        else:
            sid = binding_or_sid
        return self.claude_home / "projects" / encode_claude_project_dir(cwd) / f"{sid}.jsonl"

    def ensure_cwd_materialized(
        self,
        binding: HarnessBinding,
        new_cwd: str,
        turns: list[CanonicalTurn],
    ) -> Path:
        """Guardrail #2: materialize Claude session under encode_claude_project_dir(new_cwd) for worktrees."""
        target = self.claude_home / "projects" / encode_claude_project_dir(new_cwd) / f"{binding.session_id}.jsonl"
        if target.exists():
            binding.native_path = str(target)
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        recs, fps, last_uuid = self._build_records(
            session_id=binding.session_id,
            turns=turns,
            cwd=new_cwd,
            parent_uuid=None,
        )
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            for r in recs:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        binding.native_path = str(target)
        binding.native_cursor["line_count"] = len(recs)
        if last_uuid:
            binding.native_cursor["last_uuid"] = last_uuid
        for fp in fps:
            if fp not in binding.injected_keys:
                binding.injected_keys.append(fp)
        if turns:
            binding.synced_up_to_seq = max(binding.synced_up_to_seq, turns[-1].seq)
        return target

    def read_delta(self, binding: HarnessBinding, cwd: str) -> list[dict[str, Any]]:
        spath = self._session_path(binding, cwd)
        if not spath.exists():
            return []
        binding.native_path = str(spath)
        all_lines = [ln for ln in spath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        seen_lines = int(binding.native_cursor.get("line_count", 0))
        if seen_lines >= len(all_lines):
            return []

        injected = set(binding.injected_keys)
        new_lines = all_lines[seen_lines:]
        out_turns: list[dict[str, Any]] = []
        cur_user: str | None = None
        cur_ts: str = ""
        cur_tools: list[str] = []
        last_uuid: str | None = binding.native_cursor.get("last_uuid")

        for raw in new_lines:
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if rec.get("uuid"):
                last_uuid = str(rec["uuid"])
            if rec.get("isSidechain"):
                continue
            rtype = rec.get("type")
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            content = msg.get("content")

            if rtype == "user":
                if isinstance(content, str):
                    txt = content.strip()
                elif isinstance(content, list):
                    txt = "\n".join(
                        b.get("text", "")
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    ).strip()
                else:
                    txt = ""
                if txt:
                    cur_user = txt
                    cur_ts = str(rec.get("timestamp") or now_utc_iso())
                    cur_tools = []
            elif rtype == "assistant":
                texts: list[str] = []
                if isinstance(content, str):
                    texts.append(content.strip())
                elif isinstance(content, list):
                    for b in content:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "text" and isinstance(b.get("text"), str):
                            texts.append(b["text"].strip())
                        elif b.get("type") == "tool_use" and b.get("name"):
                            cur_tools.append(str(b["name"]))
                a_text = "\n\n".join(t for t in texts if t).strip()
                if cur_user is not None and a_text:
                    fp = compute_turn_key(cur_user, a_text)
                    if fp not in injected:
                        out_turns.append(
                            {
                                "turn_id": str(rec.get("uuid") or uuid.uuid4()),
                                "ts": str(rec.get("timestamp") or cur_ts or now_utc_iso()),
                                "user_text": cur_user,
                                "assistant_text": a_text,
                                "tool_summary": "; ".join(dict.fromkeys(cur_tools))[:240],
                                "native_refs": {"claude_uuid": rec.get("uuid")},
                            }
                        )
                    cur_user = None
                    cur_tools = []

        binding.native_cursor["line_count"] = len(all_lines)
        if last_uuid:
            binding.native_cursor["last_uuid"] = last_uuid
        return out_turns

    def _build_records(
        self,
        *,
        session_id: str,
        turns: list[CanonicalTurn],
        cwd: str,
        parent_uuid: str | None,
    ) -> tuple[list[dict[str, Any]], str | None, list[str]]:
        recs: list[dict[str, Any]] = []
        fps: list[str] = []
        cur_parent = parent_uuid
        for t in turns:
            ts = t.ts or now_utc_iso()
            u_uuid = str(uuid.uuid4())
            a_uuid = str(uuid.uuid4())
            u_text = t.user_text.strip()
            a_text = render_assistant_with_tools(t)

            recs.append(
                {
                    "type": "user",
                    "uuid": u_uuid,
                    "parentUuid": cur_parent,
                    "sessionId": session_id,
                    "isSidechain": False,
                    "userType": "human",
                    "cwd": cwd,
                    "version": "2.1.0",
                    "timestamp": ts,
                    "message": {"role": "user", "content": u_text},
                }
            )
            recs.append(
                {
                    "type": "assistant",
                    "uuid": a_uuid,
                    "parentUuid": u_uuid,
                    "sessionId": session_id,
                    "isSidechain": False,
                    "cwd": cwd,
                    "version": "2.1.0",
                    "timestamp": ts,
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": a_text}],
                    },
                }
            )
            cur_parent = a_uuid
            fps.append(compute_turn_key(u_text, a_text))
        return recs, cur_parent, fps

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
        spath = self._session_path(binding, cwd)
        spath.parent.mkdir(parents=True, exist_ok=True)
        existing_lines = [ln for ln in spath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()] if spath.exists() else []
        parent_uuid = binding.native_cursor.get("last_uuid")
        if parent_uuid is None and existing_lines:
            try:
                parent_uuid = json.loads(existing_lines[-1]).get("uuid")
            except json.JSONDecodeError:
                parent_uuid = None

        recs, last_uuid, fps = self._build_records(
            session_id=binding.session_id,
            turns=turns,
            cwd=cwd,
            parent_uuid=parent_uuid,
        )
        with open(spath, "a", encoding="utf-8", newline="\n") as fh:
            for rec in recs:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

        binding.native_path = str(spath)
        binding.native_cursor["line_count"] = len(existing_lines) + len(recs)
        if last_uuid:
            binding.native_cursor["last_uuid"] = last_uuid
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
        spath = self._session_path(sid, cwd)
        binding = HarnessBinding(session_id=sid, native_path=str(spath), native_cursor={"line_count": 0})
        if turns:
            self.write_delta(binding, turns, cwd, eager=eager, workspace_root=workspace_root)
        else:
            spath.parent.mkdir(parents=True, exist_ok=True)
            spath.touch()
        return binding

    def build_tui_cmd(
        self,
        binding: HarnessBinding,
        cwd: str,
        workspace_root: Path,
    ) -> tuple[list[str], dict[str, str]]:
        binary = resolve_binary(self.binary) or self.binary
        cmd = [binary, "-r", binding.session_id]
        if self.cfg.get("default_model"):
            cmd.extend(["--model", str(self.cfg["default_model"])])
        env = dict(self.cfg.get("env") or {})
        env["CLAUDE_CONFIG_DIR"] = str(self.claude_home)
        return cmd, env
