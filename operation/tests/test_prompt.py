from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from operation.prompt import main, read_prompt, send_prompt


ROOT = Path(__file__).resolve().parents[2]
THREAD_ID = "00000000-0000-4000-8000-000000000001"


class PromptOperationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="prompt-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.history = self.directory / "history"
        self.history_args = ["--history-dir", str(self.history)]

    def records(self) -> list[dict]:
        return [json.loads(line) for path in sorted(self.history.rglob("*.jsonl"))
                for line in path.read_text(encoding="utf-8").splitlines()]

    def test_reads_prompt_from_message_file_and_stdin(self) -> None:
        prompt = "first line\nsecond line; $HOME; $(printf untouched)"
        self.assertEqual(read_prompt(prompt, None), prompt)

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            file_path = Path(directory) / "prompt.txt"
            file_path.write_text(prompt, encoding="utf-8")
            self.assertEqual(read_prompt(None, file_path), prompt)

        with patch("operation.prompt.sys.stdin", io.StringIO(prompt)):
            self.assertEqual(read_prompt(None, None), prompt)

    def test_file_preserves_windows_newlines_and_outer_whitespace(self) -> None:
        prompt = "  中文 prompt\r\n保留换行\r\n"
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            file_path = Path(directory) / "prompt.txt"
            file_path.write_bytes(prompt.encode("utf-8"))
            self.assertEqual(read_prompt(None, file_path), prompt)

    def test_rejects_empty_prompt(self) -> None:
        with self.assertRaisesRegex(ValueError, "不能为空"):
            read_prompt("  \n", None)

    def test_passes_prompt_as_one_argument_and_returns_exit_code(self) -> None:
        prompt = "first line\nsecond line; $HOME; $(printf untouched)"
        with patch("operation.prompt.subprocess.run") as run:
            run.return_value.returncode = 17
            run.return_value.stdout = b""
            run.return_value.stderr = b""
            result = send_prompt(THREAD_ID, prompt, codex_command="codex-test", history_dir=self.history)

        self.assertEqual(result, 17)
        run.assert_called_once_with(
            ("codex-test", "queue", "--thread", THREAD_ID, "--message", prompt),
            check=False, capture_output=True,
        )
        records = self.records()
        self.assertEqual([record["type"] for record in records], ["input", "delivery"])
        self.assertEqual(records[0]["message"], prompt)
        self.assertEqual(records[0]["request_id"], records[1]["request_id"])
        self.assertEqual(records[1]["returncode"], 17)

    def test_cli_supports_stdin_and_explicit_thread(self) -> None:
        prompt = "prompt from stdin\n"
        with (
            patch("operation.prompt.sys.stdin", io.StringIO(prompt)),
            patch("operation.prompt.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = b""
            run.return_value.stderr = b""
            result = main(["--thread", THREAD_ID, "--codex", "codex-test", *self.history_args])

        self.assertEqual(result, 0)
        run.assert_called_once_with(
            ("codex-test", "queue", "--thread", THREAD_ID, "--message", prompt),
            check=False, capture_output=True,
        )

    def test_cli_rejects_empty_thread_without_dispatching(self) -> None:
        with (
            patch("operation.prompt.sys.stdin", io.StringIO("prompt")),
            patch("operation.prompt.subprocess.run") as run,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = main(["--thread", " ", *self.history_args])

        self.assertEqual(result, 2)
        run.assert_not_called()

    def test_cli_reports_missing_codex_command(self) -> None:
        with (
            patch("operation.prompt.subprocess.run", side_effect=FileNotFoundError),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = main(["--thread", THREAD_ID, "--message", "prompt", *self.history_args])

        self.assertEqual(result, 127)
        self.assertEqual(self.records()[1]["status"], "call_failed")

    def test_cli_reports_permission_error_without_traceback(self) -> None:
        error = io.StringIO()
        with (
            patch("operation.prompt.subprocess.run", side_effect=PermissionError("无执行权限")),
            contextlib.redirect_stderr(error),
        ):
            result = main(["--thread", THREAD_ID, "--message", "prompt", *self.history_args])

        self.assertEqual(result, 2)
        self.assertIn("无执行权限", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())

    def test_cli_delivers_literal_stdin_to_substitute_codex(self) -> None:
        prompt = "  中文 prompt\r\n$HOME; $(printf untouched); 'quoted'\r\n"
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            codex = Path(directory) / "codex-test"
            codex.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "print(json.dumps(sys.argv[1:], ensure_ascii=False))\n"
                "print('queue warning', file=sys.stderr)\n"
                "sys.exit(17)\n",
                encoding="utf-8",
            )
            codex.chmod(0o755)
            result = subprocess.run(
                [
                    sys.executable, "-B", "-m", "operation.prompt",
                    "--thread", THREAD_ID, "--codex", str(codex), *self.history_args,
                ],
                cwd=ROOT,
                input=prompt,
                text=True,
                capture_output=True,
            )

        self.assertEqual(result.returncode, 17)
        self.assertEqual(
            json.loads(result.stdout),
            ["queue", "--thread", THREAD_ID, "--message", prompt],
        )
        self.assertEqual(result.stderr, "queue warning\n")
        records = self.records()
        self.assertEqual(records[0]["message"], prompt)
        self.assertEqual(records[1]["stdout"], result.stdout)
        self.assertEqual(records[1]["stderr"], result.stderr)

    def test_input_is_saved_before_queue_is_started(self) -> None:
        def inspect_input(*args, **kwargs):
            records = self.records()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["type"], "input")
            return subprocess.CompletedProcess(args[0], 0, b"", b"")

        with patch("operation.prompt.subprocess.run", side_effect=inspect_input):
            send_prompt(THREAD_ID, "prompt", history_dir=self.history)

    def test_input_history_failure_prevents_dispatch(self) -> None:
        self.history.write_text("not a directory", encoding="utf-8")
        error = io.StringIO()
        with patch("operation.prompt.subprocess.run") as run, contextlib.redirect_stderr(error):
            result = main(["--thread", THREAD_ID, "--message", "prompt", *self.history_args])
        self.assertEqual(result, 2)
        run.assert_not_called()
        self.assertIn("尚未投递", error.getvalue())

    def test_result_history_failure_is_not_reported_as_queue_failure(self) -> None:
        output, error = io.StringIO(), io.StringIO()
        with (
            patch("operation.prompt.append_record", side_effect=[self.history, OSError("磁盘已满")]),
            patch("operation.prompt.subprocess.run", return_value=subprocess.CompletedProcess(
                (), 0, b"queue result\r\n", b"queue warning\r\n")),
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(error),
        ):
            result = main(["--thread", THREAD_ID, "--message", "prompt", *self.history_args])
        self.assertEqual(result, 2)
        self.assertEqual(output.getvalue(), "queue result\r\n")
        self.assertIn("queue warning\r\n", error.getvalue())
        self.assertIn("queue 已退出（退出码 0）", error.getvalue())
        self.assertIn("保存投递结果失败", error.getvalue())

    def test_interruption_records_uncertain_delivery(self) -> None:
        with (
            patch("operation.prompt.subprocess.run", side_effect=KeyboardInterrupt),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = main(["--thread", THREAD_ID, "--message", "prompt", *self.history_args])
        self.assertEqual(result, 130)
        self.assertEqual(self.records()[1]["status"], "interrupted")
        self.assertIsNone(self.records()[1]["returncode"])

    def test_names_and_paths_are_rejected_without_dispatch(self) -> None:
        for thread in ("my session", "../escape", "thread-123"):
            with self.subTest(thread=thread), patch("operation.prompt.subprocess.run") as run:
                with self.assertRaisesRegex(ValueError, "真实 thread ID"):
                    send_prompt(thread, "prompt", history_dir=self.history)
                run.assert_not_called()
        self.assertFalse(self.history.exists())

    def test_direct_script_uses_explicit_history_from_other_directory(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "operation/prompt.py"),
             "--thread", THREAD_ID, "--message", "  prompt\r\n",
             "--codex", str(self.directory / "missing-codex"), *self.history_args],
            cwd=self.directory, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertEqual(self.records()[0]["message"], "  prompt\r\n")

    def test_repeated_inputs_have_distinct_local_request_ids(self) -> None:
        with patch("operation.prompt.subprocess.run", return_value=subprocess.CompletedProcess((), 0, b"", b"")):
            send_prompt(THREAD_ID, "same prompt", history_dir=self.history)
            send_prompt(THREAD_ID, "same prompt", history_dir=self.history)
        records = self.records()
        self.assertEqual(len(records), 4)
        self.assertNotEqual(records[0]["request_id"], records[2]["request_id"])


if __name__ == "__main__":
    unittest.main()
