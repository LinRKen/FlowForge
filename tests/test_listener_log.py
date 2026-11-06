from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from flowforge.defaults import DEFAULT_APP_SERVER_SOCKET, DEFAULT_CODEX_EXECUTABLE, DEFAULT_LOG_DIR
from flowforge.listener.app_server import create_parser
from flowforge.listener.log import ProtocolLog, validate_thread_id


class ProtocolLogTests(unittest.TestCase):
    def test_appends_raw_messages_to_thread_daily_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            logger = ProtocolLog("thread-123", Path(temporary_directory))
            timestamp = datetime(2026, 11, 4, 9, 30, tzinfo=timezone.utc)
            client_message = {"method": "turn/start", "params": {"prompt": "hello"}}
            server_message = {"method": "turn/completed", "params": {"status": "interrupted"}}

            destination = logger.record("client", client_message, recorded_at=timestamp)
            logger.record("server", server_message, recorded_at=timestamp)

            self.assertEqual(
                destination,
                Path(temporary_directory) / "2026-11-04" / "thread-123.jsonl",
            )
            entries = [json.loads(line) for line in destination.read_text().splitlines()]
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0]["direction"], "client")
            self.assertEqual(entries[0]["message"], client_message)
            self.assertEqual(entries[1]["direction"], "server")
            self.assertEqual(entries[1]["message"], server_message)
            self.assertEqual(set(entries[0]), {"recorded_at", "direction", "message"})

    def test_path_uses_shanghai_calendar_day(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            logger = ProtocolLog("thread-123", Path(temporary_directory))
            timestamp = datetime(2026, 11, 4, 18, 0, tzinfo=timezone.utc)
            self.assertEqual(
                logger.path_for(timestamp),
                Path(temporary_directory) / "2026-11-05" / "thread-123.jsonl",
            )

    def test_rejects_thread_id_that_is_not_a_filename_component(self) -> None:
        for thread_id in ("../other", "thread/id", "", " white space"):
            with self.subTest(thread_id=thread_id):
                with self.assertRaises(ValueError):
                    validate_thread_id(thread_id)


class ListenerCliTests(unittest.TestCase):
    def test_cli_uses_temporary_defaults(self) -> None:
        args = create_parser().parse_args(["--thread", "thread-123"])
        self.assertIsNone(args.socket)
        self.assertIsNone(args.codex)
        self.assertIsNone(args.log_dir)
        self.assertEqual(DEFAULT_APP_SERVER_SOCKET.name, "app-server-control.sock")
        self.assertEqual(DEFAULT_CODEX_EXECUTABLE, "codex")
        self.assertEqual(DEFAULT_LOG_DIR.name, "logs")


if __name__ == "__main__":
    unittest.main()
