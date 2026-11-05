from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from flowforge.interfaces.logs import ProtocolRecord
from flowforge.interfaces.turns import iter_turns, main


def protocol_record(method: str, params: dict, line_number: int) -> ProtocolRecord:
    return ProtocolRecord.from_mapping(
        {
            "recorded_at": f"2026-11-04T12:00:{line_number:02d}+08:00",
            "direction": "server",
            "message": {"method": method, "params": params},
        },
        source=Path("memory.jsonl"),
        line_number=line_number,
    )


class TurnInterfaceTests(unittest.TestCase):
    def test_groups_user_and_assistant_items_by_thread_and_turn(self) -> None:
        thread_id = "thread-123"
        turn_id = "turn-interrupted"
        content = [{"type": "text", "text": "hello"}]
        records = [
            protocol_record("turn/started", {
                "threadId": thread_id,
                "turn": {"id": turn_id, "status": "inProgress"},
            }, 1),
            protocol_record("item/started", {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {"type": "userMessage", "id": "input-1", "clientId": "client-1", "content": content},
            }, 2),
            protocol_record("item/completed", {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {"type": "userMessage", "id": "input-1", "clientId": "client-1", "content": content},
            }, 3),
            protocol_record("item/started", {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {"type": "agentMessage", "id": "output-1", "phase": "final_answer", "text": ""},
            }, 4),
            protocol_record("item/agentMessage/delta", {
                "threadId": thread_id,
                "turnId": turn_id,
                "itemId": "output-1",
                "delta": "partial",
            }, 5),
            protocol_record("turn/completed", {
                "threadId": thread_id,
                "turn": {"id": turn_id, "status": "interrupted", "items": []},
            }, 6),
        ]

        actual = list(iter_turns(records))

        self.assertEqual(len(actual), 1)
        turn = actual[0]
        self.assertEqual((turn.thread_id, turn.turn_id), (thread_id, turn_id))
        self.assertEqual(turn.source, "unknown")
        self.assertEqual(turn.status, "interrupted")
        self.assertTrue(turn.start_observed)
        self.assertEqual(len(turn.inputs), 1)
        self.assertEqual(turn.inputs[0].content, content)
        self.assertEqual(len(turn.outputs), 1)
        self.assertEqual(turn.outputs[0].text, "partial")
        self.assertFalse(turn.outputs[0].completed)
        self.assertEqual(json.loads(json.dumps(turn.as_dict()))["status"], "interrupted")

    def test_completion_summary_can_supply_items_if_listener_attached_late(self) -> None:
        thread_id = "thread-123"
        turn_id = "turn-late-attach"
        records = [
            protocol_record("turn/completed", {
                "threadId": thread_id,
                "turn": {
                    "id": turn_id,
                    "status": "completed",
                    "items": [
                        {"type": "userMessage", "id": "input-1", "content": [{"type": "text", "text": "late"}]},
                        {"type": "agentMessage", "id": "output-1", "phase": "final_answer", "text": "reply", "completedAtMs": 2},
                    ],
                },
            }, 1),
        ]

        turn = next(iter_turns(records))

        self.assertFalse(turn.start_observed)
        self.assertEqual(turn.status, "completed")
        self.assertEqual(turn.inputs[0].content[0]["text"], "late")
        self.assertEqual(turn.outputs[0].text, "reply")
        self.assertTrue(turn.outputs[0].completed)

    def test_does_not_emit_turn_without_turn_completed(self) -> None:
        record = protocol_record("turn/started", {
            "threadId": "thread-123",
            "turn": {"id": "still-running", "status": "inProgress"},
        }, 1)
        self.assertEqual(list(iter_turns([record])), [])

    def test_cli_emits_completed_turn_as_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            destination = root / "2026-11-04" / "thread-123.jsonl"
            destination.parent.mkdir(parents=True)
            event = {
                "recorded_at": "2026-11-04T12:00:00+08:00",
                "direction": "server",
                "message": {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread-123",
                        "turn": {
                            "id": "turn-cli",
                            "status": "completed",
                            "items": [
                                {"type": "userMessage", "id": "input", "content": [{"type": "text", "text": "hello"}]},
                                {"type": "agentMessage", "id": "output", "phase": "final_answer", "text": "world", "completedAtMs": 1},
                            ],
                        },
                    },
                },
            }
            destination.write_text(json.dumps(event) + "\n", encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["--thread", "thread-123", "--log-dir", str(root)])

            self.assertEqual(result, 0)
            value = json.loads(stdout.getvalue())
            self.assertEqual(value["turn_id"], "turn-cli")
            self.assertEqual(value["inputs"][0]["content"][0]["text"], "hello")
            self.assertEqual(value["outputs"][0]["text"], "world")


if __name__ == "__main__":
    unittest.main()
