from __future__ import annotations

import asyncio
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.build.verify import VerificationTracker, format_verification_feedback, run_verification_gate
from flowforge.config import FlowForgeConfig
from flowforge.events_db import RuntimeStateDB
from flowforge.ra_bridge import (
    append_turn_outcome_to_ledger,
    build_pending_agy_prompt,
    load_canonical_turns_as_ffa,
)
from flowforge.runners.base import _strip_explicit_skill_slash, run_harness_turn
from flowforge.skills import SkillRecord, build_skills_index_text
from flowforge.web.server import create_app
from flowforge.web.traces import (
    TurnTraceCollector,
    append_raw_trace_archive,
    load_raw_trace_archive,
)


def _write_fake_agy_stage1(path: Path, calls_log: Path | None = None) -> Path:
    log_code = (
        f"open({str(calls_log)!r}, 'a', encoding='utf-8').write(json.dumps({{'args': args, 'prompt': prompt}}) + '\\n')\n"
        if calls_log
        else ""
    )
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, signal, sys, time\n"
        "args = sys.argv[1:]\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1]\n"
        + log_code
        + "if 'IGNORE_SIGINT' in prompt:\n"
        "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "if 'SSH_CMD' in prompt:\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 1, 'step_type': 'tool', 'tool_name': 'run_command', 'state': 'ACTIVE', 'tool_info': {'name': 'run_command', 'parameters': {'CommandLine': 'ssh 955 sleep 10'}}}}), flush=True)\n"
        "    time.sleep(5)\n"
        "    sys.exit(0)\n"
        "if 'IGNORE_SIGINT' in prompt:\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 1, 'step_type': 'agent_response', 'state': 'ACTIVE', 'text_delta': 'partial before kill'}}), flush=True)\n"
        "    time.sleep(20)\n"
        "    sys.exit(0)\n"
        "if 'SLOW_COMPLETE' in prompt:\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 1, 'step_type': 'agent_response', 'state': 'ACTIVE', 'text_delta': 'working...'}}), flush=True)\n"
        "    time.sleep(0.35)\n"
        "inp_tok = 50000 if 'BIG_TOKENS' in prompt else (18000 if 'COMPACTED_TOKENS' in prompt else 5000)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 2, 'step_type': 'agent_response', 'state': 'DONE', 'text_delta': 'DONE:' + prompt, 'usage': {'input_tokens': inp_tok}}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'DONE:' + prompt, 'usage': {'input_tokens': inp_tok}}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Stage1HardeningUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_d7_skills_index_and_slash_stripping(self) -> None:
        s1 = SkillRecord(
            name="grill-me",
            command="/grill-me",
            description="Interactive requirements grill",
            scope="global",
            skill_dir=self.root / "grill-me",
            skill_md=self.root / "grill-me" / "SKILL.md",
        )
        s2 = SkillRecord(
            name="plan",
            command="/plan",
            description="Plan workflow",
            scope="global",
            skill_dir=self.root / "plan",
            skill_md=self.root / "plan" / "SKILL.md",
        )
        idx_text = build_skills_index_text([s1, s2])
        self.assertIn("grill-me", idx_text)
        self.assertIn("plan", idx_text)

        # Guardrail #6: explicit skill slash stripped; non-skill slash (like /compact) passes through
        self.assertEqual(_strip_explicit_skill_slash("/compact", {"grill-me"}), "/compact")
        stripped = _strip_explicit_skill_slash("/grill-me design X", {"grill-me"})
        self.assertNotIn("\n/grill-me", stripped)
        self.assertIn("design X", stripped)

    def test_d7_agy_single_shot_and_compaction_re_injection(self) -> None:
        calls_log = self.root / "agy_calls.jsonl"
        fake_agy = _write_fake_agy_stage1(self.root / "fake_agy.py", calls_log=calls_log)
        ws = self.root / "ws"
        ws.mkdir()
        skills_dir = self.root / "skills"
        (skills_dir / "demo-skill").mkdir(parents=True)
        (skills_dir / "demo-skill" / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo\n---\n# Demo\n", encoding="utf-8")

        cfg = FlowForgeConfig(
            agy_executable=str(fake_agy),
            agy_data_dir=self.root / "agy_data",
            protocol_log_dir=self.root / "logs",
            runs_dir=self.root / "runtime" / "runs",
            plans_dir=self.root / "plans",
            skills_dir=skills_dir,
            rules_dir=self.root / "rules",
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        # Turn 1: injects <ffa-ui-protocol> and <ffa-skills-index> once
        run_harness_turn(
            "agy",
            "BIG_TOKENS first turn",
            conversation_id="conv-agy-d7",
            cwd=ws,
            config=cfg,
            enable_ui_questions=True,
            enable_skills=True,
        )
        # Turn 2: unchanged instruction hash & no compaction -> skips re-injection!
        run_harness_turn(
            "agy",
            "COMPACTED_TOKENS second turn",
            conversation_id="conv-agy-d7",
            cwd=ws,
            config=cfg,
            enable_ui_questions=True,
            enable_skills=True,
        )
        # Turn 3: Turn 2 dropped input_tokens from 50000 -> 18000 (>40% drop -> compaction flagged!) -> re-injects!
        run_harness_turn(
            "agy",
            "third turn after compaction",
            conversation_id="conv-agy-d7",
            cwd=ws,
            config=cfg,
            enable_ui_questions=True,
            enable_skills=True,
        )

        calls = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 3)
        self.assertIn("<ffa-ui-protocol>", calls[0]["prompt"])
        self.assertNotIn("<ffa-ui-protocol>", calls[1]["prompt"])
        self.assertIn("<ffa-ui-protocol>", calls[2]["prompt"])

    def test_d1_d2_ledger_interrupted_failed_and_tool_evidence(self) -> None:
        ledger_path = self.root / "ledger.jsonl"
        tc = TurnTraceCollector(trace_id="trace-ev-1", conversation_id="conv-ev", harness="codex", prompt="run tests")
        tc.ingest_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "state": "DONE",
                    "tool_info": {
                        "name": "run_command",
                        "parameters": {"CommandLine": "pytest -q"},
                        "result": "3 passed",
                    },
                },
            }
        )
        tc.ingest_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool",
                    "tool_name": "edit_file",
                    "state": "DONE",
                    "tool_info": {
                        "name": "edit_file",
                        "parameters": {"Path": "/repo/app.py"},
                    },
                },
            }
        )
        ev_list = tc.extract_tool_evidence()
        self.assertEqual(len(ev_list), 2)
        self.assertFalse(tc.contains_ssh())

        tc_ssh = TurnTraceCollector(trace_id="trace-ssh-1", conversation_id="conv-ssh", harness="codex", prompt="gpu check")
        tc_ssh.ingest_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "state": "ACTIVE",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ssh 955 nvidia-smi"}},
                },
            }
        )
        self.assertTrue(tc_ssh.contains_ssh())

        append_turn_outcome_to_ledger(
            ledger_path,
            origin_harness="codex",
            user_text="step one",
            assistant_text="done one",
            status="completed",
            tool_evidence=ev_list,
        )
        append_turn_outcome_to_ledger(
            ledger_path,
            origin_harness="codex",
            user_text="step two",
            assistant_text="partial output",
            status="interrupted",
            error="用户手动中断 (SIGINT)",
            tool_evidence=ev_list,
        )
        append_turn_outcome_to_ledger(
            ledger_path,
            origin_harness="agy",
            user_text="step three",
            assistant_text="",
            status="failed",
            error="API 503",
        )

        turns = load_canonical_turns_as_ffa(ledger_path, "conv-ev")
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns[0]["turn_status"], "completed")
        self.assertEqual(turns[1]["turn_status"], "interrupted")
        self.assertEqual(turns[1]["status"], "INTERRUPTED")
        self.assertEqual(turns[1]["error"], "用户手动中断 (SIGINT)")
        self.assertEqual(turns[1]["outputs"][0]["text"], "partial output")
        self.assertEqual(turns[2]["turn_status"], "failed")
        self.assertEqual(turns[2]["status"], "ERROR")

        prompt = build_pending_agy_prompt(ledger_path, pending_from_seq=1, user_prompt="continue please")
        self.assertIn("[状态: 未完成/已中断", prompt)
        self.assertIn("[状态: 执行失败", prompt)
        self.assertIn("pytest -q", prompt)
        self.assertIn("/repo/app.py", prompt)

        append_raw_trace_archive(self.root, "trace-1", [{"type": "init"}, {"type": "done"}])
        loaded_raw = load_raw_trace_archive(self.root, "trace-1")
        self.assertEqual(len(loaded_raw), 2)

    def test_b5_verification_gate_and_circuit_breaker(self) -> None:
        ok_res = run_verification_gate(
            [f"{sys.executable} -c \"print('ok')\""],
            cwd=self.root,
        )
        self.assertTrue(ok_res.passed)

        fail_res = run_verification_gate(
            [f"{sys.executable} -c \"import sys; print('boom'); sys.exit(2)\""],
            cwd=self.root,
        )
        self.assertFalse(fail_res.passed)
        self.assertEqual(fail_res.results[0].returncode, 2)

        tracker = VerificationTracker(self.root / "verify_state.json", default_max_failures=3)
        r1 = tracker.record_and_evaluate("proj-1", fail_res)
        self.assertEqual((r1.consecutive_failures, r1.circuit_open), (1, False))
        r2 = tracker.record_and_evaluate("proj-1", fail_res)
        self.assertEqual((r2.consecutive_failures, r2.circuit_open), (2, False))
        r3 = tracker.record_and_evaluate("proj-1", fail_res)
        self.assertEqual((r3.consecutive_failures, r3.circuit_open), (3, True))
        msg = format_verification_feedback(r3)
        self.assertIn("熔断", msg)
        self.assertIn("boom", msg)


class Stage1AsyncApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.fake_agy = _write_fake_agy_stage1(self.root / "fake_agy.py")
        self.cfg = FlowForgeConfig(
            agy_executable=str(self.fake_agy),
            agy_data_dir=self.root / "agy_data",
            protocol_log_dir=self.root / "logs",
            runs_dir=self.root / "runs",
            plans_dir=self.root / "plans",
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        self.app = create_app(self.cfg)
        self.server = TestServer(self.app)
        await self.server.start_server()
        self.client = TestClient(self.server)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.close()
        await asyncio.sleep(0.15)
        self._tmp.cleanup()

    async def test_b7_queue_crud_and_auto_dispatch_and_d8_from_seq(self) -> None:
        conv = "conv-queue-1"
        r1 = await self.client.post(
            f"/api/conversations/{conv}/chat",
            json={"prompt": "SLOW_COMPLETE first", "cwd": str(self.ws)},
        )
        self.assertEqual(r1.status, 200)

        q1 = await self.client.post(
            f"/api/conversations/{conv}/queue",
            json={"prompt": "queued one", "cwd": str(self.ws)},
        )
        self.assertIn(q1.status, (200, 201))
        q1_id = (await q1.json())["item"]["id"]

        q2 = await self.client.post(
            f"/api/conversations/{conv}/queue",
            json={"prompt": "queued two", "cwd": str(self.ws)},
        )
        self.assertIn(q2.status, (200, 201))
        q2_id = (await q2.json())["item"]["id"]

        r_patch = await self.client.patch(
            f"/api/conversations/{conv}/queue/{q2_id}",
            json={"prompt": "queued two edited"},
        )
        self.assertEqual(r_patch.status, 200)

        r_del = await self.client.delete(f"/api/conversations/{conv}/queue/{q1_id}")
        self.assertEqual(r_del.status, 200)
        self.assertEqual(len((await r_del.json())["items"]), 1)

        from flowforge.web.server import MANAGER_KEY
        mgr = self.app[MANAGER_KEY]
        deadline = asyncio.get_running_loop().time() + 6.0
        while asyncio.get_running_loop().time() < deadline:
            q_now = await (await self.client.get(f"/api/conversations/{conv}/queue")).json()
            if len(q_now["items"]) == 0 and not mgr.get_conversation_status(conv).get("active"):
                break
            await asyncio.sleep(0.08)

        all_events = mgr.state_db.replay_events(f"conv:{conv}", from_seq_exclusive=0)
        seqs = [e["seq"] for e in all_events]
        self.assertTrue(len(seqs) >= 4)
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), len(seqs))
        chat_ends = [e for e in all_events if e.get("type") == "chat_end"]
        self.assertEqual(len(chat_ends), 2)
        self.assertIn("queued two edited", chat_ends[1].get("response_text", ""))

        mid_seq = seqs[len(seqs) // 2]
        tail_events = mgr.state_db.replay_events(f"conv:{conv}", from_seq_exclusive=mid_seq)
        self.assertTrue(all(e["seq"] > mid_seq for e in tail_events))

    async def test_d4_ssh_detection_and_escalation_on_sigint_ignoring_child(self) -> None:
        from flowforge.web.server import MANAGER_KEY
        mgr = self.app[MANAGER_KEY]

        # 1) SSH detection notice
        conv_ssh = "conv-ssh-1"
        r_s = await self.client.post(
            f"/api/conversations/{conv_ssh}/chat",
            json={"prompt": "SSH_CMD test", "cwd": str(self.ws)},
        )
        self.assertEqual(r_s.status, 200)
        await asyncio.sleep(0.25)
        r_int_ssh = await self.client.post(f"/api/conversations/{conv_ssh}/interrupt", json={})
        self.assertEqual(r_int_ssh.status, 200)
        d_ssh = await r_int_ssh.json()
        self.assertTrue(d_ssh["signal_sent"])
        self.assertTrue(d_ssh["ssh_detected"])
        self.assertIn("SSH", d_ssh["notice"])

        # 2) Escalation on SIGINT-ignoring process
        conv_ign = "conv-ign-1"
        r_i = await self.client.post(
            f"/api/conversations/{conv_ign}/chat",
            json={"prompt": "IGNORE_SIGINT test", "cwd": str(self.ws)},
        )
        self.assertEqual(r_i.status, 200)
        await asyncio.sleep(0.25)
        mgr._interrupt_grace_seconds = 0.35
        mgr._interrupt_term_seconds = 0.35
        res = mgr.interrupt_conversation(conv_ign)
        self.assertTrue(res["interrupted"])

        deadline = asyncio.get_running_loop().time() + 4.0
        while asyncio.get_running_loop().time() < deadline:
            if not mgr.get_conversation_status(conv_ign).get("active"):
                break
            await asyncio.sleep(0.08)

        self.assertFalse(mgr.get_conversation_status(conv_ign).get("active"))
        events = mgr.state_db.replay_events(f"conv:{conv_ign}", from_seq_exclusive=0)
        self.assertTrue(any(e.get("type") == "interrupt_escalated" for e in events))


if __name__ == "__main__":
    unittest.main()
