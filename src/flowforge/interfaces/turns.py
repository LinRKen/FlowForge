"""Dual-source conversation turn view combining agy transcript.jsonl and FFa event logs."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowforge.agy.ids import validate_conversation_id
from flowforge.config import ConfigError, load_config
from flowforge.interfaces.logs import EventRecord, InterfaceError, iter_records
from flowforge.interfaces.transcript import (
    TranscriptStep,
    extract_user_request_text,
    load_transcript_steps,
)


@dataclass(frozen=True)
class TurnInput:
    step_index: int | None
    transcript_source: str | None
    text: str
    raw_content: str
    created_at: str | None


@dataclass(frozen=True)
class TurnOutput:
    step_index: int | None
    step_type: str | None
    status: str | None
    text: str | None
    model: str | None
    tool_calls: tuple[dict[str, Any], ...]
    error: str | None
    created_at: str | None


@dataclass(frozen=True)
class ConversationTurn:
    conversation_id: str
    turn_index: int
    source: str
    invocation_id: str | None
    invocation_outcome: str | None
    status: str | None
    started_at: str | None
    completed_at: str | None
    step_indices: tuple[int, ...]
    inputs: tuple[TurnInput, ...]
    outputs: tuple[TurnOutput, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "turn_index": self.turn_index,
            "source": self.source,
            "invocation_id": self.invocation_id,
            "invocation_outcome": self.invocation_outcome,
            "status": self.status,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "step_indices": list(self.step_indices),
            "inputs": [vars(item) for item in self.inputs],
            "outputs": [
                {
                    "step_index": item.step_index,
                    "step_type": item.step_type,
                    "status": item.status,
                    "text": item.text,
                    "model": item.model,
                    "tool_calls": list(item.tool_calls),
                    "error": item.error,
                    "created_at": item.created_at,
                }
                for item in self.outputs
            ],
        }


@dataclass(frozen=True)
class _LogIndex:
    step_to_invocation: dict[int, str]
    invocation_meta: dict[str, dict[str, Any]]
    logs_clean: bool


def _build_log_index(records: Iterable[EventRecord], *, log_dir_exists: bool) -> _LogIndex:
    step_to_invocation: dict[int, str] = {}
    invocation_meta: dict[str, dict[str, Any]] = {}
    invocation_steps: dict[str, set[int]] = {}
    invocation_ended: set[str] = set()
    has_invalid = False

    for rec in records:
        inv = rec.invocation_id
        invocation_steps.setdefault(inv, set())
        meta = invocation_meta.setdefault(inv, {})

        if rec.kind == "stream_invalid":
            has_invalid = True
        elif rec.kind == "stream_event":
            if rec.step_index is not None:
                step_to_invocation[rec.step_index] = inv
                invocation_steps[inv].add(rec.step_index)
        elif rec.kind == "invocation_end" and isinstance(rec.payload, dict):
            invocation_ended.add(inv)
            for key in (
                "outcome",
                "result_status",
                "finished_reason",
                "permission_denied_detected",
            ):
                if key in rec.payload:
                    meta[key] = rec.payload[key]
            for list_key in ("observed_step_indices", "user_step_indices"):
                raw_list = rec.payload.get(list_key)
                if isinstance(raw_list, list):
                    for idx in raw_list:
                        if isinstance(idx, int) and not isinstance(idx, bool):
                            step_to_invocation[idx] = inv
                            invocation_steps[inv].add(idx)

    has_unindexed_invocation = any(
        len(steps) == 0 for steps in invocation_steps.values()
    )
    has_unclosed_invocation = any(
        inv not in invocation_ended for inv in invocation_steps
    )
    logs_clean = (
        log_dir_exists
        and not has_invalid
        and not has_unindexed_invocation
        and not has_unclosed_invocation
    )
    return _LogIndex(
        step_to_invocation=step_to_invocation,
        invocation_meta=invocation_meta,
        logs_clean=logs_clean,
    )


def _derive_turn_status(steps: Sequence[TranscriptStep]) -> str | None:
    if not steps:
        return None
    statuses = [s.status for s in steps if s.status is not None]
    types = [s.step_type for s in steps if s.step_type is not None]
    if "CANCELED" in statuses:
        return "CANCELED"
    if "ERROR" in statuses or "ERROR_MESSAGE" in types:
        return "ERROR"
    if "RUNNING" in statuses or "ACTIVE" in statuses:
        return "RUNNING"
    return statuses[-1] if statuses else None


def build_turns(
    conversation_id: str,
    steps: Sequence[TranscriptStep],
    records: Iterable[EventRecord],
    *,
    log_dir_exists: bool = True,
) -> list[ConversationTurn]:
    """Group transcript steps into turns and attach exact FFa/TUI/unknown attribution."""
    conversation_id = validate_conversation_id(conversation_id)
    log_index = _build_log_index(records, log_dir_exists=log_dir_exists)

    grouped: list[list[TranscriptStep]] = []
    for step in steps:
        if step.step_type == "USER_INPUT":
            grouped.append([step])
        else:
            if not grouped:
                grouped.append([step])
            else:
                grouped[-1].append(step)

    turns: list[ConversationTurn] = []
    for turn_index, group in enumerate(grouped):
        inputs: list[TurnInput] = []
        outputs: list[TurnOutput] = []
        step_indices: list[int] = []
        has_valid_user_index = False

        for step in group:
            if step.step_index is not None:
                step_indices.append(step.step_index)
            if step.step_type == "USER_INPUT":
                if step.step_index is not None:
                    has_valid_user_index = True
                raw = step.content or ""
                inputs.append(
                    TurnInput(
                        step_index=step.step_index,
                        transcript_source=step.source,
                        text=extract_user_request_text(raw),
                        raw_content=raw,
                        created_at=step.created_at,
                    )
                )
            else:
                outputs.append(
                    TurnOutput(
                        step_index=step.step_index,
                        step_type=step.step_type,
                        status=step.status,
                        text=step.content,
                        model=step.model,
                        tool_calls=step.tool_calls,
                        error=step.error,
                        created_at=step.created_at,
                    )
                )

        matched_invocations = [
            log_index.step_to_invocation[idx]
            for idx in step_indices
            if idx in log_index.step_to_invocation
        ]
        unique_invocations = list(dict.fromkeys(matched_invocations))

        if len(unique_invocations) == 1:
            inv_id = unique_invocations[0]
            source = "flowforge"
            inv_outcome = log_index.invocation_meta.get(inv_id, {}).get("outcome")
        elif len(unique_invocations) > 1:
            inv_id = None
            source = "unknown"
            inv_outcome = None
        elif has_valid_user_index and log_index.logs_clean:
            inv_id = None
            source = "tui"
            inv_outcome = None
        else:
            inv_id = None
            source = "unknown"
            inv_outcome = None

        timestamps = [s.created_at for s in group if s.created_at is not None]
        turns.append(
            ConversationTurn(
                conversation_id=conversation_id,
                turn_index=turn_index,
                source=source,
                invocation_id=inv_id,
                invocation_outcome=inv_outcome,
                status=_derive_turn_status(group),
                started_at=timestamps[0] if timestamps else None,
                completed_at=timestamps[-1] if timestamps else None,
                step_indices=tuple(step_indices),
                inputs=tuple(inputs),
                outputs=tuple(outputs),
            )
        )

    return turns


def load_conversation_turns(
    conversation_id: str,
    *,
    agy_data_dir: Path | None = None,
    log_dir: Path | None = None,
) -> list[ConversationTurn]:
    """Load native transcript + FFa logs and return source-attributed turns."""
    config = load_config() if agy_data_dir is None or log_dir is None else None
    resolved_data_dir = Path(
        agy_data_dir if agy_data_dir is not None else config.agy_data_dir
    ).expanduser()
    resolved_log_dir = Path(
        log_dir if log_dir is not None else config.protocol_log_dir
    ).expanduser()

    steps = load_transcript_steps(conversation_id, agy_data_dir=resolved_data_dir)
    if resolved_log_dir.is_dir():
        try:
            records = list(iter_records(conversation_id, log_dir=resolved_log_dir))
            log_dir_exists = True
        except InterfaceError:
            records = []
            log_dir_exists = False
    else:
        records = []
        log_dir_exists = False

    return build_turns(
        conversation_id,
        steps,
        records,
        log_dir_exists=log_dir_exists,
    )


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Emit dual-source attributed conversation turns from agy transcript + FFa logs."
    )
    parser.add_argument("--conversation", "--thread", dest="conversation", required=True)
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--agy-data-dir", type=Path, default=None)
    parser.add_argument("--log-dir", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="emit_json", help="Emit JSON array instead of NDJSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = create_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        validate_conversation_id(args.conversation)
        agy_data_dir = args.agy_data_dir if args.agy_data_dir is not None else config.agy_data_dir
        log_dir = args.log_dir if args.log_dir is not None else config.protocol_log_dir
        turns = load_conversation_turns(
            args.conversation,
            agy_data_dir=agy_data_dir,
            log_dir=log_dir,
        )
        if args.emit_json:
            print(json.dumps([t.as_dict() for t in turns], ensure_ascii=False, indent=2))
        else:
            for turn in turns:
                print(json.dumps(turn.as_dict(), ensure_ascii=False, separators=(",", ":")), flush=True)
    except (ConfigError, InterfaceError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
