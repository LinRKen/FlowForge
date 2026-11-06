"""Expose turn-scoped input/output views derived from raw app-server records."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from flowforge.config import ConfigError, load_config
from flowforge.interfaces.logs import InterfaceError, ProtocolRecord, follow_records, iter_records
from flowforge.listener.log import validate_thread_id


@dataclass(frozen=True)
class TurnInput:
    item_id: str | None
    client_id: str | None
    content: Any


@dataclass(frozen=True)
class TurnOutput:
    item_id: str
    phase: str | None
    text: str
    completed: bool


@dataclass(frozen=True)
class ConversationTurn:
    thread_id: str
    turn_id: str
    source: str
    status: str | None
    started_at: str | None
    completed_at: str
    start_observed: bool
    inputs: tuple[TurnInput, ...]
    outputs: tuple[TurnOutput, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "source": self.source,
            "status": self.status,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "start_observed": self.start_observed,
            "inputs": [vars(item) for item in self.inputs],
            "outputs": [vars(item) for item in self.outputs],
        }


def _upsert_item(state: dict[str, Any], item: dict[str, Any], method: str) -> None:
    item_type = item.get("type")
    item_id = item.get("id")
    if item_type == "userMessage":
        client_id = item.get("clientId")
        key = str(item_id or client_id or f"unidentified-{len(state['inputs'])}")
        state["inputs"][key] = TurnInput(
            item_id=item_id if isinstance(item_id, str) else None,
            client_id=client_id if isinstance(client_id, str) else None,
            content=item.get("content"),
        )
    elif item_type == "agentMessage" and isinstance(item_id, str):
        output = state["outputs"].setdefault(
            item_id,
            {"item_id": item_id, "phase": None, "text": "", "completed": False},
        )
        if isinstance(item.get("phase"), str):
            output["phase"] = item["phase"]
        if isinstance(item.get("text"), str):
            output["text"] = item["text"]
        if method == "item/completed":
            output["completed"] = True
        elif method == "turn/summary" and item.get("completedAtMs") is not None:
            output["completed"] = True


def iter_turns(records: Iterable[ProtocolRecord]) -> Iterator[ConversationTurn]:
    """Group items by thread and turn IDs, emitting when turn/completed arrives."""
    states: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        thread_id = record.thread_id
        turn_id = record.turn_id
        if thread_id is None or turn_id is None:
            continue
        key = (thread_id, turn_id)
        state = states.setdefault(
            key,
            {
                "thread_id": thread_id,
                "turn_id": turn_id,
                "started_at": None,
                "start_observed": False,
                "inputs": {},
                "outputs": {},
            },
        )
        method = record.method
        params = record.params
        turn_value = params.get("turn")

        if method == "turn/started":
            state["start_observed"] = True
            state["started_at"] = record.recorded_at

        item = params.get("item")
        if method in {"item/started", "item/completed"} and isinstance(item, dict):
            _upsert_item(state, item, method)

        if method == "item/agentMessage/delta":
            item_id = params.get("itemId")
            delta = params.get("delta")
            if isinstance(item_id, str) and isinstance(delta, str):
                output = state["outputs"].setdefault(
                    item_id,
                    {"item_id": item_id, "phase": None, "text": "", "completed": False},
                )
                output["text"] += delta

        if method != "turn/completed":
            continue

        # The final turn summary can fill items whose live notifications were
        # missed if the listener attached while a turn was already running.
        if isinstance(turn_value, dict) and isinstance(turn_value.get("items"), list):
            for summary_item in turn_value["items"]:
                if isinstance(summary_item, dict):
                    _upsert_item(state, summary_item, "turn/summary")

        status = turn_value.get("status") if isinstance(turn_value, dict) else None
        yield ConversationTurn(
            thread_id=thread_id,
            turn_id=turn_id,
            source="unknown",
            status=status if isinstance(status, str) else None,
            started_at=state["started_at"],
            completed_at=record.recorded_at,
            start_observed=state["start_observed"],
            inputs=tuple(state["inputs"].values()),
            outputs=tuple(TurnOutput(**output) for output in state["outputs"].values()),
        )
        states.pop(key, None)


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read input/output views grouped by app-server thread and turn IDs."
    )
    parser.add_argument("--thread", required=True, help="Codex thread ID")
    parser.add_argument("--config", type=Path, help="Path to FlowForge YAML config")
    parser.add_argument("--log-dir", type=Path, help="Protocol log root (overrides config)")
    parser.add_argument("--day", type=date.fromisoformat, help="Read only this YYYY-MM-DD log")
    parser.add_argument("--follow", action="store_true", help="Wait for completed turns")
    parser.add_argument(
        "--from-beginning",
        action="store_true",
        help="With --follow, include existing records from today's log",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = create_parser()
    args = parser.parse_args(argv)
    if args.from_beginning and not args.follow:
        parser.error("--from-beginning requires --follow")
    if args.follow and args.day is not None:
        parser.error("--day cannot be combined with --follow")
    try:
        config = load_config(args.config)
        validate_thread_id(args.thread)
        log_dir = args.log_dir if args.log_dir is not None else config.protocol_log_dir
        records = (
            follow_records(
                args.thread,
                log_dir=log_dir,
                from_beginning=args.from_beginning,
                timezone=config.timezone,
            )
            if args.follow
            else iter_records(args.thread, log_dir=log_dir, day=args.day)
        )
        for turn in iter_turns(records):
            print(json.dumps(turn.as_dict(), ensure_ascii=False, separators=(",", ":")), flush=True)
    except (ConfigError, InterfaceError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
