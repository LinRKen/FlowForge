from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from experiments.operation.migrate_event_history import migrate
from operation.history import append_record
from operation.notify import make_record


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="migration-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.events = self.root / "events"
        self.events.mkdir()
        self.raw = json.dumps({
            "type": "synthetic-local-check", "thread-id": "thread-test", "turn-id": "turn-test",
            "input-messages": ["prompt\r\n"], "last-assistant-message": "reply\r\n", "unknown": 123,
        })
        self.envelope = make_record(self.raw)
        self.event = self.events / "old-event.json"
        self.event.write_text(json.dumps(self.envelope), encoding="utf-8")

    def test_converts_existing_output_preserves_input_and_removes_copied_event(self) -> None:
        timestamp = datetime.fromisoformat(self.envelope["received_at"])
        path = append_record("thread-test", {"type": "input", "message": "prompt\r\n"},
                             self.root / "history", recorded_at=timestamp)
        original_input = path.read_bytes()
        append_record("thread-test", {"type": "output", "message": "reply\r\n", "turn_id": "turn-test",
                                      "event_type": "synthetic-local-check", "event_file": str(self.event)},
                      self.root / "history", recorded_at=timestamp)
        result = migrate(self.root)
        self.assertTrue(path.read_bytes().startswith(original_input))
        records = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1]["notify"], self.envelope)
        self.assertNotIn("event_file", records[1])
        self.assertFalse(self.events.exists())
        self.assertEqual(result["converted_outputs"], 1)
        self.assertEqual(result["appended_outputs"], 0)
        self.assertEqual(migrate(self.root)["converted_outputs"], 0)

    def test_unreferenced_event_is_embedded_before_deletion(self) -> None:
        result = migrate(self.root)
        paths = list((self.root / "history").rglob("*.jsonl"))
        self.assertEqual(len(paths), 1)
        self.assertEqual(json.loads(paths[0].read_text())["notify"], self.envelope)
        self.assertEqual(result["appended_outputs"], 1)
        self.assertFalse(self.event.exists())

    def test_failure_preserves_original_event(self) -> None:
        with patch("experiments.operation.migrate_event_history.save_output_history", side_effect=OSError("磁盘已满")):
            with self.assertRaises(OSError):
                migrate(self.root)
        self.assertEqual(json.loads(self.event.read_text()), self.envelope)


if __name__ == "__main__":
    unittest.main()
