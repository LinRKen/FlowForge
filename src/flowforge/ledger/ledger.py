"""Star-topology Canonical Conversation Ledger with locking and anti-loop dedup."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .models import CanonicalTurn, atomic_write_json, now_utc_iso

SYNC_DELTA_BLOCK_RE = re.compile(
    r"<(ra-sync-only|synced-history-delta|ffa-ui-protocol|ffa-skills-index|ffa-skill-activation|ffa-rules|ffa-team-message)(?:\s+[^>]*)?>.*?</\1>\s*",
    re.DOTALL,
)


def strip_sync_wrappers(text: str) -> str:
    return SYNC_DELTA_BLOCK_RE.sub("", text).strip()


def compute_turn_key(user_text: str, assistant_text: str) -> str:
    norm_u = strip_sync_wrappers(user_text).strip()
    norm_a = assistant_text.strip()
    digest = hashlib.sha256(f"{norm_u}\n---\n{norm_a}".encode("utf-8")).hexdigest()[:24]
    return digest


@contextlib.contextmanager
def thread_flock(locks_dir: Path, thread_name: str) -> Iterator[None]:
    locks_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", thread_name)
    lock_path = locks_dir / f"{safe}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Thread {thread_name!r} is currently locked by another sync/switch process: {lock_path}") from exc
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class CanonicalLedger:
    def __init__(self, path: Path) -> None:
        self.path = path

    def read_turns(self) -> list[CanonicalTurn]:
        if not self.path.exists():
            return []
        turns: list[CanonicalTurn] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            turns.append(CanonicalTurn.from_dict(json.loads(s)))
        turns.sort(key=lambda t: t.seq)
        return turns

    def latest_seq(self) -> int:
        turns = self.read_turns()
        return turns[-1].seq if turns else 0

    def append_turns(
        self,
        origin_harness: str,
        raw_turns: list[dict],
    ) -> list[CanonicalTurn]:
        if not raw_turns:
            return []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existing = self.read_turns()
        next_seq = (existing[-1].seq if existing else 0) + 1
        existing_keys = {compute_turn_key(t.user_text, t.assistant_text) for t in existing}

        appended: list[CanonicalTurn] = []
        for item in raw_turns:
            u = strip_sync_wrappers(str(item.get("user_text", ""))).strip()
            a = str(item.get("assistant_text", "")).strip()
            if not u and not a:
                continue
            key = compute_turn_key(u, a)
            if key in existing_keys:
                continue
            existing_keys.add(key)
            turn = CanonicalTurn(
                seq=next_seq,
                turn_id=str(item.get("turn_id") or uuid.uuid4()),
                origin_harness=origin_harness,
                ts=str(item.get("ts") or now_utc_iso()),
                user_text=u,
                assistant_text=a,
                tool_summary=str(item.get("tool_summary", "")).strip(),
                native_refs=dict(item.get("native_refs") or {}),
                status=str(item.get("status") or "completed"),
                error=str(item["error"]).strip() if item.get("error") else None,
                tool_evidence=list(item.get("tool_evidence") or []),
                token_usage=dict(item["token_usage"]) if isinstance(item.get("token_usage"), dict) else None,
                summary_meta=dict(item["summary_meta"]) if isinstance(item.get("summary_meta"), dict) else None,
            )
            appended.append(turn)
            next_seq += 1

        if appended:
            with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                for t in appended:
                    fh.write(json.dumps(t.to_dict(), ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        return appended

    def truncate_to_seq(
        self,
        to_seq: int,
        *,
        backup_dir: Path | None = None,
    ) -> tuple[list[CanonicalTurn], list[CanonicalTurn], str | None]:
        """Truncate ledger to turns with seq <= to_seq after writing a timestamped backup."""
        if to_seq < 0:
            raise ValueError(f"to_seq must be >= 0, got {to_seq}")
        existing = self.read_turns()
        kept = [t for t in existing if t.seq <= to_seq]
        dropped = [t for t in existing if t.seq > to_seq]

        backup_path_str: str | None = None
        if dropped and self.path.exists():
            bdir = backup_dir or (self.path.parent / ".backups")
            bdir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            bpath = bdir / f"{self.path.stem}.{stamp}-{uuid.uuid4().hex[:6]}.jsonl"
            bpath.write_text(self.path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
            backup_path_str = str(bpath)

        if dropped or not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            text = "".join(json.dumps(t.to_dict(), ensure_ascii=False) + "\n" for t in kept)
            tmp_path = self.path.with_name(f".{self.path.name}.tmp-{uuid.uuid4().hex[:8]}")
            try:
                tmp_path.write_text(text, encoding="utf-8", newline="\n")
                os.replace(tmp_path, self.path)
            except Exception:
                if tmp_path.exists():
                    tmp_path.unlink()
                raise

        return kept, dropped, backup_path_str


def compact_delta_turns(
    turns: list[CanonicalTurn],
    *,
    max_turns: int = 36,
    max_chars: int = 120_000,
    keep_recent: int = 12,
    soft_limit_tokens: int | None = None,
    ledger_path: Path | str | None = None,
) -> list[CanonicalTurn]:
    """Fold oversized cross-platform deltas into Turn 1 + structured middle summary + recent verbatim turns (D3)."""
    from .context_budget import pack_turns_for_budget

    eff_limit = soft_limit_tokens if (isinstance(soft_limit_tokens, int) and soft_limit_tokens > 0) else max(4000, max_chars // 3)
    packed, _meta = pack_turns_for_budget(
        turns,
        soft_limit_tokens=eff_limit,
        keep_recent=keep_recent,
        max_turns_verbatim=max_turns,
        ledger_path=ledger_path,
    )
    return packed
