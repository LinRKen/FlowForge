from __future__ import annotations

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from flowforge.config import FlowForgeConfig
from flowforge.executor.engine import (
    ExecutorError,
    build_inspection_report,
    pause_run,
    resume_run,
    start_run,
)
from flowforge.executor.cli import main as executor_main
from flowforge.executor.state import list_runs


def _write_fake_agy(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1]\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 0, 'step_type': 'user_input', 'state': 'DONE'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'done:' + prompt}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _unit(uid: int, *, prompt=None, script=None):
    return {
        "id": uid,
        "scope": "feat(bp)",
        "source_branch": "feat/x",
        "target_branch": "test/x",
        "caption": f"unit {uid}",
        "prompt": prompt,
        "script": script,
        "note": None,
    }


class ExecutorBreakpointTests(unittest.TestCase):
    def test_breakpoint_pause_inspect_and_explicit_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            proj = root / "proj"
            proj.mkdir()
            fake_agy = _write_fake_agy(root / "fake_agy.py")
            cfg = FlowForgeConfig(
                agy_executable=str(fake_agy),
                agy_data_dir=root / "agy_data",
                protocol_log_dir=root / "logs",
                runs_dir=root / "runs",
            )
            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "units": [
                            _unit(1, prompt="first"),
                            _unit(2, script="echo second >> trace.txt"),
                            _unit(3, script="echo third >> trace.txt"),
                        ]
                    }
                ),
                encoding="utf-8",
            )

            s1 = start_run(
                plan_path=plan_path,
                project_root=proj,
                conversation_id="conv-bp",
                pause_after=[1],
                run_id="run-bp",
                config=cfg,
            )
            self.assertEqual(s1["status"], "paused")
            self.assertEqual(s1["last_unit_id"], 1)
            self.assertEqual(s1["next_unit_index"], 1)
            self.assertFalse((proj / "trace.txt").exists())

            # Inspecting does NOT advance or release the breakpoint
            report = build_inspection_report("run-bp", config=cfg)
            self.assertEqual(report["status"], "paused")
            self.assertEqual(report["unit"]["id"], 1)
            self.assertEqual(report["executed"]["prompt"], "first")
            self.assertEqual(report["received"]["outcome"], "completed")
            self.assertEqual(report["next_unit_on_resume"]["id"], 2)
            self.assertFalse((proj / "trace.txt").exists())

            # Soft pause after unit 2 using pause.flag before resuming
            pause_run("run-bp", config=cfg)
            s2 = resume_run("run-bp", action="next", config=cfg)
            self.assertEqual(s2["status"], "paused")
            self.assertEqual(s2["last_unit_id"], 2)
            self.assertEqual((proj / "trace.txt").read_text(encoding="utf-8").splitlines(), ["second"])

            # Rerun unit 2 explicitly, then resume next to finish unit 3
            s2_rerun = resume_run("run-bp", action="rerun", pause_after=[2], config=cfg)
            self.assertEqual(s2_rerun["status"], "paused")
            self.assertEqual(
                (proj / "trace.txt").read_text(encoding="utf-8").splitlines(),
                ["second", "second"],
            )

            s3 = resume_run("run-bp", action="next", pause_after=[], config=cfg)
            self.assertEqual(s3["status"], "completed")
            self.assertEqual(
                (proj / "trace.txt").read_text(encoding="utf-8").splitlines(),
                ["second", "second", "third"],
            )

    def test_failed_run_requires_confirm_state_before_resume_and_supports_multi_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            proj = root / "proj"
            proj.mkdir()
            fake_agy = _write_fake_agy(root / "fake_agy.py")
            cfg = FlowForgeConfig(
                agy_executable=str(fake_agy),
                agy_data_dir=root / "agy_data",
                protocol_log_dir=root / "logs",
                runs_dir=root / "runs",
            )
            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "units": [
                            _unit(10, script="exit 1"),
                            _unit(20, script="echo recovered > ok.txt"),
                        ]
                    }
                ),
                encoding="utf-8",
            )
            s_fail = start_run(
                plan_path=plan_path,
                project_root=proj,
                conversation_id="conv-multi-1",
                run_id="run-fail",
                config=cfg,
            )
            self.assertEqual(s_fail["status"], "failed")

            with self.assertRaises(ExecutorError):
                resume_run("run-fail", action="goto", goto_unit_id=20, config=cfg)

            s_ok = resume_run(
                "run-fail",
                action="goto",
                goto_unit_id=20,
                confirm_state=True,
                config=cfg,
            )
            self.assertEqual(s_ok["status"], "completed")
            self.assertEqual((proj / "ok.txt").read_text(encoding="utf-8").strip(), "recovered")

            # Second concurrent run for the same project
            plan2 = root / "plan2.json"
            plan2.write_text(json.dumps({"units": [_unit(1, prompt="parallel item")]}), encoding="utf-8")
            start_run(
                plan_path=plan2,
                project_root=proj,
                conversation_id="conv-multi-2",
                run_id="run-other",
                config=cfg,
            )
            runs = list_runs(cfg.runs_dir, project_root=proj)
            self.assertEqual({r["run_id"] for r in runs}, {"run-fail", "run-other"})

    def test_cli_start_inspect_resume_with_agy_overrides(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            proj = root / "proj"
            proj.mkdir()
            fake_agy = root / "fake_agy_cli.py"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "conv = args[args.index('--conversation') + 1]\n"
                "mode = args[args.index('--mode') + 1] if '--mode' in args else None\n"
                "skip = '--dangerously-skip-permissions' in args\n"
                "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
                "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 0, 'step_type': 'user_input', 'state': 'DONE'}}), flush=True)\n"
                "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': f'mode={mode};skip={skip}'}}), flush=True)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)

            cfg = root / "config.yaml"
            cfg.write_text(
                f"""
agy:
  executable: "{fake_agy}"
paths:
  protocol_logs: "{root / 'logs'}"
  runs: "{root / 'runs'}"
""",
                encoding="utf-8",
            )
            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps({"units": [_unit(1, prompt="u1"), _unit(2, prompt="u2")]}),
                encoding="utf-8",
            )

            buf1 = io.StringIO()
            with redirect_stdout(buf1):
                rc1 = executor_main(
                    [
                        "start",
                        "--plan", str(plan_path),
                        "--project", str(proj),
                        "--conversation", "conv-cli",
                        "--pause-after", "1",
                        "--run-id", "run-cli",
                        "--config", str(cfg),
                        "--mode", "auto",
                        "--dangerously-skip-permissions",
                        "--json",
                    ]
                )
            self.assertEqual(rc1, 0)
            self.assertEqual(json.loads(buf1.getvalue())["status"], "paused")

            buf_insp = io.StringIO()
            with redirect_stdout(buf_insp):
                rc_i = executor_main(
                    ["inspect", "--run", "run-cli", "--config", str(cfg), "--json"]
                )
            self.assertEqual(rc_i, 0)
            insp = json.loads(buf_insp.getvalue())
            self.assertEqual(insp["received"]["response_text"], "mode=auto;skip=True")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = executor_main(
                    [
                        "resume",
                        "--run", "run-cli",
                        "--next",
                        "--config", str(cfg),
                        "--mode", "accept-edits",
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["status"], "completed")
