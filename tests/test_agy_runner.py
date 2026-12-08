from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from flowforge.agy.ids import validate_conversation_id
from flowforge.agy.log import EventLog
from flowforge.agy.runner import run_prompt


def _write_fake_agy(directory: Path, body: str) -> Path:
    script = directory / "fake_agy.py"
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class AgyRunnerTests(unittest.TestCase):
    def test_validate_conversation_id_rejects_traversal(self) -> None:
        self.assertEqual(validate_conversation_id("abc-123_DEF.1"), "abc-123_DEF.1")
        for bad in ("", ".", "..", "../etc", "a/b", "a\\b", "bad id"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_conversation_id(bad)

    def test_successful_run_logs_events_and_does_not_mutate_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_agy = _write_fake_agy(
                root,
                """
import json, sys
args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
conv = args[args.index("--conversation") + 1]
print(json.dumps({"event": "init", "conversation_id": conv, "init": {"cwd": "."}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 2, "state": "DONE", "step_type": "user_input"}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 3, "state": "DONE", "step_type": "agent_response", "text_delta": "ECHO:" + prompt}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": "ECHO:" + prompt, "duration_seconds": 0.1, "usage": {"total_tokens": 5}}}), flush=True)
""",
            )
            prompt_text = "Exact user prompt without markers"
            result = run_prompt(
                prompt_text,
                conversation_id="conv-001",
                cwd=root,
                agy_executable=str(fake_agy),
                log_dir=root / "logs",
                timezone=ZoneInfo("Asia/Shanghai"),
            )
            self.assertEqual(result.outcome, "completed")
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.result_status, "SUCCESS")
            self.assertEqual(result.response_text, "ECHO:" + prompt_text)
            self.assertEqual(result.observed_step_indices, (2, 3))
            self.assertEqual(result.user_step_indices, (2,))
            self.assertFalse(result.permission_denied_detected)
            self.assertEqual(result.tool_errors, ())
            self.assertIsNotNone(result.log_path)
            lines = [
                json.loads(line)
                for line in result.log_path.read_text(encoding="utf-8").splitlines()
            ]
            kinds = [item["kind"] for item in lines]
            self.assertEqual(
                kinds,
                ["invocation_start", "stream_event", "stream_event", "stream_event", "stream_event", "invocation_end"],
            )
            self.assertEqual(lines[0]["payload"]["prompt"], prompt_text)

    def test_soft_deny_exit_zero_is_flagged_as_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_agy = _write_fake_agy(
                root,
                r"""
import json, sys
conv = "conv-sd"
sys.stderr.write('jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied.\n')
sys.stderr.flush()
print(json.dumps({"event": "init", "conversation_id": conv}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 0, "state": "DONE", "step_type": "user_input"}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command"}}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": "", "denied_actions": [{"action": "command", "display_name": "Bash"}]}}), flush=True)
""",
            )
            result = run_prompt(
                "Run echo test",
                conversation_id="conv-sd",
                cwd=root,
                agy_executable=str(fake_agy),
                log_dir=root / "logs",
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.result_status, "SUCCESS")
            self.assertTrue(result.permission_denied_detected)
            self.assertEqual(result.outcome, "failed")
            self.assertGreaterEqual(len(result.permission_denials), 1)

    def test_tool_error_in_step_update_marks_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_agy = _write_fake_agy(
                root,
                """
import json
conv = "conv-tool-err"
print(json.dumps({"event": "init", "conversation_id": conv}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 0, "state": "DONE", "step_type": "user_input"}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "error": {"type": "exec", "message": "boom"}}}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": "done"}}), flush=True)
""",
            )
            result = run_prompt(
                "Run tool",
                conversation_id="conv-tool-err",
                cwd=root,
                agy_executable=str(fake_agy),
                log_dir=root / "logs",
            )
            self.assertEqual(result.outcome, "failed")
            self.assertEqual(len(result.tool_errors), 1)
            self.assertEqual(result.tool_errors[0]["tool_name"], "run_command")

    def test_interrupted_result_is_classified_as_interrupted_or_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_agy = _write_fake_agy(
                root,
                """
import json, sys
conv = "conv-int"
print(json.dumps({"event": "init", "conversation_id": conv}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 0, "state": "DONE", "step_type": "user_input"}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": conv, "status": "ERROR", "response": "", "error": "interrupted", "finished_reason": "interrupted"}}), flush=True)
sys.exit(1)
""",
            )
            result = run_prompt(
                "Long task",
                conversation_id="conv-int",
                cwd=root,
                agy_executable=str(fake_agy),
                log_dir=root / "logs",
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.finished_reason, "interrupted")
            self.assertEqual(result.outcome, "interrupted_or_unknown")

    def test_warn_after_emits_timeout_warning_without_killing_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_agy = _write_fake_agy(
                root,
                """
import json, sys, time
conv = "conv-warn"
print(json.dumps({"event": "init", "conversation_id": conv}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 0, "state": "DONE", "step_type": "user_input"}}), flush=True)
time.sleep(0.35)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "Finished slowly"}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": "Finished slowly"}}), flush=True)
""",
            )
            emitted: list[dict] = []
            result = run_prompt(
                "Slow long turn",
                conversation_id="conv-warn",
                cwd=root,
                agy_executable=str(fake_agy),
                log_dir=root / "logs",
                print_timeout=None,
                warn_after="0.1s",
                on_event=emitted.append,
            )
            self.assertEqual(result.outcome, "completed")
            self.assertEqual(result.response_text, "Finished slowly")
            self.assertNotIn("--print-timeout", result.command)
            warnings = [ev for ev in emitted if ev.get("event") == "timeout_warning"]
            self.assertGreaterEqual(len(warnings), 1)
            self.assertEqual(warnings[0]["warn_after"], "0.1s")
            self.assertIn("进程仍在继续执行", warnings[0]["message"])

    def test_effort_passed_unless_model_slug_already_encodes_tier(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_agy = _write_fake_agy(
                root,
                """
import json
conv = "conv-eff"
print(json.dumps({"event": "init", "conversation_id": conv}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 0, "state": "DONE", "step_type": "user_input"}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "ok"}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": "ok"}}), flush=True)
""",
            )
            r1 = run_prompt(
                "Base non-orchestrator slug check",
                conversation_id="conv-eff",
                cwd=root,
                agy_executable=str(fake_agy),
                log_dir=root / "logs",
                model="gemini-4-neon",
                effort="high",
            )
            self.assertEqual(r1.outcome, "completed")
            self.assertIn("--effort", r1.command)
            self.assertEqual(r1.command[r1.command.index("--effort") + 1], "high")

            r2 = run_prompt(
                "Orchestrator check",
                conversation_id="conv-eff",
                cwd=root,
                agy_executable=str(fake_agy),
                log_dir=root / "logs",
                model="gemini-pro-orchestrator-neon",
                effort="high",
            )
            self.assertEqual(r2.outcome, "completed")
            self.assertNotIn("--effort", r2.command)

            r3 = run_prompt(
                "Variant slug check",
                conversation_id="conv-eff",
                cwd=root,
                agy_executable=str(fake_agy),
                log_dir=root / "logs",
                model="gemini-4-neon-high",
                effort="low",
            )
            self.assertEqual(r3.outcome, "completed")
            self.assertNotIn("--effort", r3.command)
