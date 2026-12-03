from __future__ import annotations

import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from flowforge.config import FlowForgeConfig
from flowforge.executor.engine import start_run


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _write_fake_agy(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1]\n"
        "if 'FAIL_SD' in prompt:\n"
        "    print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "    print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': '', 'denied_actions': [{'action': 'command'}]}}), flush=True)\n"
        "    sys.exit(0)\n"
        "if 'INT_NOW' in prompt:\n"
        "    print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "    print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'ERROR', 'error': 'interrupted', 'finished_reason': 'interrupted'}}), flush=True)\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 0, 'step_type': 'user_input', 'state': 'DONE'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'ok:' + prompt}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _unit(uid: int, *, prompt=None, script=None):
    return {
        "id": uid,
        "scope": None,
        "source_branch": None,
        "target_branch": None,
        "caption": f"unit {uid}",
        "prompt": prompt,
        "script": script,
        "note": None,
    }


class ExecutorEngineTests(unittest.TestCase):
    def test_executes_mixed_prompt_and_script_plan_to_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            proj = root / "repo"
            proj.mkdir()
            _init_git_repo(proj)
            fake_agy = _write_fake_agy(root / "fake_agy.py")

            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "units": [
                            _unit(1, prompt="step1"),
                            _unit(2, script="echo hello > generated.txt"),
                            _unit(3, prompt="step3"),
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cfg = FlowForgeConfig(
                agy_executable=str(fake_agy),
                agy_data_dir=root / "agy_data",
                protocol_log_dir=root / "logs",
                runs_dir=root / "runs",
                timezone=ZoneInfo("Asia/Shanghai"),
            )
            state = start_run(
                plan_path=plan_path,
                project_root=proj,
                conversation_id="conv-e2e",
                run_id="run-1",
                config=cfg,
            )
            self.assertEqual(state["status"], "completed")
            self.assertEqual(state["last_unit_id"], 3)
            self.assertEqual(state["next_unit_index"], 3)
            self.assertEqual((proj / "generated.txt").read_text(encoding="utf-8").strip(), "hello")

            attempt2 = json.loads(
                (root / "runs" / "run-1" / "units" / "unit-2-attempt-1.json").read_text(encoding="utf-8")
            )
            self.assertFalse(attempt2["reality_before"]["dirty"])
            self.assertTrue(attempt2["reality_after"]["dirty"])
            self.assertIn("?? generated.txt", attempt2["reality_after"]["status_lines"])

    def test_stops_without_retry_on_soft_deny_script_failure_or_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            proj = root / "repo"
            proj.mkdir()
            fake_agy = _write_fake_agy(root / "fake_agy.py")
            cfg = FlowForgeConfig(
                agy_executable=str(fake_agy),
                agy_data_dir=root / "agy_data",
                protocol_log_dir=root / "logs",
                runs_dir=root / "runs",
            )

            # Soft-deny stops on unit 1 and never executes unit 2
            plan_sd = root / "plan_sd.json"
            plan_sd.write_text(
                json.dumps(
                    {"units": [_unit(1, prompt="FAIL_SD"), _unit(2, script="touch should_not_exist")]}
                ),
                encoding="utf-8",
            )
            s_sd = start_run(
                plan_path=plan_sd,
                project_root=proj,
                conversation_id="conv-sd",
                run_id="run-sd",
                config=cfg,
            )
            self.assertEqual(s_sd["status"], "failed")
            self.assertEqual(s_sd["next_unit_index"], 0)
            self.assertTrue(s_sd["needs_state_confirmation"])
            self.assertFalse((proj / "should_not_exist").exists())

            # Interrupt stops cleanly with interrupted status
            plan_int = root / "plan_int.json"
            plan_int.write_text(
                json.dumps({"units": [_unit(1, prompt="INT_NOW")]}),
                encoding="utf-8",
            )
            s_int = start_run(
                plan_path=plan_int,
                project_root=proj,
                conversation_id="conv-int",
                run_id="run-int",
                config=cfg,
            )
            self.assertEqual(s_int["status"], "interrupted")
            self.assertTrue(s_int["needs_state_confirmation"])

            # Script issue exit code is flagged as issue_detected and stops
            plan_iss = root / "plan_iss.json"
            plan_iss.write_text(
                json.dumps({"units": [_unit(1, script="exit 2"), _unit(2, script="echo after")]}),
                encoding="utf-8",
            )
            s_iss = start_run(
                plan_path=plan_iss,
                project_root=proj,
                conversation_id="conv-iss",
                run_id="run-iss",
                config=cfg,
                issue_exit_codes=[2],
            )
            self.assertEqual(s_iss["status"], "failed")
            self.assertEqual(s_iss["last_outcome"], "issue_detected")
