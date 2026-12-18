"""Codex 0.174 native history reader/writer (rollout-*.jsonl + state_5.sqlite)."""

from __future__ import annotations

import fcntl
import glob
import json
import os
import sqlite3
import time
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..ledger import compute_turn_key
from ..models import CanonicalTurn, HarnessBinding, now_utc_iso
from ..rules_injector import codex_r1_args
from .base import HarnessAdapter, render_assistant_with_tools, resolve_binary

SYSTEM_USER_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<INSTRUCTIONS>",
    "<permissions instructions>",
)

MINIMAL_THREADS_DDL = """
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    rollout_path TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    model_provider TEXT NOT NULL,
    cwd TEXT NOT NULL,
    title TEXT NOT NULL,
    sandbox_policy TEXT NOT NULL,
    approval_mode TEXT NOT NULL,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    has_user_event INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    archived_at INTEGER,
    git_sha TEXT,
    git_branch TEXT,
    git_origin_url TEXT,
    cli_version TEXT NOT NULL DEFAULT '',
    first_user_message TEXT NOT NULL DEFAULT '',
    agent_nickname TEXT,
    agent_role TEXT,
    memory_mode TEXT NOT NULL DEFAULT 'enabled',
    model TEXT,
    reasoning_effort TEXT,
    agent_path TEXT,
    created_at_ms INTEGER,
    updated_at_ms INTEGER,
    thread_source TEXT,
    preview TEXT NOT NULL DEFAULT '',
    recency_at INTEGER NOT NULL DEFAULT 0,
    recency_at_ms INTEGER NOT NULL DEFAULT 0,
    history_mode TEXT NOT NULL DEFAULT 'legacy',
    name TEXT,
    is_pinned INTEGER NOT NULL DEFAULT 0,
    originator TEXT
)
"""


def _connect_codex_sqlite(db_path: Path) -> sqlite3.Connection:
    """Guardrail #5: high-timeout SQLite connection with busy_timeout to avoid SQLITE_BUSY under concurrency."""
    con = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        con.execute("PRAGMA busy_timeout=10000")
    except sqlite3.OperationalError:
        pass
    return con


def _run_sqlite_retry(fn, *, retries: int = 4, delay: float = 0.2):
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            time.sleep(delay * (attempt + 1))
    if last_exc is not None:
        raise last_exc
    return None


def ensure_codex_trusted_root(codex_home: Path, root_dir: Path | str) -> bool:
    """Guardrail #2: auto-trust worktree roots in ~/.codex/config.toml so Codex doesn't drop AGENTS.md."""
    cfg_file = Path(codex_home).expanduser().resolve() / "config.toml"
    target = str(Path(root_dir).expanduser().resolve())
    try:
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        existing = cfg_file.read_text(encoding="utf-8") if cfg_file.exists() else ""
        if f'[projects."{target}"]' in existing or f"[projects.'{target}']" in existing:
            return False
        block = f'\n[projects."{target}"]\ntrust_level = "trusted"\n'
        with open(cfg_file, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(block)
            fh.flush()
            os.fsync(fh.fileno())
        return True
    except OSError:
        return False


def ensure_uuid(raw: str) -> str:
    try:
        return str(uuid.UUID(str(raw)))
    except Exception:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ra-thread:{raw}"))


def generate_uuidv7() -> str:
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    val = (ms & ((1 << 48) - 1)) << 80
    val |= 0x7 << 76
    val |= ((rand >> 68) & 0xFFF) << 64
    val |= 0x2 << 62
    val |= rand & ((1 << 62) - 1)
    return str(uuid.UUID(int=val))


class CodexAdapter(HarnessAdapter):
    @property
    def codex_home(self) -> Path:
        raw = os.environ.get("CODEX_HOME") or str(self.cfg.get("codex_home", "~/.codex"))
        return Path(os.path.expanduser(raw)).resolve()

    def _find_rollout_path(self, binding: HarnessBinding) -> Path | None:
        if binding.native_path:
            p = Path(binding.native_path)
            if p.exists():
                return p
        pattern = str(self.codex_home / "sessions" / "**" / f"*{binding.session_id}*.jsonl")
        matches = sorted(glob.glob(pattern, recursive=True))
        if matches:
            binding.native_path = matches[-1]
            return Path(matches[-1])
        return None

    def check_lock(self, binding: HarnessBinding) -> tuple[bool, str]:
        locks_dir = self.codex_home / "thread-writer-locks"
        if not locks_dir.is_dir():
            return True, "ok"
        for p in locks_dir.glob(f"*{binding.session_id}*"):
            if not p.is_file():
                continue
            try:
                fd = os.open(str(p), os.O_RDONLY)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                return False, f"Codex thread writer lock held on {p}"
            finally:
                os.close(fd)
        return True, "ok"

    def check_env(self, workspace_root: Path) -> tuple[bool, str]:
        ok, msg = super().check_env(workspace_root)
        if not ok:
            return False, msg
        cfg_file = self.codex_home / "config.toml"
        if not cfg_file.exists():
            return False, f"{msg}; missing {cfg_file} (trust_level unverified)"
        try:
            data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception as exc:
            return False, f"{msg}; failed to parse {cfg_file}: {exc}"
        proj_tbl = data.get("projects", {})
        ws_norm = workspace_root.resolve().as_posix()
        trusted = False
        if isinstance(proj_tbl, dict):
            for k, v in proj_tbl.items():
                if isinstance(v, dict) and v.get("trust_level") == "trusted":
                    try:
                        kp = Path(k).resolve().as_posix()
                    except Exception:
                        kp = str(k).rstrip("/")
                    if ws_norm == kp or ws_norm.startswith(kp.rstrip("/") + "/"):
                        trusted = True
                        break
        if not trusted:
            return False, f"{msg}; {ws_norm} is NOT marked trusted in {cfg_file}"
        return True, f"{msg}, trusted in {cfg_file}"

    def read_delta(self, binding: HarnessBinding, cwd: str) -> list[dict[str, Any]]:
        rpath = self._find_rollout_path(binding)
        if rpath is None or not rpath.exists():
            return []

        offset = int(binding.native_cursor.get("byte_offset", 0))
        file_size = rpath.stat().st_size
        if offset >= file_size:
            return []

        with open(rpath, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
        new_offset = offset + len(chunk)

        injected = set(binding.injected_keys)
        last_ordinal = int(binding.native_cursor.get("last_ordinal", -1))

        out_turns: list[dict[str, Any]] = []
        cur_user: str | None = None
        cur_final_parts: list[str] = []
        cur_commentary_parts: list[str] = []
        cur_last_agent_msg: str = ""
        cur_tools: list[str] = []
        cur_ts: str = ""
        cur_turn_id: str = ""
        in_task: bool = False
        open_turn_offset: int | None = None
        committed_offset: int = offset
        committed_ordinal: int = last_ordinal

        def has_assistant() -> bool:
            return bool(cur_final_parts or cur_commentary_parts or cur_last_agent_msg)

        def flush_pair() -> None:
            nonlocal cur_user, cur_final_parts, cur_commentary_parts, cur_last_agent_msg, cur_tools, cur_ts, cur_turn_id
            if cur_user is not None and has_assistant():
                if cur_final_parts:
                    a_text = "\n\n".join(p for p in cur_final_parts if p).strip()
                elif cur_last_agent_msg:
                    a_text = cur_last_agent_msg.strip()
                else:
                    a_text = "\n\n".join(p for p in cur_commentary_parts if p).strip()
                if a_text:
                    fp = compute_turn_key(cur_user, a_text)
                    if fp not in injected:
                        out_turns.append(
                            {
                                "turn_id": cur_turn_id or str(uuid.uuid4()),
                                "ts": cur_ts or now_utc_iso(),
                                "user_text": cur_user,
                                "assistant_text": a_text,
                                "tool_summary": "; ".join(cur_tools[:8]),
                                "native_refs": {"codex_turn_id": cur_turn_id},
                            }
                        )
            cur_user = None
            cur_final_parts = []
            cur_commentary_parts = []
            cur_last_agent_msg = ""
            cur_tools = []
            cur_ts = ""
            cur_turn_id = ""

        pos = offset
        for raw_bytes in chunk.splitlines(keepends=True):
            line_start = pos
            pos += len(raw_bytes)
            line_end = pos
            s = raw_bytes.decode("utf-8", errors="replace").strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(rec.get("ordinal"), int):
                last_ordinal = max(last_ordinal, rec["ordinal"])
            rtype = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            ptype = payload.get("type")

            if rtype == "event_msg" and ptype == "task_started":
                if cur_user is not None and has_assistant():
                    flush_pair()
                    committed_offset = line_start
                    committed_ordinal = last_ordinal
                elif open_turn_offset is None:
                    committed_offset = line_start
                    committed_ordinal = last_ordinal
                in_task = True
                open_turn_offset = line_start
                cur_turn_id = str(payload.get("turn_id") or "")
            elif rtype == "response_item" and ptype == "message":
                role = payload.get("role")
                texts = [
                    c.get("text", "")
                    for c in (payload.get("content") or [])
                    if isinstance(c, dict) and isinstance(c.get("text"), str)
                ]
                merged = "\n".join(texts).strip()
                if not merged:
                    continue
                if role == "user":
                    if merged.lstrip().startswith(SYSTEM_USER_PREFIXES):
                        continue
                    if cur_user is not None and has_assistant():
                        flush_pair()
                        committed_offset = line_start
                        committed_ordinal = last_ordinal
                        open_turn_offset = line_start
                    elif open_turn_offset is None:
                        open_turn_offset = line_start
                    cur_user = merged
                    cur_ts = str(rec.get("timestamp") or now_utc_iso())
                elif role == "assistant":
                    phase = str(payload.get("phase") or "").strip().lower()
                    if phase == "commentary":
                        cur_commentary_parts.append(merged)
                    else:
                        cur_final_parts.append(merged)
                    if not cur_ts:
                        cur_ts = str(rec.get("timestamp") or now_utc_iso())
            elif rtype == "event_msg" and ptype == "item_completed":
                item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
                itype = item.get("type")
                if itype == "CommandExecution":
                    cmd = item.get("command")
                    cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd or "")
                    cur_tools.append(f"cmd:{cmd_str[:60]}")
                elif itype in ("FileChange", "PatchApply", "McpToolCall", "WebSearchCall"):
                    cur_tools.append(itype)
            elif rtype == "event_msg" and ptype in ("task_complete", "turn_aborted"):
                if ptype == "task_complete" and isinstance(payload.get("last_agent_message"), str):
                    lam = payload["last_agent_message"].strip()
                    if lam:
                        cur_last_agent_msg = lam
                flush_pair()
                in_task = False
                open_turn_offset = None
                committed_offset = line_end
                committed_ordinal = last_ordinal

        if in_task or (cur_user is not None and not has_assistant()):
            final_offset = open_turn_offset if open_turn_offset is not None else committed_offset
            final_ordinal = committed_ordinal
        else:
            if cur_user is not None and has_assistant():
                flush_pair()
            final_offset = new_offset
            final_ordinal = last_ordinal

        binding.native_cursor["byte_offset"] = final_offset
        binding.native_cursor["last_ordinal"] = final_ordinal
        return out_turns

    def _scan_rollout_tail(self, rpath: Path) -> tuple[int, dict[str, Any] | None]:
        max_ord = -1
        last_tc: dict[str, Any] | None = None
        if not rpath.exists():
            return max_ord, last_tc
        for line in rpath.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(rec.get("ordinal"), int):
                max_ord = max(max_ord, rec["ordinal"])
            if rec.get("type") == "turn_context" and isinstance(rec.get("payload"), dict):
                last_tc = rec["payload"]
        return max_ord, last_tc

    def _turn_records(
        self,
        *,
        session_id: str,
        turn: CanonicalTurn,
        start_ord: int,
        cwd: str,
        tc_template: dict[str, Any] | None,
    ) -> tuple[list[dict[str, Any]], int, str]:
        tid = ensure_uuid(turn.turn_id) if turn.turn_id else str(uuid.uuid4())
        ts = turn.ts or now_utc_iso()
        u_text = turn.user_text.strip()
        a_text = render_assistant_with_tools(turn)

        tc = dict(tc_template) if tc_template else {
            "cwd": cwd,
            "approval_policy": "never",
            "sandbox_policy": {"type": "danger-full-access"},
        }
        tc["turn_id"] = tid
        tc["cwd"] = cwd

        now_ms = time.time_ns() // 1_000_000
        ord_cur = start_ord
        recs: list[dict[str, Any]] = [
            {"timestamp": ts, "ordinal": ord_cur, "type": "turn_context", "payload": tc},
            {"timestamp": ts, "ordinal": ord_cur + 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": tid}},
            {
                "timestamp": ts,
                "ordinal": ord_cur + 2,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": u_text}],
                },
            },
            {
                "timestamp": ts,
                "ordinal": ord_cur + 3,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "thread_id": session_id,
                    "turn_id": tid,
                    "item": {
                        "type": "UserMessage",
                        "id": str(uuid.uuid4()),
                        "content": [{"type": "text", "text": u_text, "text_elements": []}],
                    },
                    "started_at_ms": now_ms,
                    "completed_at_ms": now_ms,
                },
            },
            {
                "timestamp": ts,
                "ordinal": ord_cur + 4,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": a_text}],
                },
            },
            {
                "timestamp": ts,
                "ordinal": ord_cur + 5,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "thread_id": session_id,
                    "turn_id": tid,
                    "item": {
                        "type": "AgentMessage",
                        "id": f"msg_{uuid.uuid4().hex}",
                        "content": [{"type": "Text", "text": a_text}],
                        "phase": "final_answer",
                    },
                    "started_at_ms": now_ms + 1,
                    "completed_at_ms": now_ms + 1,
                },
            },
            {
                "timestamp": ts,
                "ordinal": ord_cur + 6,
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": tid,
                    "last_agent_message": a_text,
                },
            },
        ]
        fp = compute_turn_key(u_text, a_text)
        return recs, ord_cur + 7, fp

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
        ok, lock_msg = self.check_lock(binding)
        if not ok:
            raise RuntimeError(lock_msg)

        rpath = self._find_rollout_path(binding)
        if rpath is None:
            raise FileNotFoundError(f"Codex rollout file not found for session {binding.session_id}")

        max_ord, last_tc = self._scan_rollout_tail(rpath)
        ord_cur = max(max_ord + 1, int(binding.native_cursor.get("last_ordinal", -1)) + 1)

        all_recs: list[dict[str, Any]] = []
        new_fps: list[str] = []
        for t in turns:
            recs, ord_cur, fp = self._turn_records(
                session_id=binding.session_id,
                turn=t,
                start_ord=ord_cur,
                cwd=cwd,
                tc_template=last_tc,
            )
            all_recs.extend(recs)
            new_fps.append(fp)

        with open(rpath, "a", encoding="utf-8", newline="\n") as fh:
            for rec in all_recs:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

        # Touch updated_at in state_5.sqlite if present; NEVER write thread_history_1.sqlite!
        db_path = self.codex_home / "state_5.sqlite"
        if db_path.exists():
            now_s = int(time.time())
            now_ms = now_s * 1000

            def _touch() -> None:
                con = _connect_codex_sqlite(db_path)
                try:
                    con.execute(
                        "UPDATE threads SET updated_at = ?, updated_at_ms = ?, recency_at = ?, recency_at_ms = ? WHERE id = ?",
                        (now_s, now_ms, now_s, now_ms, binding.session_id),
                    )
                    con.commit()
                finally:
                    con.close()

            _run_sqlite_retry(_touch)

        binding.native_cursor["byte_offset"] = rpath.stat().st_size
        binding.native_cursor["last_ordinal"] = ord_cur - 1
        for fp in new_fps:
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
        tid = generate_uuidv7()
        now_dt = datetime.now(timezone.utc)
        day_dir = self.codex_home / "sessions" / now_dt.strftime("%Y") / now_dt.strftime("%m") / now_dt.strftime("%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        ts_tag = now_dt.strftime("%Y-%m-%dT%H-%M-%S")
        rpath = day_dir / f"rollout-{ts_tag}-{tid}.jsonl"
        now_iso = now_utc_iso()

        db_path = self.codex_home / "state_5.sqlite"
        creator_user_id = None
        creator_account_id = None
        if db_path.exists():
            try:
                _c = _connect_codex_sqlite(db_path)
                _row = _c.execute(
                    "SELECT creator_user_id, creator_account_id FROM threads "
                    "WHERE creator_account_id IS NOT NULL ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                if _row:
                    creator_user_id, creator_account_id = _row[0], _row[1]
                _c.close()
            except Exception:
                pass

        meta_payload: dict[str, Any] = {
            "id": tid,
            "session_id": tid,
            "timestamp": now_iso,
            "cwd": cwd,
            "runtime_workspace_roots": [cwd],
            "originator": "codex_cli_rs",
            "cli_version": "0.174.0",
            "source": "cli",
            "thread_source": "user",
            "model_provider": "openai",
            "history_mode": "paginated",
        }
        if creator_account_id:
            meta_payload["account_scoped"] = True
            meta_payload["creator_account_id"] = creator_account_id
        if creator_user_id:
            meta_payload["creator_user_id"] = creator_user_id

        meta_rec = {
            "timestamp": now_iso,
            "ordinal": 0,
            "type": "session_meta",
            "payload": meta_payload,
        }
        all_recs: list[dict[str, Any]] = [meta_rec]
        ord_cur = 1
        new_fps: list[str] = []
        for t in turns:
            recs, ord_cur, fp = self._turn_records(
                session_id=tid,
                turn=t,
                start_ord=ord_cur,
                cwd=cwd,
                tc_template=None,
            )
            all_recs.extend(recs)
            new_fps.append(fp)

        with open(rpath, "w", encoding="utf-8", newline="\n") as fh:
            for rec in all_recs:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

        db_path.parent.mkdir(parents=True, exist_ok=True)
        now_s = int(time.time())
        now_ms = time.time_ns() // 1_000_000
        first_msg = turns[0].user_text[:200] if turns else f"[{project_name}]"
        title = f"{project_name}"
        con = _connect_codex_sqlite(db_path)
        try:
            has_tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'"
            ).fetchone()
            if not has_tbl:
                con.execute(MINIMAL_THREADS_DDL)
            cols = {row[1] for row in con.execute("PRAGMA table_info(threads)").fetchall()}
            candidate = {
                "id": tid,
                "rollout_path": str(rpath),
                "created_at": now_s,
                "updated_at": now_s,
                "source": "cli",
                "model_provider": "openai",
                "cwd": cwd,
                "title": title,
                "sandbox_policy": '{"type":"danger-full-access"}',
                "approval_mode": "never",
                "tokens_used": 0,
                "has_user_event": 1,
                "archived": 0,
                "cli_version": "0.174.0",
                "first_user_message": first_msg,
                "memory_mode": "enabled",
                "created_at_ms": now_ms,
                "updated_at_ms": now_ms,
                "thread_source": "user",
                "preview": first_msg,
                "recency_at": now_s,
                "recency_at_ms": now_ms,
                "history_mode": "paginated",
                "is_pinned": 0,
                "originator": "codex_cli_rs",
                "creator_user_id": creator_user_id,
                "creator_account_id": creator_account_id,
            }
            use_cols = [k for k in candidate if k in cols]
            col_sql = ", ".join(use_cols)
            q_sql = ", ".join("?" for _ in use_cols)
            con.execute(f"INSERT INTO threads ({col_sql}) VALUES ({q_sql})", [candidate[k] for k in use_cols])
            con.commit()
        finally:
            con.close()

        idx_path = self.codex_home / "session_index.jsonl"
        with open(idx_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"id": tid, "thread_name": title, "updated_at": now_iso}, ensure_ascii=False) + "\n")

        return HarnessBinding(
            session_id=tid,
            native_path=str(rpath),
            synced_up_to_seq=turns[-1].seq if turns else 0,
            native_cursor={"byte_offset": rpath.stat().st_size, "last_ordinal": ord_cur - 1},
            injected_keys=new_fps,
            pending_delta_from_seq=None,
        )

    def build_tui_cmd(
        self,
        binding: HarnessBinding,
        cwd: str,
        workspace_root: Path,
    ) -> tuple[list[str], dict[str, str]]:
        binary = resolve_binary(self.binary) or self.binary
        cmd = [binary, "resume", *codex_r1_args(workspace_root, cwd=cwd), *list(self.cfg.get("extra_args") or []), binding.session_id]
        env = dict(self.cfg.get("env") or {})
        env["CODEX_HOME"] = str(self.codex_home)
        return cmd, env
