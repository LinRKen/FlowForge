from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from operation.notify import make_record, receive_event
from operation.output import EventError, assistant_message, event_payload, load_output, main


ROOT = Path(__file__).resolve().parents[2]


class OutputTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="output-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.message = "  中文回复\r\n$HOME; $(printf untouched); 'quoted'\n"
        self.payload = {
            "type": "synthetic-local-check",
            "thread-id": "thread-test",
            "turn-id": "turn-test",
            "input-messages": ["原始输入\n"],
            "last-assistant-message": self.message,
            "unknown-field": [1, {"keep": True}],
        }
        self.raw = json.dumps(self.payload, ensure_ascii=False)
        self.path = receive_event(self.raw, self.directory / "history")

    def test_reads_full_record_and_extracts_unchanged_text(self) -> None:
        before = self.path.read_bytes()
        record = load_output(self.path)[1]["notify"]
        self.assertEqual(event_payload(record), self.payload)
        self.assertEqual(assistant_message(record), self.message)
        self.assertEqual(record["raw_argument"], self.raw)
        self.assertEqual(self.path.read_bytes(), before)

    def test_checks_thread_before_returning_output(self) -> None:
        record = load_output(self.path)[1]["notify"]
        self.assertEqual(assistant_message(record, thread_id="thread-test"), self.message)
        with self.assertRaisesRegex(EventError, "thread-id 不匹配"):
            assistant_message(record, thread_id="other-thread")

    def test_validates_identifiers_and_input_types(self) -> None:
        for field, value in (
            ("type", None), ("thread-id", ""), ("turn-id", 123),
            ("input-messages", "not-a-list"), ("input-messages", ["text", None]),
        ):
            with self.subTest(field=field, value=value):
                payload = {**self.payload, field: value}
                record = make_record(json.dumps(payload))
                with self.assertRaisesRegex(EventError, field):
                    assistant_message(record)

    def test_missing_null_and_non_text_responses_report_errors(self) -> None:
        for value in (None, 123, ["text"]):
            with self.subTest(value=value):
                payload = {**self.payload, "last-assistant-message": value}
                with self.assertRaisesRegex(EventError, "不是字符串"):
                    assistant_message(make_record(json.dumps(payload)))
        payload = self.payload.copy()
        del payload["last-assistant-message"]
        with self.assertRaisesRegex(EventError, "缺少 last-assistant-message"):
            assistant_message(make_record(json.dumps(payload)))

    def test_empty_reply_is_distinct_from_missing_reply(self) -> None:
        payload = {**self.payload, "last-assistant-message": ""}
        self.assertEqual(assistant_message(make_record(json.dumps(payload))), "")

    def test_rejects_parse_errors_and_non_object_payloads(self) -> None:
        with self.assertRaisesRegex(EventError, "原始通知解析失败"):
            assistant_message(make_record("{invalid"))
        for raw in ("null", "[]", "123"):
            with self.subTest(raw=raw), self.assertRaisesRegex(EventError, "payload 必须是 JSON 对象"):
                assistant_message(make_record(raw))

    def test_unreadable_invalid_and_non_object_files_report_errors(self) -> None:
        invalid = self.directory / "invalid.json"
        for content in (b"{truncated", b"\xff", b"[]"):
            invalid.write_bytes(content)
            with self.subTest(content=content), self.assertRaises(EventError):
                load_output(invalid)
        with self.assertRaisesRegex(EventError, "无法读取历史文件"):
            load_output(self.directory / "missing.json")

    def test_cli_outputs_only_original_reply(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = main(["--history", str(self.path), "--thread", "thread-test"])
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue(), self.message)

    def test_cli_json_includes_path_and_complete_original_record(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = main(["--history", str(self.path), "--json"])
        self.assertEqual(result, 0)
        document = json.loads(output.getvalue())
        self.assertEqual(document["history_file"], str(self.path.resolve()))
        self.assertEqual(document["line"], 1)
        self.assertEqual(document["record"], load_output(self.path)[1])
        self.assertEqual(document["record"]["notify"]["payload"], self.payload)

    def test_cli_failure_has_no_stdout_or_traceback(self) -> None:
        for arguments in (
            ["--history", str(self.path), "--thread", "other-thread"],
            ["--history", str(self.directory / "missing.json")],
        ):
            output, error = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                result = main(arguments)
            self.assertEqual(result, 2)
            self.assertEqual(output.getvalue(), "")
            self.assertIn("错误：", error.getvalue())
            self.assertNotIn("Traceback", error.getvalue())

    def test_reader_script_runs_from_another_directory(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "operation/output.py"),
             "--history", str(self.path), "--thread", "thread-test"],
            cwd=self.directory, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.message.encode("utf-8"))
        self.assertEqual(result.stderr, b"")

    def test_selects_latest_output_or_explicit_physical_line(self) -> None:
        first_record = load_output(self.path)[1]
        # Write directly to the same day regardless of the wall-clock date in this test.
        with self.path.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"type": "input", "message": "next input"}) + "\n")
            output.write(json.dumps({**first_record, "message": "second", "notify": make_record(json.dumps(
                {**self.payload, "last-assistant-message": "second"}))}) + "\n")
            output.write(json.dumps({"type": "delivery", "returncode": 0}) + "\n")
        self.assertEqual(load_output(self.path)[0], 3)
        self.assertEqual(load_output(self.path, line=1)[0], 1)
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            self.assertEqual(main(["--history", str(self.path)]), 0)
        self.assertEqual(text.getvalue(), "second")
        for line in (0, -1, 2, 5):
            with self.subTest(line=line), self.assertRaises(EventError):
                load_output(self.path, line=line)

    def test_json_can_inspect_notify_errors_without_text_extraction(self) -> None:
        path = receive_event("{broken", self.directory / "history")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["--history", str(path), "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["record"]["notify"]["raw_argument"], "{broken")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--history", str(path)]), 2)

    def test_rejects_non_object_embedded_notify(self) -> None:
        self.path.write_text(json.dumps({"type": "output", "notify": None}) + "\n", encoding="utf-8")
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            self.assertEqual(main(["--history", str(self.path)]), 2)
        self.assertIn("notify 记录必须是 JSON 对象", error.getvalue())

    def test_no_output_is_reported_even_if_inputs_exist(self) -> None:
        self.path.write_text(json.dumps({"type": "input"}) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(EventError, "没有 output"):
            load_output(self.path)


if __name__ == "__main__":
    unittest.main()
