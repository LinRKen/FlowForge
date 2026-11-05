from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from flowforge.defaults import LOG_TIMEZONE
from flowforge.listener.log import ProtocolLog
from flowforge.interfaces.logs import (
    InterfaceError,
    ProtocolRecord,
    follow_records,
    iter_records,
    main,
)


def make_record(day: int, method: str, turn_id: str, direction: str = "server") -> dict:
    return {
        "recorded_at": datetime(2026, 11, day, 10, 0, tzinfo=timezone.utc).isoformat(),
        "direction": direction,
        "message": {
            "method": method,
            "params": {
                "threadId": "thread-123",
                "turnId": turn_id,
                "item": {"type": "agentMessage", "text": "原始回复"},
            },
        },
    }


class LogInterfaceTests(unittest.TestCase):
    def test_reads_across_days_and_filters_without_changing_messages(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            first = make_record(3, "item/started", "turn-a")
            second = make_record(4, "turn/completed", "turn-a")
            third = make_record(4, "turn/completed", "turn-b", direction="client")
            for day, value in ((3, first), (4, second), (4, third)):
                destination = root / f"2026-11-{day:02d}" / "thread-123.jsonl"
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("a", encoding="utf-8") as output:
                    output.write(json.dumps(value, ensure_ascii=False) + "\n")

            actual = list(iter_records("thread-123", log_dir=root, method="turn/completed", turn_id="turn-a"))

            self.assertEqual(len(actual), 1)
            self.assertEqual(actual[0].message, second["message"])
            self.assertEqual(actual[0].thread_id, "thread-123")
            self.assertEqual(actual[0].turn_id, "turn-a")
            self.assertEqual(actual[0].item_type, "agentMessage")

    def test_explicit_day_reads_only_that_daily_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            value = make_record(4, "turn/completed", "turn-a")
            destination = root / "2026-11-04" / "thread-123.jsonl"
            destination.parent.mkdir(parents=True)
            destination.write_text(json.dumps(value) + "\n", encoding="utf-8")

            actual = list(iter_records("thread-123", log_dir=root, day=date(2026, 11, 4)))

            self.assertEqual([item.as_dict() for item in actual], [value])

    def test_rejects_malformed_line_with_file_and_line_number(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            destination = root / "2026-11-04" / "thread-123.jsonl"
            destination.parent.mkdir(parents=True)
            destination.write_text("not-json\n", encoding="utf-8")

            with self.assertRaisesRegex(InterfaceError, r"thread-123\.jsonl:1: invalid JSONL"):
                list(iter_records("thread-123", log_dir=root))

    def test_follow_from_beginning_yields_existing_raw_record(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            today = datetime.now(LOG_TIMEZONE).date().isoformat()
            destination = root / today / "thread-123.jsonl"
            destination.parent.mkdir(parents=True)
            value = make_record(4, "turn/completed", "turn-a")
            value["recorded_at"] = datetime.now(LOG_TIMEZONE).isoformat()
            destination.write_text(json.dumps(value) + "\n", encoding="utf-8")
            records = follow_records("thread-123", log_dir=root, from_beginning=True)
            try:
                actual = next(records)
            finally:
                records.close()

            self.assertEqual(actual.as_dict(), value)

    def test_follow_waits_for_and_reads_newly_appended_record(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            logger = ProtocolLog("thread-123", root)
            today_file = logger.path_for()
            today_file.parent.mkdir(parents=True)
            today_file.write_text("", encoding="utf-8")
            records = follow_records(
                "thread-123", log_dir=root, poll_interval=0.01
            )

            def append_later() -> None:
                time.sleep(0.05)
                logger.record("server", {"method": "turn/completed", "params": {"turnId": "turn-live"}})

            writer = threading.Thread(target=append_later)
            writer.start()
            try:
                actual = next(records)
            finally:
                records.close()
                writer.join(timeout=2)

            self.assertEqual(actual.method, "turn/completed")
            self.assertEqual(actual.turn_id, "turn-live")

    def test_cli_emits_one_machine_readable_json_record_per_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            value = make_record(4, "turn/completed", "turn-a")
            destination = root / "2026-11-04" / "thread-123.jsonl"
            destination.parent.mkdir(parents=True)
            destination.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["--thread", "thread-123", "--log-dir", str(root)])

            self.assertEqual(result, 0)
            self.assertEqual(json.loads(stdout.getvalue()), value)

    def test_protocol_record_exposes_json_rpc_fields_without_mutating_message(self) -> None:
        raw_message = {
            "method": "item/completed",
            "params": {"threadId": "thread-123", "turnId": "turn-a", "item": {"type": "reasoning"}},
        }
        record = ProtocolRecord.from_mapping(
            {
                "recorded_at": "2026-11-04T12:00:00+08:00",
                "direction": "server",
                "message": raw_message,
            },
            source=Path("memory.jsonl"),
            line_number=1,
        )
        self.assertEqual(record.method, "item/completed")
        self.assertEqual(record.thread_id, "thread-123")
        self.assertEqual(record.turn_id, "turn-a")
        self.assertEqual(record.item_type, "reasoning")
        self.assertEqual(record.message, raw_message)


if __name__ == "__main__":
    unittest.main()
