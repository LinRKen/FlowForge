"""D3 Context Budget, Smart Packing, and AGY-Style Context Minimap computation."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Sequence

from .models import CanonicalTurn

DEFAULT_HARNESS_SOFT_LIMITS: dict[str, int] = {
    "agy": 120_000,
    "codex": 100_000,
    "claude": 120_000,
    "kimi": 96_000,
    "deepseek": 64_000,
    "deepseek-codex": 64_000,
    "deepseek-cc": 64_000,
    "deepseek_dsh": 64_000,
}


def estimate_text_tokens(text: str | None) -> int:
    """Fast CJK-aware token estimator (~1.5 chars/tok CJK, ~4 chars/tok Latin)."""
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        code = ord(ch)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0x3000 <= code <= 0x303F
            or 0xFF00 <= code <= 0xFFEF
        ):
            cjk += 1
        else:
            other += 1
    return max(1, int(math.ceil(cjk / 1.5 + other / 4.0)))


def estimate_turn_tokens(turn: CanonicalTurn | dict[str, Any]) -> int:
    if isinstance(turn, CanonicalTurn):
        usage = turn.token_usage if isinstance(turn.token_usage, dict) else None
        if usage:
            out_t = usage.get("output_tokens") or usage.get("completion_tokens") or 0
            if isinstance(out_t, (int, float)) and out_t > 0:
                return estimate_text_tokens(turn.user_text) + int(out_t)
        ev_text = " ".join(
            str(e.get("path") or e.get("command") or "")
            for e in (turn.tool_evidence or [])
            if isinstance(e, dict)
        )
        return (
            estimate_text_tokens(turn.user_text)
            + estimate_text_tokens(turn.assistant_text)
            + estimate_text_tokens(turn.tool_summary)
            + estimate_text_tokens(ev_text)
            + 16
        )

    # Dict format (either CanonicalLedger JSONL dict or FFa turn dict)
    u = str(turn.get("user_text") or "")
    a = str(turn.get("assistant_text") or "")
    if not u and isinstance(turn.get("inputs"), list):
        u = "\n".join(str(x.get("text") or x.get("raw_content") or "") for x in turn["inputs"] if isinstance(x, dict))
    if not a and isinstance(turn.get("outputs"), list):
        a = "\n".join(str(x.get("text") or "") for x in turn["outputs"] if isinstance(x, dict))
    tsum = str(turn.get("tool_summary") or "")
    return estimate_text_tokens(u) + estimate_text_tokens(a) + estimate_text_tokens(tsum) + 16


def resolve_soft_limit_tokens(
    state_db: Any | None,
    *,
    harness: str = "agy",
    model: str | None = None,
) -> int:
    h = (harness or "agy").strip().lower() or "agy"
    if state_db is not None and hasattr(state_db, "resolve_model_context_limit"):
        try:
            custom = state_db.resolve_model_context_limit(h, model or "*")
            if isinstance(custom, dict) and isinstance(custom.get("soft_limit_tokens"), int):
                return max(4000, int(custom["soft_limit_tokens"]))
        except Exception:
            pass
    return DEFAULT_HARNESS_SOFT_LIMITS.get(h, 100_000)


def _format_middle_summary(
    middle: Sequence[CanonicalTurn],
    *,
    ledger_path: Path | str | None = None,
) -> CanonicalTurn:
    bullets: list[str] = []
    for t in middle:
        st_tag = f" [{t.status}]" if t.status and t.status != "completed" else ""
        u_snip = t.user_text.replace("\n", " ").strip()[:140]
        a_snip = t.assistant_text.replace("\n", " ").strip()[:180]
        ev_parts: list[str] = []
        for ev in (t.tool_evidence or [])[:4]:
            if not isinstance(ev, dict):
                continue
            if ev.get("kind") == "file_change" and ev.get("path"):
                ev_parts.append(str(ev["path"]))
            elif ev.get("kind") == "command" and ev.get("command"):
                ev_parts.append(f"`{str(ev['command'])[:40]}`")
        tool_part = f" | 证据: {', '.join(ev_parts)}" if ev_parts else (f" | 工具: {t.tool_summary[:100]}" if t.tool_summary else "")
        bullets.append(f"- [seq {t.seq}{st_tag}] U: {u_snip} -> A: {a_snip}{tool_part}")

    hint = f"；完整原始账本位于 `{ledger_path}`，如需细节可按需只读查阅" if ledger_path else ""
    return CanonicalTurn(
        seq=middle[-1].seq,
        turn_id=f"compacted-{middle[0].seq}-{middle[-1].seq}",
        origin_harness="canonical-compactor",
        ts=middle[-1].ts,
        user_text=f"（以下为第 {middle[0].seq}–{middle[-1].seq} 轮结构化摘要{hint}）",
        assistant_text="\n".join(bullets),
        tool_summary="",
        status="completed",
        summary_meta={
            "compressed": True,
            "seq_start": middle[0].seq,
            "seq_end": middle[-1].seq,
            "turn_count": len(middle),
            "ledger_path": str(ledger_path) if ledger_path else None,
        },
    )


def pack_turns_for_budget(
    turns: Sequence[CanonicalTurn],
    *,
    soft_limit_tokens: int = 100_000,
    keep_recent: int = 12,
    max_turns_verbatim: int = 36,
    ledger_path: Path | str | None = None,
) -> tuple[list[CanonicalTurn], dict[str, Any]]:
    """D3 smart packer: verbatim up to budget; when exceeded, keep Turn 1 + recent N verbatim + middle summary."""
    turn_list = list(turns)
    total_tokens = sum(estimate_turn_tokens(t) for t in turn_list)
    if not turn_list:
        return [], {"compressed": False, "estimated_tokens": 0, "soft_limit_tokens": soft_limit_tokens}

    if total_tokens <= soft_limit_tokens and len(turn_list) <= max_turns_verbatim:
        return turn_list, {
            "compressed": False,
            "estimated_tokens": total_tokens,
            "soft_limit_tokens": soft_limit_tokens,
        }

    # Preserve Turn 1 (project goal/charter) + recent `keep_recent` turns verbatim
    if len(turn_list) <= keep_recent + 2:
        return turn_list, {
            "compressed": False,
            "estimated_tokens": total_tokens,
            "soft_limit_tokens": soft_limit_tokens,
        }

    first_turn = turn_list[0]
    tail = turn_list[-keep_recent:]
    middle = turn_list[1:-keep_recent]
    summary_turn = _format_middle_summary(middle, ledger_path=ledger_path)
    packed = [first_turn, summary_turn, *tail]
    packed_tokens = sum(estimate_turn_tokens(t) for t in packed)
    return packed, {
        "compressed": True,
        "estimated_tokens": total_tokens,
        "packed_tokens": packed_tokens,
        "soft_limit_tokens": soft_limit_tokens,
        "compressed_seq_start": middle[0].seq,
        "compressed_seq_end": middle[-1].seq,
        "compressed_count": len(middle),
    }


def build_context_minimap(
    raw_turns: Sequence[dict[str, Any]],
    *,
    soft_limit_tokens: int,
    harness: str = "agy",
    model: str | None = None,
    keep_recent: int = 12,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build AGY-style Left Context Minimap payload (compressed ranges vs uncompressed turn ticks)."""
    turns = list(raw_turns)
    per_turn_tokens = [estimate_turn_tokens(t) for t in turns]
    total_tokens = sum(per_turn_tokens)
    limit = max(4000, int(soft_limit_tokens))
    ratio = round(total_tokens / float(limit), 4) if limit > 0 else 0.0

    def _preview(t: dict[str, Any]) -> str:
        u = str(t.get("user_text") or "").strip()
        if not u and isinstance(t.get("inputs"), list):
            u = " ".join(str(x.get("text") or x.get("raw_content") or "") for x in t["inputs"] if isinstance(x, dict)).strip()
        return u.replace("\n", " ")[:120] or "(空消息)"

    def _turn_seq(t: dict[str, Any], idx: int) -> int:
        raw_seq = t.get("seq")
        if isinstance(raw_seq, int):
            return raw_seq
        return idx + 1

    def _turn_status(t: dict[str, Any]) -> str:
        st = str(t.get("turn_status") or t.get("status") or "completed").strip().lower()
        if st in ("interrupted", "canceled", "interrupted_or_unknown"):
            return "interrupted"
        if st in ("failed", "error", "timed_out"):
            return "failed"
        return "completed"

    should_compress = (total_tokens > limit or len(turns) > 36) and len(turns) > (keep_recent + 2)
    segments: list[dict[str, Any]] = []

    if not should_compress:
        for idx, t in enumerate(turns):
            seq = _turn_seq(t, idx)
            segments.append(
                {
                    "kind": "turn",
                    "seq_start": seq,
                    "seq_end": seq,
                    "turn_indices": [idx],
                    "tokens": per_turn_tokens[idx],
                    "preview": _preview(t),
                    "summary": "",
                    "status": _turn_status(t),
                    "harness": str(t.get("origin_harness") or t.get("source") or harness),
                }
            )
    else:
        # Turn 1 verbatim
        segments.append(
            {
                "kind": "turn",
                "seq_start": _turn_seq(turns[0], 0),
                "seq_end": _turn_seq(turns[0], 0),
                "turn_indices": [0],
                "tokens": per_turn_tokens[0],
                "preview": _preview(turns[0]),
                "summary": "",
                "status": _turn_status(turns[0]),
                "harness": str(turns[0].get("origin_harness") or turns[0].get("source") or harness),
                "pinned_first": True,
            }
        )
        # Middle compressed block
        mid_start = 1
        mid_end = len(turns) - keep_recent
        mid_slice = turns[mid_start:mid_end]
        mid_tokens = sum(per_turn_tokens[mid_start:mid_end])
        summary_lines = [
            f"#{_turn_seq(t, mid_start + i)}: {_preview(t)[:70]}"
            for i, t in enumerate(mid_slice[:8])
        ]
        if len(mid_slice) > 8:
            summary_lines.append(f"… 共折叠 {len(mid_slice)} 轮对话")
        segments.append(
            {
                "kind": "compressed",
                "seq_start": _turn_seq(mid_slice[0], mid_start),
                "seq_end": _turn_seq(mid_slice[-1], mid_end - 1),
                "turn_indices": list(range(mid_start, mid_end)),
                "turn_count": len(mid_slice),
                "tokens": mid_tokens,
                "preview": f"已压缩第 {_turn_seq(mid_slice[0], mid_start)}–{_turn_seq(mid_slice[-1], mid_end - 1)} 轮（{len(mid_slice)} 轮）",
                "summary": "\n".join(summary_lines),
                "status": "compressed",
                "harness": "summary",
                "ledger_path": str(ledger_path) if ledger_path else None,
            }
        )
        # Recent tail verbatim
        for idx in range(mid_end, len(turns)):
            t = turns[idx]
            seq = _turn_seq(t, idx)
            segments.append(
                {
                    "kind": "turn",
                    "seq_start": seq,
                    "seq_end": seq,
                    "turn_indices": [idx],
                    "tokens": per_turn_tokens[idx],
                    "preview": _preview(t),
                    "summary": "",
                    "status": _turn_status(t),
                    "harness": str(t.get("origin_harness") or t.get("source") or harness),
                }
            )

    return {
        "harness": harness,
        "model": model or "",
        "soft_limit_tokens": limit,
        "estimated_tokens": total_tokens,
        "ratio": ratio,
        "compressed": should_compress,
        "turn_count": len(turns),
        "segments": segments,
    }
