"""Kimi Code native adapter (wire.jsonl + state.json + session_index.jsonl)."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from ..ledger import compute_turn_key
from ..models import CanonicalTurn, HarnessBinding, now_utc_iso
from .base import HarnessAdapter, render_assistant_with_tools, resolve_binary


def kimi_wd_hash(cwd: str) -> str:
    return hashlib.sha256(os.path.abspath(cwd).encode("utf-8")).hexdigest()[:16]


class KimiAdapter(HarnessAdapter):
    @property
    def kimi_home(self) -> Path:
        raw = os.environ.get("KIMI_HOME") or str(self.cfg.get("kimi_home", "~/.kimi-code"))
        return Path(os.path.expanduser(raw)).resolve()

    def _wire_path(self, binding: HarnessBinding) -> Path | None:
        if binding.native_path:
            return Path(binding.native_path)
        idx_file = self.kimi_home / "session_index.jsonl"
        if idx_file.exists():
            for line in idx_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("sessionId") == binding.session_id and entry.get("sessionDir"):
                    wp = Path(entry["sessionDir"]) / "agents" / "main" / "wire.jsonl"
                    binding.native_path = str(wp)
                    return wp
        return None

    def read_delta(self, binding: HarnessBinding, cwd: str) -> list[dict[str, Any]]:
        wp = self._wire_path(binding)
        if wp is None or not wp.exists():
            return []
        all_lines = [ln for ln in wp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        seen = int(binding.native_cursor.get("line_count", 0))
        if seen >= len(all_lines):
            return []

        injected = set(binding.injected_keys)
        out_turns: list[dict[str, Any]] = []
        cur_user: str | None = None
        cur_texts: list[str] = []
        cur_tools: list[str] = []
        next_turn_num = int(binding.native_cursor.get("next_turn_num", 0))

        def flush() -> None:
            nonlocal cur_user, cur_texts, cur_tools
            if cur_user is not None and cur_texts:
                a_text = "\n\n".join(cur_texts).strip()
                fp = compute_turn_key(cur_user, a_text)
                if fp not in injected:
                    out_turns.append(
                        {
                            "turn_id": f"kimi-{next_turn_num}",
                            "ts": now_utc_iso(),
                            "user_text": cur_user,
                            "assistant_text": a_text,
                            "tool_summary": "; ".join(dict.fromkeys(cur_tools))[:240],
                            "native_refs": {"kimi_session_id": binding.session_id},
                        }
                    )
            cur_user = None
            cur_texts = []
            cur_tools = []

        for raw in all_lines[seen:]:
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            etype = obj.get("type")
            if etype == "context.append_message":
                msg = obj.get("message") or {}
                if msg.get("role") == "user":
                    parts = msg.get("content") or []
                    txt = "\n".join(
                        p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
                    ).strip()
                    if txt:
                        if cur_user is not None and cur_texts:
                            flush()
                        cur_user = txt
            elif etype == "context.append_loop_event":
                ev = obj.get("event") or {}
                lt = ev.get("type")
                if lt == "content.part":
                    part = ev.get("part") or {}
                    if part.get("type") == "text" and isinstance(part.get("text"), str):
                        cur_texts.append(part["text"].strip())
                elif lt == "tool.call" and ev.get("name"):
                    cur_tools.append(str(ev["name"]))
            elif etype == "turn.ended":
                next_turn_num = max(next_turn_num, int(obj.get("turnId", next_turn_num)) + 1)
                flush()

        flush()
        binding.native_cursor["line_count"] = len(all_lines)
        binding.native_cursor["next_turn_num"] = next_turn_num
        return out_turns

    def _turn_events(self, turn: CanonicalTurn, turn_num: int) -> tuple[list[dict[str, Any]], str]:
        now_ms = int(time.time() * 1000)
        step_uuid = str(uuid.uuid4())
        u_text = turn.user_text.strip()
        a_text = render_assistant_with_tools(turn)
        t_str = str(turn_num)
        events = [
            {
                "type": "turn.prompt",
                "input": [{"type": "text", "text": u_text}],
                "origin": {"kind": "user"},
                "time": now_ms,
            },
            {
                "type": "context.append_message",
                "message": {"role": "user", "content": [{"type": "text", "text": u_text}]},
                "time": now_ms + 1,
            },
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.begin", "uuid": step_uuid, "turnId": t_str, "step": 1},
                "time": now_ms + 2,
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "uuid": str(uuid.uuid4()),
                    "turnId": t_str,
                    "step": 1,
                    "stepUuid": step_uuid,
                    "part": {"type": "text", "text": a_text},
                },
                "time": now_ms + 3,
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "step.end",
                    "uuid": step_uuid,
                    "turnId": t_str,
                    "step": 1,
                    "finishReason": "end_turn",
                },
                "time": now_ms + 4,
            },
            {
                "type": "turn.ended",
                "turnId": turn_num,
                "reason": "completed",
                "durationMs": 0,
                "time": now_ms + 5,
            },
        ]
        return events, compute_turn_key(u_text, a_text)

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
        wp = self._wire_path(binding)
        if wp is None:
            raise FileNotFoundError(f"Kimi wire.jsonl not found for session {binding.session_id}")
        wp.parent.mkdir(parents=True, exist_ok=True)
        existing_lines = [ln for ln in wp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()] if wp.exists() else []
        turn_num = int(binding.native_cursor.get("next_turn_num", 0))

        all_events: list[dict[str, Any]] = []
        fps: list[str] = []
        for t in turns:
            evs, fp = self._turn_events(t, turn_num)
            all_events.extend(evs)
            fps.append(fp)
            turn_num += 1

        with open(wp, "a", encoding="utf-8", newline="\n") as fh:
            for ev in all_events:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

        state_file = wp.parents[2] / "state.json"
        if state_file.exists():
            st = json.loads(state_file.read_text(encoding="utf-8"))
            st["updatedAt"] = int(time.time() * 1000)
            state_file.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

        binding.native_cursor["line_count"] = len(existing_lines) + len(all_events)
        binding.native_cursor["next_turn_num"] = turn_num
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
        sid = f"session_{uuid.uuid4()}"
        wd_hash = kimi_wd_hash(cwd)
        sdir = self.kimi_home / "sessions" / wd_hash / sid
        agent_dir = sdir / "agents" / "main"
        agent_dir.mkdir(parents=True, exist_ok=True)
        now_ms = int(time.time() * 1000)

        state = {
            "id": sid,
            "version": 2,
            "cwd": cwd,
            "createdAt": now_ms,
            "updatedAt": now_ms,
            "archived": False,
            "agents": {"main": {"homedir": str(agent_dir), "type": "main"}},
        }
        (sdir / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

        wp = agent_dir / "wire.jsonl"
        header = [
            {"type": "metadata", "protocol_version": "1.5", "created_at": now_ms},
            {"type": "profile.bind", "profile": "default", "time": now_ms},
            {"type": "permission.set_mode", "mode": "default", "time": now_ms},
        ]
        with open(wp, "w", encoding="utf-8", newline="\n") as fh:
            for h in header:
                fh.write(json.dumps(h, ensure_ascii=False) + "\n")

        self.kimi_home.mkdir(parents=True, exist_ok=True)
        idx_file = self.kimi_home / "session_index.jsonl"
        with open(idx_file, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"sessionId": sid, "sessionDir": str(sdir), "workDir": cwd}, ensure_ascii=False) + "\n")

        binding = HarnessBinding(
            session_id=sid,
            native_path=str(wp),
            native_cursor={"line_count": len(header), "next_turn_num": 0},
        )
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
        return [binary, "--session", binding.session_id], {"KIMI_HOME": str(self.kimi_home)}
