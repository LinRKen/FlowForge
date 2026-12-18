"""Antigravity (agy) adapter: never mutates binary .db directly; always reuses same conversation UUID."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from ..ledger import compute_turn_key, strip_sync_wrappers
from ..models import CanonicalTurn, HarnessBinding, now_utc_iso
from .base import HarnessAdapter, format_delta_block, resolve_binary

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def _strip_user_request(content: str) -> str:
    m = USER_REQ_RE.search(content)
    return m.group(1).strip() if m else content.strip()


class AgyAdapter(HarnessAdapter):
    @property
    def data_dir(self) -> Path:
        raw = os.environ.get("AGY_DATA_DIR") or str(self.cfg.get("data_dir", "~/.gemini/antigravity-cli"))
        return Path(os.path.expanduser(raw)).resolve()

    def _transcript_paths(self, session_id: str) -> tuple[Path, Path]:
        logs_dir = self.data_dir / "brain" / session_id / ".system_generated" / "logs"
        return logs_dir / "transcript.jsonl", logs_dir / "transcript_full.jsonl"

    def _load_full_map(self, full_path: Path) -> dict[int, dict[str, Any]]:
        res: dict[int, dict[str, Any]] = {}
        if not full_path.exists():
            return res
        for line in full_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            idx = obj.get("step_index")
            if isinstance(idx, int):
                res[idx] = obj
        return res

    def _latest_step_index(self, session_id: str) -> int:
        tpath, _ = self._transcript_paths(session_id)
        if not tpath.exists():
            return -1
        last = -1
        for line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                idx = obj.get("step_index")
                if isinstance(idx, int):
                    last = max(last, idx)
            except json.JSONDecodeError:
                continue
        return last

    def read_delta(self, binding: HarnessBinding, cwd: str) -> list[dict[str, Any]]:
        tpath, fpath = self._transcript_paths(binding.session_id)
        if not tpath.exists():
            return []
        binding.native_path = str(tpath)
        last_step = int(binding.native_cursor.get("last_step_index", -1))
        full_cache: dict[int, dict[str, Any]] | None = None
        injected = set(binding.injected_keys)

        out_turns: list[dict[str, Any]] = []
        cur_user: str | None = None
        cur_ts: str = ""
        cur_tools: list[str] = []
        skip_sync_turn = False
        cur_answer: str = ""
        cur_answer_idx: int | None = None
        cur_answer_ts: str = ""
        awaiting_tool_followup = False
        has_running_bg = False

        max_step = last_step
        committed_step = last_step
        open_turn_prev_step = last_step

        def flush_current() -> None:
            nonlocal cur_user, cur_ts, cur_tools, skip_sync_turn
            nonlocal cur_answer, cur_answer_idx, cur_answer_ts
            nonlocal awaiting_tool_followup, has_running_bg
            if cur_user is not None and not skip_sync_turn and cur_answer:
                fp = compute_turn_key(cur_user, cur_answer)
                if fp not in injected:
                    out_turns.append(
                        {
                            "turn_id": f"agy-{cur_answer_idx}" if cur_answer_idx is not None else "agy-0",
                            "ts": cur_answer_ts or cur_ts or now_utc_iso(),
                            "user_text": cur_user,
                            "assistant_text": cur_answer,
                            "tool_summary": "; ".join(dict.fromkeys(cur_tools))[:240],
                            "native_refs": {"agy_step_index": cur_answer_idx},
                        }
                    )
            cur_user = None
            cur_ts = ""
            cur_tools = []
            skip_sync_turn = False
            cur_answer = ""
            cur_answer_idx = None
            cur_answer_ts = ""
            awaiting_tool_followup = False
            has_running_bg = False

        for line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            idx = obj.get("step_index")
            if isinstance(idx, int):
                if idx <= last_step:
                    continue
                prev_step = max_step
                max_step = max(max_step, idx)
            else:
                prev_step = max_step

            trunc = obj.get("truncated_fields") or []
            if trunc and fpath.exists():
                if full_cache is None:
                    full_cache = self._load_full_map(fpath)
                if isinstance(idx, int) and idx in full_cache:
                    obj = full_cache[idx]

            etype = obj.get("type")
            if etype == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                if cur_user is not None:
                    flush_current()
                    committed_step = prev_step
                open_turn_prev_step = prev_step
                raw_content = str(obj.get("content", ""))
                if "<synced-history-delta>" in raw_content:
                    binding.pending_delta_from_seq = None
                skip_sync_turn = "<ra-sync-only>" in raw_content
                cur_user = strip_sync_wrappers(_strip_user_request(raw_content))
                cur_ts = str(obj.get("created_at") or now_utc_iso())
                cur_tools = []
                cur_answer = ""
                cur_answer_idx = None
                cur_answer_ts = ""
                awaiting_tool_followup = False
                has_running_bg = False
            elif etype == "GENERIC":
                if cur_user is not None and obj.get("status") == "RUNNING":
                    has_running_bg = True
            elif etype == "SYSTEM_MESSAGE":
                if cur_user is not None:
                    has_running_bg = False
            elif etype == "PLANNER_RESPONSE":
                tcalls = obj.get("tool_calls")
                if isinstance(tcalls, list) and tcalls:
                    for tc in tcalls:
                        if isinstance(tc, dict) and tc.get("name"):
                            cur_tools.append(str(tc["name"]))
                    awaiting_tool_followup = True
                    continue
                a_text = str(obj.get("content") or "").strip()
                if cur_user is not None and a_text:
                    cur_answer = a_text
                    cur_answer_idx = idx
                    cur_answer_ts = str(obj.get("created_at") or cur_ts or now_utc_iso())
                    awaiting_tool_followup = False

        if cur_user is None:
            committed_step = max_step
        elif cur_answer and not awaiting_tool_followup and not has_running_bg:
            flush_current()
            committed_step = max_step
        else:
            committed_step = open_turn_prev_step

        binding.native_cursor["last_step_index"] = committed_step
        return out_turns

    def _run_agy_print(self, cwd: str, prompt: str, *, session_id: str | None = None) -> tuple[str, str]:
        binary = resolve_binary(self.binary)
        if not binary:
            raise FileNotFoundError(f"agy binary not found: {self.binary}")
        model = str(self.cfg.get("sync_model", "gemini-4-hydrogen-low")).strip()
        effort = str(self.cfg.get("sync_effort", "")).strip()
        cmd = [
            binary,
            "-p",
            prompt,
            "--disable-slash-commands",
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
        ]
        if model:
            cmd.extend(["--model", model])
        if effort and not model.endswith(("-low", "-medium", "-high", "-xhigh")) and model != "flash":
            cmd.extend(["--effort", effort])
        if session_id:
            cmd.extend(["--conversation", session_id])
        env = os.environ.copy()
        env["PATH"] = f"{Path.home() / '.local' / 'bin'}:/usr/local/bin:{env.get('PATH', '')}"
        res = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        if res.returncode != 0:
            raise RuntimeError(f"agy sync failed (rc={res.returncode}): {(res.stderr or res.stdout)[:500]}")

        found_sid = session_id or ""
        for line in res.stdout.splitlines():
            s = line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except json.JSONDecodeError:
                continue
            for key in ("conversation_id", "session_id"):
                if isinstance(ev.get(key), str) and ev[key]:
                    found_sid = ev[key]
                    break
        return found_sid, res.stdout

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
        if not eager:
            if binding.pending_delta_from_seq is None:
                binding.pending_delta_from_seq = turns[0].seq
            return

        delta_block = format_delta_block(turns)
        sync_prompt = (
            "<ra-sync-only>\n"
            f"{delta_block}\n"
            "</ra-sync-only>\n\n"
            "仅记住以上跨平台同步的历史对话背景，不要调用任何工具、不要修改任何文件，简短回复 OK 即可。"
        )
        self._run_agy_print(cwd, sync_prompt, session_id=binding.session_id)
        for t in turns:
            fp = compute_turn_key(t.user_text, t.assistant_text)
            if fp not in binding.injected_keys:
                binding.injected_keys.append(fp)
        binding.native_cursor["last_step_index"] = self._latest_step_index(binding.session_id)
        binding.pending_delta_from_seq = None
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
        if turns:
            prompt = (
                "<ra-sync-only>\n"
                f"{format_delta_block(turns)}\n"
                "</ra-sync-only>\n\n"
                f"[{project_name}] 已绑定该 AGY 会话并同步上述历史背景。不要调用任何工具，简短回复 OK 即可。"
            )
        else:
            prompt = f"[{project_name}] 只读初始化会话句柄。不要调用任何工具，回复 OK 即可。"
        sid, _ = self._run_agy_print(cwd, prompt, session_id=None)
        if not sid:
            raise RuntimeError("Failed to capture conversation_id from agy -p --output-format stream-json")
        tpath, _ = self._transcript_paths(sid)
        fps = [compute_turn_key(t.user_text, t.assistant_text) for t in turns]
        return HarnessBinding(
            session_id=sid,
            native_path=str(tpath),
            synced_up_to_seq=turns[-1].seq if turns else 0,
            native_cursor={"last_step_index": self._latest_step_index(sid)},
            injected_keys=fps,
            pending_delta_from_seq=None,
        )

    def build_tui_cmd(
        self,
        binding: HarnessBinding,
        cwd: str,
        workspace_root: Path,
    ) -> tuple[list[str], dict[str, str]]:
        binary = resolve_binary(self.binary) or self.binary
        return [binary, "-r", binding.session_id], {}
