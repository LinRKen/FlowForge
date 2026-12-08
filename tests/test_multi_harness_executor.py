from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig
from flowforge.executor.cli import build_parser
from flowforge.executor.engine import build_inspection_report, resume_run, start_run
from flowforge.executor.state import RunStore, atomic_write_json, list_runs
from flowforge.runners import run_harness_turn
from flowforge.web.server import create_app


def _write_fake_codex(path: Path, calls_log: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "prompt = args[-1]\n"
        "conv = args[-2]\n"
        f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'harness': 'codex', 'conv': conv, 'args': args[:-2], 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
        "if 'HOLD_OPEN' in prompt:\n"
        "    time.sleep(1.8)\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': conv}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'id': 'm1', 'text': 'CODEX_OK:' + prompt[:80]}}), flush=True)\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 3}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _write_fake_agy(path: Path, calls_log: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1]\n"
        f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'harness': 'agy', 'conv': conv, 'args': args, 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 1, 'step_type': 'agent_response', 'state': 'DONE', 'text_delta': 'AGY_OK:' + prompt[:80]}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'AGY_OK:' + prompt[:80]}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _write_fake_ra_thread(path: Path, threads_file: Path, ledger_file: Path, sync_log: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        f"tf = Path({repr(str(threads_file))})\n"
        f"lf = Path({repr(str(ledger_file))})\n"
        f"sl = Path({repr(str(sync_log))})\n"
        "if '--json' in args: args.remove('--json')\n"
        "if '--config' in args:\n"
        "    idx = args.index('--config'); del args[idx:idx+2]\n"
        "cmd = args[0]\n"
        "data = json.loads(tf.read_text(encoding='utf-8'))\n"
        "if cmd == 'switch':\n"
        "    name, target = args[1], args[2]\n"
        "    entry = next(t for t in data['threads'] if t['name'] == name)\n"
        "    entry['active_harness'] = target\n"
        "    b = entry['bindings'].setdefault(target, {'session_id': f'{target}-sid-1', 'synced_up_to_seq': 1, 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': None})\n"
        "    existing_seqs = [json.loads(ln)['seq'] for ln in lf.read_text(encoding='utf-8').splitlines() if ln.strip()] if lf.exists() else []\n"
        "    latest = max(existing_seqs, default=0)\n"
        "    if target == 'agy' and '--eager' not in args and int(b.get('synced_up_to_seq', 0)) < latest:\n"
        "        b['pending_delta_from_seq'] = int(b.get('synced_up_to_seq', 0)) + 1\n"
        "    entry['conversation_id'] = b['session_id']\n"
        "    tf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'action': 'switch', 'active_harness': target, 'session_id': b['session_id'], 'pending_delta_from_seq': b.get('pending_delta_from_seq')}))\n"
        "elif cmd == 'sync':\n"
        "    name = args[1]\n"
        "    from_h = args[args.index('--from') + 1] if '--from' in args else 'codex'\n"
        "    entry = next(t for t in data['threads'] if t['name'] == name)\n"
        "    existing = [json.loads(ln) for ln in lf.read_text(encoding='utf-8').splitlines() if ln.strip()] if lf.exists() else []\n"
        "    next_seq = (existing[-1]['seq'] if existing else 0) + 1\n"
        "    rec = {'seq': next_seq, 'turn_id': f't-{next_seq}', 'origin_harness': from_h, 'ts': '2026-12-08T06:00:00Z', 'user_text': f'u-{next_seq}', 'assistant_text': f'a-{next_seq}-from-{from_h}', 'tool_summary': ''}\n"
        "    with open(lf, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps(rec) + '\\n')\n"
        "    b = entry['bindings'].setdefault(from_h, {'session_id': f'{from_h}-sid-1', 'synced_up_to_seq': 0, 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': None})\n"
        "    b['synced_up_to_seq'] = next_seq\n"
        "    if from_h == 'agy':\n"
        "        b['pending_delta_from_seq'] = None\n"
        "    tf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    with open(sl, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'name': name, 'from': from_h, 'seq': next_seq}) + '\\n')\n"
        "    print(json.dumps({'ok': True, 'action': 'sync', 'ledger_seq': next_seq}))\n"
        "elif cmd == 'open':\n"
        "    name, target = args[1], args[2]\n"
        "    print(json.dumps({'ok': True, 'action': 'open_dry_run', 'open_command': f'ra-thread open {name} {target}', 'native_tui_command': f'native {target}'}))\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class MultiHarnessExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = self.root / "ws"
        (self.ws / ".git").mkdir(parents=True)
        (self.ws / ".agents" / "rules").mkdir(parents=True)
        (self.ws / ".agents" / "rules" / "gpu-safety.md").write_text(
            "---\ntrigger: always_on\n---\n\nNever touch GPU 0.\n",
            encoding="utf-8",
        )
        self.proj_cwd = self.ws / "projects" / "EXP" / "Sandbox-Demo"
        self.proj_cwd.mkdir(parents=True)
        self.plans_md = self.proj_cwd / "PLANS.md"
        self.plans_md.write_text(
            "# 计划\n\n## 阶段：`阶段一`\n\n"
            "- **状态**：`进行中`\n"
            "- **涉及服务器与仓库**：`local` : `/tmp/repo`\n"
            "- **阶段目标**：测试联调\n\n"
            "### 执行单元\n\n"
            "#### Unit 1: 单元一\n"
            "- **scope**: `feat(a)`\n"
            "- **source_branch**: `feat/a`\n"
            "- **target_branch**: `null`\n"
            "- **command**: `null`\n"
            "- **note**: `null`\n"
            "- **prompt**: `step one`\n\n",
            encoding="utf-8",
        )

        self.codex_home = self.root / "codex_home"
        self.codex_home.mkdir()
        (self.codex_home / "config.toml").write_text('model = "yundu/gpt-6.2-sol"\n', encoding="utf-8")

        self.calls_log = self.root / "calls.jsonl"
        self.sync_log = self.root / "syncs.jsonl"
        self.fake_codex = _write_fake_codex(self.root / "fake_codex.py", self.calls_log)
        self.fake_agy = _write_fake_agy(self.root / "fake_agy.py", self.calls_log)

        self.admin_dir = self.root / "admin_cfg"
        self.admin_dir.mkdir()
        self.ledger = self.root / "ledgers" / "EXP__Sandbox-Demo.jsonl"
        self.ledger.parent.mkdir(parents=True)
        self.ledger.write_text(
            json.dumps(
                {
                    "seq": 1,
                    "turn_id": "t-init",
                    "origin_harness": "agy",
                    "ts": "2026-12-08T05:00:00Z",
                    "user_text": "init u",
                    "assistant_text": "init a",
                    "tool_summary": "",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.threads_file = self.admin_dir / "threads.json"
        self.threads_file.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "updated_at": "2026-12-08T14:00:00+08:00",
                    "threads": [
                        {
                            "name": "Sandbox-Demo",
                            "thread_type": "project",
                            "group": "EXP",
                            "conversation_id": "agy-sid-1",
                            "cwd": str(self.proj_cwd),
                            "plans_md": str(self.plans_md),
                            "plans_js": None,
                            "active_harness": "agy",
                            "ledger_file": str(self.ledger),
                            "bindings": {
                                "agy": {
                                    "session_id": "agy-sid-1",
                                    "synced_up_to_seq": 1,
                                    "pending_delta_from_seq": None,
                                },
                                "codex": {
                                    "session_id": "019d0000-0000-7000-8000-000000000001",
                                    "synced_up_to_seq": 1,
                                    "pending_delta_from_seq": None,
                                },
                            },
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.harnesses_file = self.admin_dir / "harnesses.json"
        self.harnesses_file.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "workspace_root": str(self.ws),
                    "threads_file": str(self.threads_file),
                    "ledgers_dir": str(self.ledger.parent),
                    "default_harness": "agy",
                    "profiles": {
                        "agy": {"driver": "agy", "binary": str(self.fake_agy)},
                        "codex": {
                            "driver": "codex",
                            "binary": str(self.fake_codex),
                            "codex_home": str(self.codex_home),
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        self.fake_ra_thread = _write_fake_ra_thread(
            self.root / "fake_ra_thread.py", self.threads_file, self.ledger, self.sync_log
        )

        self.old_codex_home = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(self.codex_home)

        self.cfg = FlowForgeConfig(
            agy_executable=str(self.fake_agy),
            agy_mode="auto",
            agy_model="yundu/gpt-6.2-sol",
            dangerously_skip_permissions=True,
            print_timeout=None,
            agy_warn_after="5m",
            protocol_log_dir=self.root / "logs",
            runs_dir=self.root / "runs",
            plans_dir=self.root / "plans",
            threads_file=self.threads_file,
            agy_data_dir=self.root / "agy_data",
            timezone=ZoneInfo("Asia/Shanghai"),
            ra_harness_config=self.harnesses_file,
            ra_thread_bin=self.fake_ra_thread,
        )

    def tearDown(self) -> None:
        if self.old_codex_home is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = self.old_codex_home
        self.tmp.cleanup()

    def _write_plan_file(self, name: str, units: list[dict]) -> Path:
        p = self.root / name
        p.write_text(json.dumps({"units": units}, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def test_start_pause_resume_switch_and_no_double_pending_delta(self) -> None:
        plan_path = self._write_plan_file(
            "plan3.json",
            [
                {
                    "id": 1,
                    "scope": "feat(u1)",
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "Codex step",
                    "prompt": "RUN_UNIT_1",
                    "script": None,
                    "note": None,
                },
                {
                    "id": 2,
                    "scope": "feat(u2)",
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "AGY step two",
                    "prompt": "RUN_UNIT_2",
                    "script": None,
                    "note": None,
                },
                {
                    "id": 3,
                    "scope": "feat(u3)",
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "AGY step three",
                    "prompt": "RUN_UNIT_3",
                    "script": None,
                    "note": None,
                },
            ],
        )

        st1 = start_run(
            plan_path=plan_path,
            project_root=self.proj_cwd,
            conversation_id="agy-sid-1",
            pause_after=[1],
            run_id="run-switch-test",
            harness="codex",
            effort="low",
            config=self.cfg,
        )
        self.assertEqual(st1["status"], "paused")
        store = RunStore(self.cfg.runs_dir, "run-switch-test")
        meta1 = store.read_meta()
        self.assertEqual(meta1["harness"], "codex")
        self.assertEqual(meta1["thread_name"], "Sandbox-Demo")
        self.assertEqual(meta1["effort"], "low")
        self.assertEqual(meta1["conversation_id"], "019d0000-0000-7000-8000-000000000001")

        att1 = store.read_unit_attempt("units/unit-1-attempt-1.json")
        self.assertEqual(att1["execution"]["harness"], "codex")
        self.assertEqual(att1["execution"]["effort"], "low")

        # Now resume on AGY
        st2 = resume_run(
            "run-switch-test",
            action="next",
            harness="agy",
            config=self.cfg,
        )
        self.assertEqual(st2["status"], "completed")
        meta2 = store.read_meta()
        self.assertEqual(meta2["harness"], "agy")
        self.assertEqual(meta2["conversation_id"], "agy-sid-1")

        events = [json.loads(ln)["event"] for ln in store.events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertIn("harness_switched", events)

        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual([c["harness"] for c in calls], ["codex", "agy", "agy"])
        self.assertIn("--synced", calls[1]["prompt"].replace("<synced-history-delta>", "--synced"))
        self.assertIn("<synced-history-delta>", calls[1]["prompt"])
        # Critical check: Unit 3 must NOT double-inject pending delta!
        self.assertNotIn("<synced-history-delta>", calls[2]["prompt"])

        syncs = [json.loads(ln) for ln in self.sync_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual([s["from"] for s in syncs], ["codex", "agy", "agy"])

        rep = build_inspection_report("run-switch-test", config=self.cfg)
        self.assertEqual(rep["harness"], "agy")
        self.assertEqual(rep["executed"]["harness"], "agy")
        self.assertEqual(len(rep["recent_conversation_turns"]), 3)

    def test_commit_template_unit_runs_on_codex(self) -> None:
        plan_path = self._write_plan_file(
            "plan_tpl.json",
            [
                {
                    "id": 1,
                    "scope": "feat(demo)",
                    "source_branch": "feat/demo",
                    "target_branch": None,
                    "caption": "提交改动",
                    "prompt": None,
                    "script": "@commit_feat",
                    "note": "仅草拟不执行",
                }
            ],
        )
        st = start_run(
            plan_path=plan_path,
            project_root=self.proj_cwd,
            conversation_id="agy-sid-1",
            run_id="run-tpl-codex",
            harness="codex",
            config=self.cfg,
        )
        self.assertEqual(st["status"], "completed")
        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["harness"], "codex")
        self.assertIn("[执行单元上下文]", calls[0]["prompt"])
        self.assertIn("@commit_feat", calls[0]["prompt"])

    def test_web_api_mutex_review_and_run_turns(self) -> None:
        plan_path = self._write_plan_file(
            "plan_hold.json",
            [
                {
                    "id": 1,
                    "scope": None,
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "Hold unit",
                    "prompt": "HOLD_OPEN",
                    "script": None,
                    "note": None,
                },
                {
                    "id": 2,
                    "scope": None,
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "Second unit",
                    "prompt": "SECOND_UNIT",
                    "script": None,
                    "note": None,
                },
            ],
        )

        async def _run() -> None:
            app = create_app(self.cfg)
            async with TestClient(TestServer(app)) as client:
                # 1. Read-only review on codex
                r_rev = await client.post(
                    "/api/plans/review-md",
                    json={
                        "plans_md_path": str(self.plans_md),
                        "raw": json.loads(plan_path.read_text(encoding="utf-8")),
                        "conversation_id": "agy-sid-1",
                        "harness": "codex",
                        "model": "yundu/gpt-6.2-sol",
                        "effort": "low",
                        "send": True,
                    },
                )
                self.assertEqual(r_rev.status, 200)
                rev_data = await r_rev.json()
                self.assertEqual(rev_data["harness"], "codex")
                self.assertEqual(rev_data["outcome"], "completed")

                calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertIn('sandbox_mode="read-only"', " ".join(calls[-1]["args"]))

                # 2. Start codex run paused after unit 1
                r_start = await client.post(
                    "/api/runs/start",
                    json={
                        "plan_path": str(plan_path),
                        "project_root": str(self.proj_cwd),
                        "conversation_id": "agy-sid-1",
                        "pause_after": [1],
                        "harness": "codex",
                        "effort": "low",
                    },
                )
                self.assertEqual(r_start.status, 200)
                start_data = await r_start.json()
                self.assertEqual(start_data["harness"], "codex")
                run_id = start_data["run_id"]

                # 3. While codex HOLD_OPEN run is active, agy chat / switch / review-md must all 409
                r_chat = await client.post(
                    "/api/conversations/agy-sid-1/chat",
                    json={"prompt": "hi", "harness": "agy"},
                )
                self.assertEqual(r_chat.status, 409)

                r_sw = await client.post(
                    "/api/threads/Sandbox-Demo/switch",
                    json={"target": "agy", "eager": False},
                )
                self.assertEqual(r_sw.status, 409)

                r_rev2 = await client.post(
                    "/api/plans/review-md",
                    json={
                        "plans_md_path": str(self.plans_md),
                        "raw": json.loads(plan_path.read_text(encoding="utf-8")),
                        "conversation_id": "agy-sid-1",
                        "send": True,
                    },
                )
                self.assertEqual(r_rev2.status, 409)

                # Wait for unit 1 pause
                for _ in range(40):
                    await asyncio.sleep(0.1)
                    det = await (await client.get(f"/api/runs/{run_id}")).json()
                    if not det["is_active"] and det["state"]["status"] == "paused":
                        break
                self.assertEqual(det["state"]["status"], "paused")

                # 4. Resume switching to agy
                r_res = await client.post(
                    f"/api/runs/{run_id}/resume",
                    json={"action": "next", "harness": "agy"},
                )
                self.assertEqual(r_res.status, 200)
                res_data = await r_res.json()
                self.assertEqual(res_data["harness"], "agy")

                for _ in range(40):
                    await asyncio.sleep(0.1)
                    det2 = await (await client.get(f"/api/runs/{run_id}")).json()
                    if not det2["is_active"] and det2["state"]["status"] == "completed":
                        break
                self.assertEqual(det2["state"]["status"], "completed")

                # 5. /api/runs/{id}/turns returns canonical_ledger
                r_turns = await client.get(f"/api/runs/{run_id}/turns")
                self.assertEqual(r_turns.status, 200)
                turns_data = await r_turns.json()
                self.assertEqual(turns_data["source"], "canonical_ledger")
                origins = {t["origin_harness"] for t in turns_data["items"]}
                self.assertIn("codex", origins)
                self.assertIn("agy", origins)

        asyncio.run(_run())

    def test_executor_cli_accepts_harness_and_effort(self) -> None:
        parser = build_parser()
        a1 = parser.parse_args(
            [
                "start",
                "--plan",
                "p.json",
                "--project",
                ".",
                "--conversation",
                "c1",
                "--harness",
                "codex",
                "--effort",
                "low",
            ]
        )
        self.assertEqual(a1.harness, "codex")
        self.assertEqual(a1.effort, "low")

        a2 = parser.parse_args(
            ["resume", "--run", "r1", "--next", "--harness", "agy", "--effort", "high"]
        )
        self.assertEqual(a2.harness, "agy")
        self.assertEqual(a2.effort, "high")

    def test_legacy_run_without_harness_falls_back_to_agy(self) -> None:
        store = RunStore(self.cfg.runs_dir, "run-legacy-1")
        store.units_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            store.meta_path,
            {
                "run_id": "run-legacy-1",
                "project_root": str(self.proj_cwd),
                "conversation_id": "legacy-conv-1",
                "plan_source_path": str(self.root / "p.json"),
                "created_at": "2026-12-01T00:00:00+08:00",
            },
        )
        atomic_write_json(store.plan_snapshot_path, {"units": [{"id": 1, "scope": None, "source_branch": None, "target_branch": None, "caption": "u1", "prompt": "hi", "script": None, "note": None}]})
        atomic_write_json(store.state_path, {"run_id": "run-legacy-1", "status": "paused", "last_unit_index": None, "last_unit_id": None, "next_unit_index": 0, "breakpoints": [], "last_outcome": None, "last_attempt_file": None, "needs_state_confirmation": False, "updated_at": "2026-12-01T00:00:00+08:00"})

        runs = list_runs(self.cfg.runs_dir)
        legacy = next(r for r in runs if r["run_id"] == "run-legacy-1")
        self.assertEqual(legacy["harness"], "agy")
        self.assertIsNone(legacy["thread_name"])
        rep = build_inspection_report("run-legacy-1", config=self.cfg)
        self.assertEqual(rep["harness"], "agy")

    def test_non_agy_timeout_marks_run_failed_and_does_not_advance(self) -> None:
        plan_path = self._write_plan_file(
            "plan_timeout.json",
            [
                {
                    "id": 1,
                    "scope": None,
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "Slow step",
                    "prompt": "HOLD_OPEN",
                    "script": None,
                    "note": None,
                },
                {
                    "id": 2,
                    "scope": None,
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "Second step",
                    "prompt": "MUST_NOT_RUN",
                    "script": None,
                    "note": None,
                },
            ],
        )
        timeout_cfg = replace(self.cfg, print_timeout="0.3s")
        st = start_run(
            plan_path=plan_path,
            project_root=self.proj_cwd,
            conversation_id="agy-sid-1",
            run_id="run-timeout-test",
            harness="codex",
            config=timeout_cfg,
        )
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["last_outcome"], "failed")
        self.assertEqual(st["next_unit_index"], 0)
        self.assertTrue(st["needs_state_confirmation"])
        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["prompt"], "HOLD_OPEN")

    def test_non_agy_warn_after_emits_periodic_timeout_warning(self) -> None:
        events: list[dict] = []
        res = run_harness_turn(
            "codex",
            "HOLD_OPEN",
            conversation_id="019d0000-0000-7000-8000-000000000001",
            cwd=self.proj_cwd,
            config=self.cfg,
            mode="auto",
            model="yundu/gpt-6.2-sol",
            dangerously_skip_permissions=True,
            warn_after="0.3s",
            print_timeout=None,
            on_event=events.append,
        )
        self.assertEqual(res.outcome, "completed")
        warnings = [ev for ev in events if ev.get("event") == "timeout_warning"]
        self.assertGreaterEqual(len(warnings), 2)
        for w in warnings:
            self.assertEqual(w.get("warn_after"), "0.3s")
            self.assertEqual(w.get("conversation_id"), "019d0000-0000-7000-8000-000000000001")
            self.assertGreater(w.get("elapsed_seconds", 0), 0)
            self.assertIn("超过警告阈值 0.3s", w.get("message", ""))

    def test_stream_json_error_with_zero_exit_code_marks_failed(self) -> None:
        fake_codex_err = self.root / "fake_codex_err.py"
        fake_codex_err.write_text(
            f"#!{sys.executable}\n"
            "import json\n"
            "print(json.dumps({'type': 'error', 'message': 'upstream quota exceeded'}), flush=True)\n",
            encoding="utf-8",
        )
        fake_codex_err.chmod(fake_codex_err.stat().st_mode | stat.S_IXUSR)

        fake_claude_err = self.root / "fake_claude_err.py"
        fake_claude_err.write_text(
            f"#!{sys.executable}\n"
            "import json\n"
            "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'credit limit'}), flush=True)\n",
            encoding="utf-8",
        )
        fake_claude_err.chmod(fake_claude_err.stat().st_mode | stat.S_IXUSR)

        err_harnesses = self.admin_dir / "harnesses_err.json"
        err_harnesses.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "workspace_root": str(self.ws),
                    "threads_file": str(self.threads_file),
                    "ledgers_dir": str(self.ledger.parent),
                    "default_harness": "agy",
                    "profiles": {
                        "agy": {"driver": "agy", "binary": str(self.fake_agy)},
                        "codex": {
                            "driver": "codex",
                            "binary": str(fake_codex_err),
                            "codex_home": str(self.codex_home),
                        },
                        "claude": {
                            "driver": "claude_code",
                            "binary": str(fake_claude_err),
                            "claude_home": str(self.root / "claude_home"),
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        err_cfg = replace(self.cfg, ra_harness_config=err_harnesses)

        res_codex = run_harness_turn(
            "codex",
            "trigger error",
            conversation_id="019d0000-0000-7000-8000-000000000001",
            cwd=self.proj_cwd,
            config=err_cfg,
            mode="auto",
        )
        self.assertEqual(res_codex.returncode, 0)
        self.assertEqual(res_codex.outcome, "failed")
        self.assertEqual(res_codex.error, "upstream quota exceeded")

        res_claude = run_harness_turn(
            "claude",
            "trigger error",
            conversation_id="claude-sid-1",
            cwd=self.proj_cwd,
            config=err_cfg,
            mode="auto",
        )
        self.assertEqual(res_claude.returncode, 0)
        self.assertEqual(res_claude.outcome, "failed")
        self.assertEqual(res_claude.error, "credit limit")

        plan_path = self._write_plan_file(
            "plan_err_rc0.json",
            [
                {
                    "id": 1,
                    "scope": None,
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "Err step",
                    "prompt": "ERR_STEP",
                    "script": None,
                    "note": None,
                },
                {
                    "id": 2,
                    "scope": None,
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "Must skip",
                    "prompt": "MUST_SKIP",
                    "script": None,
                    "note": None,
                },
            ],
        )
        st = start_run(
            plan_path=plan_path,
            project_root=self.proj_cwd,
            conversation_id="agy-sid-1",
            run_id="run-err-rc0",
            harness="codex",
            config=err_cfg,
        )
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["last_outcome"], "failed")
        self.assertEqual(st["next_unit_index"], 0)
        self.assertFalse(self.sync_log.exists())


if __name__ == "__main__":
    unittest.main()
