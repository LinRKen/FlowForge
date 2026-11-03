from __future__ import annotations

import json
import multiprocessing
import subprocess
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from operation.history import DEFAULT_HISTORY_DIR, HistoryError, append_record
from operation.notify import receive_event
from operation.prompt import send_prompt


ROOT = Path(__file__).resolve().parents[2]


def append_from_process(arguments: tuple[str, int]) -> None:
    directory, number = arguments
    append_record("concurrent-thread", {
        "type": "output", "number": number, "message": "并发写入\n" + "x" * 20000,
    }, Path(directory), recorded_at=datetime(2026, 11, 2, 10, tzinfo=timezone.utc))


class HistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="history-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_one_file_per_thread_and_shanghai_day(self) -> None:
        before_midnight = datetime(2026, 11, 2, 15, 59, 59, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 11, 2, 16, 0, 1, tzinfo=timezone.utc)
        first = append_record("thread-a", {"type": "input", "request_id": "local-only"},
                              self.directory, recorded_at=before_midnight)
        same = append_record("thread-a", {"type": "delivery", "request_id": "local-only"},
                             self.directory, recorded_at=before_midnight)
        next_day = append_record("thread-a", {"type": "output", "turn_id": "a-turn"},
                                 self.directory, recorded_at=after_midnight)
        other = append_record("thread-b", {"type": "output"}, self.directory, recorded_at=after_midnight)
        self.assertEqual(first, self.directory / "thread-a/2026-11-02.jsonl")
        self.assertEqual(first, same)
        self.assertEqual(len(first.read_text().splitlines()), 2)
        self.assertEqual(next_day.name, "2026-11-03.jsonl")
        self.assertEqual(other.parent.name, "thread-b")
        self.assertEqual(json.loads(next_day.read_text())["recorded_at"], "2026-11-03T00:00:01.000000+08:00")
        self.assertEqual(DEFAULT_HISTORY_DIR, ROOT / "runtime/history")

    def test_multiline_text_is_one_line_and_round_trips_exactly(self) -> None:
        message = "  中文\r\n$HOME; $(printf untouched)\n\t末尾空格  \n"
        path = append_record("thread-a", {"type": "input", "message": message}, self.directory)
        content = path.read_bytes()
        self.assertEqual(content.count(b"\n"), 1)
        self.assertEqual(json.loads(content)["message"], message)

    def test_sender_and_receiver_share_thread_history_across_midnight(self) -> None:
        thread_id = "00000000-0000-4000-8000-000000000002"
        before = datetime(2026, 11, 2, 15, 59, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 2, 16, 0, 1, tzinfo=timezone.utc)
        with (
            patch("operation.history.current_time", return_value=before),
            patch("operation.prompt.subprocess.run", return_value=subprocess.CompletedProcess((), 0, b"", b"")),
        ):
            send_prompt(thread_id, "原始 prompt\r\n", history_dir=self.directory)
        raw = json.dumps({
            "type": "synthetic-local-check", "thread-id": thread_id, "turn-id": "synthetic-turn",
            "input-messages": ["原始 prompt\r\n"], "last-assistant-message": "原始回复\r\n",
        })
        with patch("operation.notify.current_time", return_value=after):
            history_path = receive_event(raw, self.directory)
        first_day = self.directory / thread_id / "2026-11-02.jsonl"
        next_day = self.directory / thread_id / "2026-11-03.jsonl"
        first_records = [json.loads(line) for line in first_day.read_text().splitlines()]
        last_record = json.loads(next_day.read_text())
        self.assertEqual([entry["type"] for entry in first_records], ["input", "delivery"])
        self.assertEqual(first_records[0]["message"], "原始 prompt\r\n")
        self.assertEqual(last_record["message"], "原始回复\r\n")
        self.assertEqual(history_path, next_day)
        self.assertEqual(last_record["notify"]["raw_argument"], raw)
        self.assertNotIn("event_file", last_record)
        self.assertNotIn("request_id", last_record)

    def test_processes_append_without_losing_or_interleaving_lines(self) -> None:
        with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as executor:
            list(executor.map(append_from_process, [(str(self.directory), number) for number in range(32)]))
        lines = (self.directory / "concurrent-thread/2026-11-02.jsonl").read_bytes().splitlines()
        records = [json.loads(line) for line in lines]
        self.assertEqual(len(records), 32)
        self.assertEqual({record["number"] for record in records}, set(range(32)))
        self.assertTrue(all(record["message"] == "并发写入\n" + "x" * 20000 for record in records))

    def test_unsafe_identifiers_never_create_history(self) -> None:
        for thread in ("", ".", "..", "../escape", "/absolute", "a/b", "a\\b", "a\nb", " name "):
            with self.subTest(thread=thread), self.assertRaises(ValueError):
                append_record(thread, {"type": "output"}, self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_partial_last_line_is_preserved_and_blocks_append(self) -> None:
        timestamp = datetime(2026, 11, 2, 10, tzinfo=timezone.utc)
        path = append_record("thread-a", {"type": "input"}, self.directory, recorded_at=timestamp)
        content = path.read_bytes() + b'{"type": "out'
        path.write_bytes(content)
        with self.assertRaisesRegex(HistoryError, "末行不完整"):
            append_record("thread-a", {"type": "output"}, self.directory, recorded_at=timestamp)
        self.assertEqual(path.read_bytes(), content)

    def test_rejects_ambiguous_times_and_metadata_overrides(self) -> None:
        with self.assertRaisesRegex(ValueError, "包含时区"):
            append_record("thread-a", {"type": "input"}, self.directory, recorded_at=datetime(2026, 11, 2))
        with self.assertRaisesRegex(ValueError, "不能覆盖"):
            append_record("thread-a", {"thread_id": "another"}, self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
