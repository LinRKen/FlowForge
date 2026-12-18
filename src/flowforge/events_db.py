"""SQLite WAL backing store for incremental event replay (D8), D7 instruction state, and B7 message queues."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RuntimeStateDB:
    """Thread-safe SQLite WAL database unifying monotonic stream events, instruction state, and queues."""

    def __init__(self, db_path: Path | str, *, max_events_per_stream: int = 2000) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_events_per_stream = max(200, int(max_events_per_stream))
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA busy_timeout=10000")
        con.row_factory = sqlite3.Row
        return con

    def _init_schema(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS stream_events (
                        stream_key TEXT NOT NULL,
                        seq INTEGER NOT NULL,
                        emitted_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        PRIMARY KEY (stream_key, seq)
                    );
                    CREATE INDEX IF NOT EXISTS idx_stream_events_key_seq
                        ON stream_events (stream_key, seq);

                    CREATE TABLE IF NOT EXISTS instruction_state (
                        session_key TEXT PRIMARY KEY,
                        harness TEXT NOT NULL,
                        instruction_hash TEXT NOT NULL,
                        last_input_tokens INTEGER,
                        compaction_count INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS queued_messages (
                        id TEXT PRIMARY KEY,
                        conv_id TEXT NOT NULL,
                        thread_name TEXT NOT NULL DEFAULT '',
                        cwd TEXT NOT NULL DEFAULT '',
                        prompt TEXT NOT NULL,
                        harness TEXT,
                        model TEXT,
                        effort TEXT,
                        mode TEXT,
                        images_json TEXT NOT NULL DEFAULT '[]',
                        overrides_json TEXT NOT NULL DEFAULT '{}',
                        position INTEGER NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_queued_messages_conv_pos
                        ON queued_messages (conv_id, position);

                    CREATE TABLE IF NOT EXISTS model_context_limits (
                        limit_key TEXT PRIMARY KEY,
                        harness TEXT NOT NULL,
                        model TEXT NOT NULL,
                        soft_limit_tokens INTEGER NOT NULL,
                        hard_window_tokens INTEGER,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS idempotency_receipts (
                        receipt_key TEXT PRIMARY KEY,
                        scope TEXT NOT NULL,
                        response_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                con.commit()
            finally:
                con.close()

    # ------------------------------------------------------------------
    # Monotonic Event Stream (D8 incremental replay)
    # ------------------------------------------------------------------
    def append_event(self, stream_key: str, event: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS m FROM stream_events WHERE stream_key = ?",
                    (stream_key,),
                ).fetchone()
                next_seq = int(row["m"]) + 1 if row is not None else 1
                emitted_at = str(event.get("emitted_at") or _utc_iso())
                stamped = {**event, "seq": next_seq, "emitted_at": emitted_at}
                con.execute(
                    "INSERT INTO stream_events (stream_key, seq, emitted_at, payload_json) VALUES (?, ?, ?, ?)",
                    (stream_key, next_seq, emitted_at, json.dumps(stamped, ensure_ascii=False)),
                )
                if next_seq > self.max_events_per_stream and next_seq % 200 == 0:
                    cutoff = next_seq - self.max_events_per_stream
                    con.execute(
                        "DELETE FROM stream_events WHERE stream_key = ? AND seq <= ?",
                        (stream_key, cutoff),
                    )
                con.commit()
                return stamped
            finally:
                con.close()

    def replay_events(
        self,
        stream_key: str,
        *,
        from_seq_exclusive: int = 0,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT payload_json FROM stream_events "
                    "WHERE stream_key = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                    (stream_key, int(from_seq_exclusive), int(limit)),
                ).fetchall()
                out: list[dict[str, Any]] = []
                for r in rows:
                    try:
                        out.append(json.loads(r["payload_json"]))
                    except json.JSONDecodeError:
                        continue
                return out
            finally:
                con.close()

    def latest_seq(self, stream_key: str) -> int:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS m FROM stream_events WHERE stream_key = ?",
                    (stream_key,),
                ).fetchone()
                return int(row["m"]) if row is not None else 0
            finally:
                con.close()

    # ------------------------------------------------------------------
    # D7 Per-Session Instruction State & Compaction Detection
    # ------------------------------------------------------------------
    def get_instruction_state(self, session_key: str) -> dict[str, Any] | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT * FROM instruction_state WHERE session_key = ?",
                    (session_key,),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                con.close()

    def record_instruction_delivered(
        self,
        session_key: str,
        *,
        harness: str,
        instruction_hash: str,
    ) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    INSERT INTO instruction_state (session_key, harness, instruction_hash, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(session_key) DO UPDATE SET
                        harness = excluded.harness,
                        instruction_hash = excluded.instruction_hash,
                        updated_at = excluded.updated_at
                    """,
                    (session_key, harness, instruction_hash, _utc_iso()),
                )
                con.commit()
            finally:
                con.close()

    def record_turn_input_tokens(
        self,
        session_key: str,
        *,
        harness: str,
        input_tokens: int | None,
        explicit_compaction: bool = False,
    ) -> bool:
        """Update observed input_tokens and return True if compaction (or >40% token drop) occurred."""
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT last_input_tokens, compaction_count FROM instruction_state WHERE session_key = ?",
                    (session_key,),
                ).fetchone()
                prev_tokens = int(row["last_input_tokens"]) if (row and row["last_input_tokens"] is not None) else None
                comp_count = int(row["compaction_count"]) if row else 0
                detected = bool(explicit_compaction)
                if (
                    not detected
                    and prev_tokens is not None
                    and input_tokens is not None
                    and prev_tokens >= 8000
                    and input_tokens > 0
                    and input_tokens < int(prev_tokens * 0.6)
                ):
                    detected = True
                if detected:
                    comp_count += 1
                    # Clear instruction_hash so next turn automatically re-injects once (Anti-Conflict Guardrail #4)
                    new_hash = ""
                else:
                    new_hash = None
                now = _utc_iso()
                if row is None:
                    con.execute(
                        """
                        INSERT INTO instruction_state
                            (session_key, harness, instruction_hash, last_input_tokens, compaction_count, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (session_key, harness, "" if detected else "", input_tokens, comp_count, now),
                    )
                else:
                    if new_hash is not None:
                        con.execute(
                            """
                            UPDATE instruction_state
                            SET harness = ?, instruction_hash = ?, last_input_tokens = ?,
                                compaction_count = ?, updated_at = ?
                            WHERE session_key = ?
                            """,
                            (harness, new_hash, input_tokens, comp_count, now, session_key),
                        )
                    elif input_tokens is not None:
                        con.execute(
                            """
                            UPDATE instruction_state
                            SET harness = ?, last_input_tokens = ?, updated_at = ?
                            WHERE session_key = ?
                            """,
                            (harness, input_tokens, now, session_key),
                        )
                con.commit()
                return detected
            finally:
                con.close()

    def invalidate_instruction_state(self, session_key: str) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute("DELETE FROM instruction_state WHERE session_key = ?", (session_key,))
                con.commit()
            finally:
                con.close()

    # ------------------------------------------------------------------
    # B7 Per-Conversation FIFO Message Queue
    # ------------------------------------------------------------------
    def _row_to_queue_item(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "conv_id": row["conv_id"],
            "thread_name": row["thread_name"],
            "cwd": row["cwd"],
            "prompt": row["prompt"],
            "harness": row["harness"],
            "model": row["model"],
            "effort": row["effort"],
            "mode": row["mode"],
            "images": json.loads(row["images_json"] or "[]"),
            "overrides": json.loads(row["overrides_json"] or "{}"),
            "position": int(row["position"]),
            "created_at": row["created_at"],
        }

    def enqueue_message(
        self,
        conv_id: str,
        *,
        prompt: str,
        thread_name: str = "",
        cwd: str = "",
        harness: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        images: list[str] | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cleaned = str(prompt or "").strip()
        if not cleaned:
            raise ValueError("排队消息不能为空。")
        item_id = f"q-{uuid4().hex[:10]}"
        now = _utc_iso()
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT COALESCE(MAX(position), 0) AS m FROM queued_messages WHERE conv_id = ?",
                    (conv_id,),
                ).fetchone()
                pos = int(row["m"]) + 1 if row is not None else 1
                con.execute(
                    """
                    INSERT INTO queued_messages
                        (id, conv_id, thread_name, cwd, prompt, harness, model, effort, mode,
                         images_json, overrides_json, position, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        conv_id,
                        thread_name or "",
                        cwd or "",
                        cleaned,
                        harness,
                        model,
                        effort,
                        mode,
                        json.dumps(list(images or []), ensure_ascii=False),
                        json.dumps(dict(overrides or {}), ensure_ascii=False),
                        pos,
                        now,
                    ),
                )
                con.commit()
                created = con.execute("SELECT * FROM queued_messages WHERE id = ?", (item_id,)).fetchone()
                assert created is not None
                return self._row_to_queue_item(created)
            finally:
                con.close()

    def list_queue(self, conv_id: str) -> list[dict[str, Any]]:
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT * FROM queued_messages WHERE conv_id = ? ORDER BY position ASC, created_at ASC",
                    (conv_id,),
                ).fetchall()
                return [self._row_to_queue_item(r) for r in rows]
            finally:
                con.close()

    def pop_next_queued(self, conv_id: str) -> dict[str, Any] | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT * FROM queued_messages WHERE conv_id = ? ORDER BY position ASC, created_at ASC LIMIT 1",
                    (conv_id,),
                ).fetchone()
                if row is None:
                    return None
                item = self._row_to_queue_item(row)
                con.execute("DELETE FROM queued_messages WHERE id = ?", (item["id"],))
                con.commit()
                return item
            finally:
                con.close()

    def update_queued_message(self, conv_id: str, item_id: str, *, prompt: str) -> dict[str, Any] | None:
        cleaned = str(prompt or "").strip()
        if not cleaned:
            raise ValueError("消息内容不能为空。")
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE queued_messages SET prompt = ? WHERE conv_id = ? AND id = ?",
                    (cleaned, conv_id, item_id),
                )
                con.commit()
                if cur.rowcount == 0:
                    return None
                row = con.execute("SELECT * FROM queued_messages WHERE id = ?", (item_id,)).fetchone()
                return self._row_to_queue_item(row) if row is not None else None
            finally:
                con.close()

    def delete_queued_message(self, conv_id: str, item_id: str) -> bool:
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "DELETE FROM queued_messages WHERE conv_id = ? AND id = ?",
                    (conv_id, item_id),
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def clear_queue(self, conv_id: str) -> int:
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute("DELETE FROM queued_messages WHERE conv_id = ?", (conv_id,))
                con.commit()
                return int(cur.rowcount)
            finally:
                con.close()

    # ------------------------------------------------------------------
    # D3 Per-Model Custom Context Soft Limits
    # ------------------------------------------------------------------
    def list_model_context_limits(self) -> list[dict[str, Any]]:
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT * FROM model_context_limits ORDER BY harness ASC, model ASC"
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                con.close()

    def set_model_context_limit(
        self,
        harness: str,
        model: str,
        *,
        soft_limit_tokens: int,
        hard_window_tokens: int | None = None,
    ) -> dict[str, Any]:
        h = str(harness or "*").strip().lower() or "*"
        m = str(model or "*").strip() or "*"
        limit_key = f"{h}::{m}"
        soft = max(4096, int(soft_limit_tokens))
        hard = max(soft, int(hard_window_tokens)) if hard_window_tokens is not None else None
        now = _utc_iso()
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    INSERT INTO model_context_limits
                        (limit_key, harness, model, soft_limit_tokens, hard_window_tokens, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(limit_key) DO UPDATE SET
                        soft_limit_tokens = excluded.soft_limit_tokens,
                        hard_window_tokens = excluded.hard_window_tokens,
                        updated_at = excluded.updated_at
                    """,
                    (limit_key, h, m, soft, hard, now),
                )
                con.commit()
                row = con.execute(
                    "SELECT * FROM model_context_limits WHERE limit_key = ?", (limit_key,)
                ).fetchone()
                return dict(row)
            finally:
                con.close()

    def delete_model_context_limit(self, harness: str, model: str) -> bool:
        limit_key = f"{str(harness or '*').strip().lower() or '*'}::{str(model or '*').strip() or '*'}"
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute("DELETE FROM model_context_limits WHERE limit_key = ?", (limit_key,))
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def resolve_model_context_limit(self, harness: str, model: str | None) -> dict[str, Any] | None:
        import fnmatch

        h = str(harness or "").strip().lower()
        m = str(model or "").strip()
        candidates = []
        if h and m:
            candidates.append(f"{h}::{m}")
        if m:
            candidates.append(f"*::{m}")
        with self._lock:
            con = self._connect()
            try:
                for key in candidates:
                    row = con.execute(
                        "SELECT * FROM model_context_limits WHERE limit_key = ?", (key,)
                    ).fetchone()
                    if row is not None:
                        return dict(row)
                # Glob wildcard patterns like gpt-* or gemini-4-* (specific harness first, then *)
                if m:
                    rows = con.execute(
                        "SELECT * FROM model_context_limits WHERE model LIKE '%*%' OR model LIKE '%?%'"
                    ).fetchall()
                    for target_h in (h, "*"):
                        for row in rows:
                            if row["harness"] == target_h and row["model"] != "*" and fnmatch.fnmatch(m, row["model"]):
                                return dict(row)
                for key in ([f"{h}::*"] if h else []) + ["*::*"]:
                    row = con.execute(
                        "SELECT * FROM model_context_limits WHERE limit_key = ?", (key,)
                    ).fetchone()
                    if row is not None:
                        return dict(row)
                return None
            finally:
                con.close()

    # ------------------------------------------------------------------
    # Mobile / Tailscale Idempotency Receipts (D8-1)
    # ------------------------------------------------------------------
    def get_idempotency_receipt(self, receipt_key: str) -> dict[str, Any] | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT response_json FROM idempotency_receipts WHERE receipt_key = ?",
                    (receipt_key,),
                ).fetchone()
                if row is None:
                    return None
                return json.loads(row["response_json"])
            finally:
                con.close()

    def save_idempotency_receipt(self, receipt_key: str, *, scope: str, response: dict[str, Any]) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    INSERT OR REPLACE INTO idempotency_receipts
                        (receipt_key, scope, response_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (receipt_key, scope, json.dumps(response, ensure_ascii=False), _utc_iso()),
                )
                con.commit()
            finally:
                con.close()
