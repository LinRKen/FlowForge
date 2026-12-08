from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from flowforge.agy.log import EventLog
from flowforge.interfaces.turns import load_conversation_turns


def _write_transcript(data_dir: Path, conv_id: str, steps: list[dict]) -> Path:
    tp = data_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
    return tp


class TurnAttributionTests(unittest.TestCase):
    def test_distinguishes_tui_and_flowforge_via_exact_step_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data_dir = root / "agy_data"
            log_dir = root / "logs"
            conv_id = "conv-mix"

            _write_transcript(
                data_dir,
                conv_id,
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-02T10:00:00Z",
                        "content": "<USER_REQUEST>\nTUI question\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-02T10:00:02Z",
                        "content": "TUI answer",
                    },
                    {
                        "step_index": 2,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-02T10:01:00Z",
                        "content": "<USER_REQUEST>\nFFa task\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 3,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-02T10:01:05Z",
                        "content": "FFa answer",
                    },
                ],
            )

            elog = EventLog(conv_id, log_dir=log_dir, timezone=ZoneInfo("Asia/Shanghai"))
            elog.record("invocation_start", {"prompt": "FFa task"}, invocation_id="inv-ff-1")
            elog.record(
                "stream_event",
                {"event": "step_update", "step_update": {"step_index": 2, "step_type": "user_input"}},
                invocation_id="inv-ff-1",
            )
            elog.record(
                "invocation_end",
                {"outcome": "completed", "observed_step_indices": [2, 3], "user_step_indices": [2]},
                invocation_id="inv-ff-1",
            )

            turns = load_conversation_turns(conv_id, agy_data_dir=data_dir, log_dir=log_dir)
            self.assertEqual(len(turns), 2)
            self.assertEqual(turns[0].source, "tui")
            self.assertIsNone(turns[0].invocation_id)
            self.assertEqual(turns[0].inputs[0].text, "TUI question")

            self.assertEqual(turns[1].source, "flowforge")
            self.assertEqual(turns[1].invocation_id, "inv-ff-1")
            self.assertEqual(turns[1].invocation_outcome, "completed")
            self.assertEqual(turns[1].inputs[0].text, "FFa task")

    def test_unmatched_turns_stay_unknown_when_logs_are_missing_or_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data_dir = root / "agy_data"
            conv_id = "conv-unk"
            _write_transcript(
                data_dir,
                conv_id,
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "content": "Hello",
                    },
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "content": "Hi",
                    },
                ],
            )
            # Case 1: log_dir does not exist -> unknown
            turns_no_dir = load_conversation_turns(
                conv_id, agy_data_dir=data_dir, log_dir=root / "nonexistent"
            )
            self.assertEqual(turns_no_dir[0].source, "unknown")

            # Case 2: log_dir exists, but an FFa invocation crashed without step_index -> unknown
            log_dir = root / "logs"
            elog = EventLog(conv_id, log_dir=log_dir, timezone=ZoneInfo("Asia/Shanghai"))
            elog.record("invocation_start", {"prompt": "crashed"}, invocation_id="inv-crash")
            turns_incomplete = load_conversation_turns(
                conv_id, agy_data_dir=data_dir, log_dir=log_dir
            )
            self.assertEqual(turns_incomplete[0].source, "unknown")
