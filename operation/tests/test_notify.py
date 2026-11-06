from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from operation.notify import main, make_record, receive_event
from operation.history import HISTORY_TIMEZONE, HistoryError


ROOT = Path(__file__).resolve().parents[2]


class NotifyTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="notify-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.history = self.directory / "history"
        self.payload = {
            "type": "synthetic-local-check",
            "thread-id": "thread-test",
            "turn-id": "turn-test",
            "input-messages": ["第一条输入", "另一条输入\n"],
            "last-assistant-message": "  原始回复\r\n$HOME; $(printf untouched)\n",
            "unknown-field": {"keep": True},
        }
        self.raw = json.dumps(self.payload, ensure_ascii=False, indent=2)

    def records(self) -> list[dict]:
        return [json.loads(line) for path in sorted(self.history.rglob("*.jsonl"))
                for line in path.read_text(encoding="utf-8").splitlines()]

    def test_output_contains_original_argument_and_complete_notify(self) -> None:
        path = receive_event(self.raw, self.history)
        record = self.records()[0]
        self.assertEqual(path.parent, self.history / "thread-test")
        self.assertEqual(record["type"], "output")
        self.assertEqual(record["thread_id"], self.payload["thread-id"])
        self.assertEqual(record["turn_id"], self.payload["turn-id"])
        self.assertEqual(record["event_type"], self.payload["type"])
        self.assertEqual(record["message"], self.payload["last-assistant-message"])
        self.assertEqual(record["notify"]["raw_argument"], self.raw)
        self.assertEqual(record["notify"]["payload"], self.payload)
        self.assertIsNone(record["notify"]["parse_error"])
        self.assertEqual(record["recorded_at"], record["notify"]["received_at"])
        self.assertNotIn("event_file", record)
        self.assertNotIn("request_id", record)
        self.assertEqual(list(self.directory.rglob("*.json")), [])
        self.assertEqual(path.read_bytes().count(b"\n"), 1)

    def test_invalid_and_missing_arguments_are_saved_as_unassigned_output(self) -> None:
        for raw in (None, "{incomplete"):
            with self.subTest(raw=raw), contextlib.redirect_stderr(io.StringIO()):
                argv = ["--history-dir", str(self.history)]
                if raw is not None:
                    argv.append(raw)
                self.assertEqual(main(argv), 2)
        records = self.records()
        self.assertEqual(len(records), 2)
        self.assertEqual({r["notify"]["raw_argument"] for r in records}, {None, "{incomplete"})
        self.assertTrue(all(r["notify"]["parse_error"] is not None for r in records))
        self.assertTrue(all(r["thread_id"] is None and r["message"] is None for r in records))
        self.assertEqual(len(list((self.history / "_unassigned").glob("*.jsonl"))), 1)

    def test_non_object_json_is_preserved_for_later_validation(self) -> None:
        path = receive_event('["unexpected-shape"]', self.history)
        record = json.loads(path.read_text())
        self.assertEqual(record["notify"]["payload"], ["unexpected-shape"])
        self.assertIsNone(record["notify"]["parse_error"])
        self.assertIsNone(record["thread_id"])
        self.assertIn("validation_error", record)

    def test_duplicate_callbacks_append_to_same_daily_file(self) -> None:
        first = receive_event(self.raw, self.history)
        second = receive_event(self.raw, self.history)
        self.assertEqual(first, second)
        self.assertEqual(len(self.records()), 2)

    def test_concurrent_callbacks_append_complete_records(self) -> None:
        with ThreadPoolExecutor(max_workers=4) as executor:
            paths = list(executor.map(lambda _: receive_event(self.raw, self.history), range(12)))
        self.assertEqual(len(set(paths)), 1)
        records = self.records()
        self.assertEqual(len(records), 12)
        self.assertTrue(all(record["notify"]["payload"] == self.payload for record in records))
        self.assertEqual(list(self.directory.rglob("*.json")), [])

    def test_callback_script_can_run_from_another_directory(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "operation/notify.py"),
             "--history-dir", str(self.history), self.raw],
            cwd=self.directory, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(list(self.directory.rglob("*.json")), [])

    def test_callback_uses_configured_history_and_timezone(self) -> None:
        configured_history = self.directory / "configured-history"
        config = self.directory / "config.yaml"
        config.write_text(
            f"""paths:
  conversation_history: '{configured_history}'
timezone: UTC
""",
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "operation/notify.py"),
             "--config", str(config), self.raw],
            cwd=self.directory, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = list(configured_history.rglob("*.jsonl"))
        self.assertEqual(len(paths), 1)
        record = json.loads(paths[0].read_text(encoding="utf-8"))
        self.assertEqual(record["recorded_at"][-6:], "+00:00")

    def test_incomplete_callbacks_keep_full_notify_and_validation_error(self) -> None:
        for overrides in (
            {"last-assistant-message": None}, {"thread-id": "../escape"},
            {"turn-id": None}, {"input-messages": "not a list"},
        ):
            with self.subTest(overrides=overrides):
                payload = {**self.payload, **overrides}
                path = receive_event(json.dumps(payload), self.history)
                record = json.loads(path.read_text().splitlines()[-1])
                self.assertEqual(record["notify"]["payload"], payload)
                self.assertIn("validation_error", record)
                if "thread-id" in overrides:
                    self.assertEqual(path.parent.name, "_unassigned")
                    self.assertIsNone(record["thread_id"])
                else:
                    self.assertEqual(path.parent.name, "thread-test")
                    self.assertIsNone(record["message"])

    def test_empty_output_is_recorded_without_inventing_a_result(self) -> None:
        raw = json.dumps({**self.payload, "last-assistant-message": ""})
        receive_event(raw, self.history)
        self.assertEqual(self.records()[0]["message"], "")
        self.assertNotIn("status", self.records()[0])

    def test_history_failure_reports_error_without_fallback_event_file(self) -> None:
        self.history.write_text("not a directory", encoding="utf-8")
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            result = main(["--history-dir", str(self.history), self.raw])
        self.assertEqual(result, 1)
        self.assertIn("保存输出历史失败", error.getvalue())
        self.assertNotIn("已保存", error.getvalue())
        self.assertEqual(list(self.directory.rglob("*.json")), [])

    def test_receiver_propagates_history_failure(self) -> None:
        with patch("operation.notify.append_record", side_effect=HistoryError("磁盘已满")):
            with self.assertRaisesRegex(HistoryError, "磁盘已满"):
                receive_event(self.raw, self.history)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_output_day_uses_receive_time_even_if_write_finishes_after_midnight(self) -> None:
        received = datetime(2026, 11, 2, 23, 59, 59, tzinfo=HISTORY_TIMEZONE)
        later = datetime(2026, 11, 3, 0, 0, 2, tzinfo=HISTORY_TIMEZONE)
        with (
            patch("operation.notify.current_time", return_value=received),
            patch("operation.history.current_time", return_value=later),
        ):
            receive_event(self.raw, self.history)
        self.assertTrue((self.history / "thread-test/2026-11-02.jsonl").is_file())
        self.assertFalse((self.history / "thread-test/2026-11-03.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
