"""Tests for Artifact-Centric War Room Teamwork orchestration, isolation, and HTTP APIs."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase

from flowforge.config import FlowForgeConfig
from flowforge.runners.base import run_streaming_cli
from flowforge.runners.ui_protocol import strip_ffa_ui_protocol
from flowforge.teamwork.protocol import (
    TEAMWORK_COMPACT_REMINDER,
    TEAMWORK_SYSTEM_RULES,
    build_member_team_message_prompt,
    parse_ffa_dispatches,
    parse_ffa_questions,
)
from flowforge.teamwork.router import TeamworkConflictError, TeamworkCoordinator
from flowforge.teamwork.store import BRANCH_ROLLOVER_MAX_BYTES, BRANCH_ROLLOVER_MAX_TURNS
from flowforge.web.manager import RunManager
from flowforge.web.server import TEAMWORK_KEY, create_app


def _make_fake_workspace(tmp_path: Path) -> tuple[FlowForgeConfig, Path]:
    ws = tmp_path / "remote-agy"
    cl_dir = ws / "projects" / "CL"
    lead_dir = cl_dir / "_lead"
    own_a = cl_dir / "CL-OwnerA"
    own_b = cl_dir / "CL-OwnerB"
    for d in (lead_dir, own_a, own_b):
        d.mkdir(parents=True, exist_ok=True)

    bb_payload = {
        "group": "CL",
        "generated_at": "2026-12-09T21:00:00+08:00",
        "infra_summary": "GPU server 955",
        "projects": [
            {"name": "CL-OwnerA", "milestone": "M2", "status": "active", "next": "add index"},
            {"name": "CL-OwnerB", "milestone": "M1", "status": "idle", "next": "wait A"},
        ],
    }
    (cl_dir / "BLACKBOARD.json").write_text(json.dumps(bb_payload, ensure_ascii=False), encoding="utf-8")

    admin_dir = tmp_path / "remote-agy-admin"
    ledgers_dir = admin_dir / "ledgers"
    ledgers_dir.mkdir(parents=True, exist_ok=True)

    (ledgers_dir / "CL__CL-Lead.jsonl").write_text(
        json.dumps({"seq": 1, "turn_id": "t1", "origin_harness": "agy", "ts": "2026-12-09T20:00:00+08:00", "user_text": "Lead init", "assistant_text": "Ready", "tool_summary": ""}) + "\n",
        encoding="utf-8",
    )
    (ledgers_dir / "CL__CL-OwnerA.jsonl").write_text(
        json.dumps({"seq": 1, "turn_id": "a1", "origin_harness": "codex", "ts": "2026-12-09T20:00:00+08:00", "user_text": "Main OwnerA work", "assistant_text": "Built parser", "tool_summary": ""}) + "\n",
        encoding="utf-8",
    )
    (ledgers_dir / "CL__CL-OwnerB.jsonl").write_text("", encoding="utf-8")

    threads_data = {
        "threads": [
            {
                "name": "CL-Lead",
                "thread_type": "lead",
                "group": "CL",
                "conversation_id": "11111111-1111-1111-1111-111111111111",
                "cwd": str(lead_dir),
                "plans_md": None,
                "active_harness": "agy",
                "ledger_file": str(ledgers_dir / "CL__CL-Lead.jsonl"),
                "bindings": {"agy": {"session_id": "11111111-1111-1111-1111-111111111111", "synced_up_to_seq": 1}},
            },
            {
                "name": "CL-OwnerA",
                "thread_type": "project",
                "group": "CL",
                "conversation_id": "22222222-2222-2222-2222-222222222222",
                "cwd": str(own_a),
                "plans_md": str(own_a / "PLANS.md"),
                "active_harness": "codex",
                "ledger_file": str(ledgers_dir / "CL__CL-OwnerA.jsonl"),
                "bindings": {"codex": {"session_id": "22222222-2222-2222-2222-222222222222", "synced_up_to_seq": 1}},
            },
            {
                "name": "CL-OwnerB",
                "thread_type": "project",
                "group": "CL",
                "conversation_id": "33333333-3333-3333-3333-333333333333",
                "cwd": str(own_b),
                "plans_md": str(own_b / "PLANS.md"),
                "active_harness": "agy",
                "ledger_file": str(ledgers_dir / "CL__CL-OwnerB.jsonl"),
                "bindings": {"agy": {"session_id": "33333333-3333-3333-3333-333333333333", "synced_up_to_seq": 0}},
            },
        ]
    }
    threads_file = admin_dir / "threads.json"
    threads_file.write_text(json.dumps(threads_data, ensure_ascii=False), encoding="utf-8")

    hcfg_file = admin_dir / "harnesses.json"
    hcfg_file.write_text(
        json.dumps(
            {
                "workspace_root": str(ws),
                "ledgers_dir": str(ledgers_dir),
                "threads_file": str(threads_file),
                "default_harness": "agy",
                "profiles": {},
            }
        ),
        encoding="utf-8",
    )

    runs_dir = tmp_path / "runtime" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    cfg = FlowForgeConfig(
        runs_dir=runs_dir,
        threads_file=threads_file,
        ra_harness_config=hcfg_file,
        ra_thread_bin=None,
    )
    return cfg, ws


def _wait_room_settled(coord: TeamworkCoordinator, room_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with coord._lock:
            active = set(coord._active_members.get(room_id, set()))
        room = coord.store.load_room(room_id)
        if not active and room.get("status") != "running":
            return coord.get_room_bundle(room_id)
        time.sleep(0.02)
    raise AssertionError(f"Room {room_id} did not settle within {timeout}s")


def _fake_turn_result(text: str, conv_id: str = "branch-conv-1"):
    return SimpleNamespace(
        response_text=text,
        conversation_id=conv_id,
        outcome="completed",
        error=None,
        duration_seconds=0.05,
        returncode=0,
        usage=None,
    )


class ProtocolAndMutexTests(unittest.TestCase):
    def test_protocol_parsing_and_ui_strip(self) -> None:
        raw = (
            "<ffa-team-message room='r1' from='CL-Lead'>meta context</ffa-team-message>\n\n"
            "正文说明\n"
            "```ffa-dispatch\n"
            '{"dispatches": [{"intent": "task", "to": ["CL-OwnerA"], "task_id": "T1", "read_only": true, "message": "do T1"}], '
            '"spec_tasks": [{"id": "T1", "title": "Gen index", "owner": "CL-OwnerA", "depends_on": []}]}\n'
            "```\n"
            "```ffa-question\n"
            '[{"question": "Use dual GPU?", "options": ["Yes", "No"]}]\n'
            "```\n"
        )
        self.assertNotIn("meta context", strip_ffa_ui_protocol(raw))
        dispatches, clean = parse_ffa_dispatches(raw)
        self.assertEqual(len(dispatches), 1)
        self.assertEqual(dispatches[0]["intent"], "task")
        self.assertEqual(dispatches[0]["to"], ["CL-OwnerA"])
        self.assertEqual(dispatches[0]["task_id"], "T1")
        self.assertTrue(dispatches[0]["read_only"])
        self.assertIsInstance(dispatches[0]["spec_tasks"], list)
        self.assertNotIn("ffa-dispatch", clean)
        qs = parse_ffa_questions(raw)
        self.assertEqual(len(qs), 1)
        self.assertEqual(qs[0]["question"], "Use dual GPU?")

        vc_raw = (
            "```ffa-dispatch\n"
            '{"dispatches": ['
            '{"intent": "verify", "to": ["CL-OwnerA"], "task_id": "T1", "message": "check nav metric", "evidence": ["index.json:nav", "eval.py:42"]}, '
            '{"intent": "challenge", "to": ["CL-Lead"], "message": "counter example", "evidence": "metrics.json:0.51"}'
            "]}\n"
            "```"
        )
        vc_dispatches, _ = parse_ffa_dispatches(vc_raw)
        self.assertEqual([d["intent"] for d in vc_dispatches], ["verify", "challenge"])
        self.assertEqual(vc_dispatches[0]["evidence"], ["index.json:nav", "eval.py:42"])
        self.assertEqual(vc_dispatches[1]["evidence"], ["metrics.json:0.51"])

    def test_nested_blackboard_prompt_extraction(self) -> None:
        from flowforge.teamwork.protocol import build_member_team_message_prompt

        prompt = build_member_team_message_prompt(
            room={"room_id": "r1", "title": "Viz", "group": "CL", "lead": "CL-Lead", "members": ["CL-Lead", "LoRA-FT"]},
            spec={"goal": "Check BB", "constraints": [], "tasks": []},
            recipient="CL-Lead",
            recipient_role="lead",
            sender="user",
            intent="user_request",
            message="汇总状态",
            blackboard_data={
                "shared_notes": ["统一评测序列：easy2difficult"],
                "projects": [
                    {
                        "name": "Qwen3VL-LoRA-FT",
                        "role": "Baseline",
                        "agent_card": {"exports": "TransferBadCase (955:127.0.0.1:18767)"},
                        "state": {
                            "active_task": "Transfer Bad Case 多方法支持",
                            "next_step": "用户审阅源码改动",
                            "running_resources": "Web 服务(955: PID 705693)",
                            "blockers": ["disk 98%"],
                        },
                    }
                ],
            },
        )
        self.assertIn("统一评测序列：easy2difficult", prompt)
        self.assertIn("Transfer Bad Case 多方法支持", prompt)
        self.assertIn("用户审阅源码改动", prompt)
        self.assertIn("Web 服务(955: PID 705693)", prompt)
        self.assertIn("TransferBadCase (955:127.0.0.1:18767)", prompt)
        self.assertIn("blockers=1", prompt)

    def test_branch_isolation_and_thread_mutex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Isolate test",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA", "CL-OwnerB"],
                        "goal": "Test branch copy",
                    }
                )
                room_id = created["room"]["room_id"]
                b_entry = coord.store.load_branch_entry(room_id, "CL-OwnerA")
                self.assertEqual(b_entry["thread_type"], "room_branch")
                self.assertEqual(b_entry["bindings"], {})
                copied_ledger = Path(b_entry["ledger_file"])
                self.assertTrue(copied_ledger.is_file())
                self.assertIn("Main OwnerA work", copied_ledger.read_text(encoding="utf-8"))

                # Shared mutex prevents concurrent slot acquisition for CL-OwnerA but allows CL-OwnerB
                self.assertTrue(
                    mgr.try_acquire_external_thread_slot(
                        "CL-OwnerA", kind="room_turn", run_id=room_id, harness="codex", cwd="/tmp", prompt="p1"
                    )
                )
                self.assertFalse(
                    mgr.try_acquire_external_thread_slot(
                        "CL-OwnerA", kind="room_turn", run_id="other", harness="codex", cwd="/tmp", prompt="p2"
                    )
                )
                self.assertTrue(
                    mgr.try_acquire_external_thread_slot(
                        "CL-OwnerB", kind="room_turn", run_id=room_id, harness="agy", cwd="/tmp", prompt="p3"
                    )
                )
                self.assertTrue(mgr.is_thread_active({"name": "CL-OwnerA", "conversation_id": "22222222-2222-2222-2222-222222222222"}))
                mgr.release_external_thread_slot("CL-OwnerA", run_id=room_id)
                mgr.release_external_thread_slot("CL-OwnerB", run_id=room_id)
                self.assertFalse(mgr.is_thread_active({"name": "CL-OwnerA", "conversation_id": "22222222-2222-2222-2222-222222222222"}))
            finally:
                mgr.shutdown()

    def test_branch_follows_main_thread_harness_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            seen_harnesses: list[str] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Harness follow",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                    }
                )
                room_id = created["room"]["room_id"]
                self.assertEqual(coord.store.load_branch_entry(room_id, "CL-Lead")["active_harness"], "agy")

                # Simulate user switching main CL-Lead thread to codex in threads.json
                tpath = Path(cfg.threads_file)
                raw = json.loads(tpath.read_text(encoding="utf-8"))
                for t in raw["threads"]:
                    if t["name"] == "CL-Lead":
                        t["active_harness"] = "codex"
                tpath.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

                entry, eff_h, _ = coord.store.ensure_member_branch_ready(room_id, "CL-Lead")
                self.assertEqual(eff_h, "codex")
                self.assertEqual(entry["active_harness"], "codex")

                def fake_run(harness, prompt, *, thread_entry=None, **kwargs):
                    seen_harnesses.append(harness)
                    return _fake_turn_result("已用 codex 回复")

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "测试切换后的引擎")
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual(seen_harnesses, ["codex"])
                agent_evs = [ev for ev in bundle["timeline"] if ev.get("type") == "agent"]
                self.assertEqual(agent_evs[-1]["harness"], "codex")
            finally:
                coord.shutdown()
                mgr.shutdown()


class RouterOrchestrationTests(unittest.TestCase):
    def test_star_fanout_dag_auto_trigger_and_complete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            calls: list[tuple[str, str]] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "O-LoRA Integration",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA", "CL-OwnerB"],
                        "goal": "Align index & server",
                    }
                )
                room_id = created["room"]["room_id"]

                def fake_run(harness, prompt, *, thread_entry=None, **kwargs):
                    member = thread_entry["name"]
                    calls.append((member, prompt))
                    if member == "CL-Lead" and len([c for c in calls if c[0] == "CL-Lead"]) == 1:
                        return _fake_turn_result(
                            "我已拆分两个依赖任务并先派发 T1：\n"
                            "```ffa-dispatch\n"
                            + json.dumps(
                                {
                                    "intent": "task",
                                    "to": ["CL-OwnerA"],
                                    "task_id": "T1",
                                    "message": "请生成 index.json",
                                    "spec_tasks": [
                                        {"id": "T1", "title": "Build index", "owner": "CL-OwnerA", "depends_on": []},
                                        {"id": "T2", "title": "Load in server", "owner": "CL-OwnerB", "depends_on": ["T1"]},
                                    ],
                                }
                            )
                            + "\n```"
                        )
                    if member == "CL-OwnerA":
                        return _fake_turn_result(
                            "index 已生成\n"
                            "```ffa-dispatch\n"
                            '{"intent": "report", "to": ["CL-Lead"], "task_id": "T1", "message": "生成完毕", "artifacts_produced": ["out/o_lora/index.json"]}\n'
                            "```"
                        )
                    if member == "CL-OwnerB":
                        # Verify upstream artifact injected into T2 prompt without Lead hop!
                        self.assertIn("out/o_lora/index.json", prompt)
                        return _fake_turn_result(
                            "服务端已挂载\n"
                            "```ffa-dispatch\n"
                            '{"intent": "report", "to": ["CL-Lead"], "task_id": "T2", "message": "server OK", "artifacts_produced": ["http://127.0.0.1:18767"]}\n'
                            "```"
                        )
                    return _fake_turn_result(
                        "全部完成\n```ffa-dispatch\n" + '{"intent": "complete", "summary": "done"}\n' + "```"
                    )

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "开始接入 O-LoRA")
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual(bundle["room"]["status"], "completed")
                # Notice order: Lead -> OwnerA -> OwnerB (DAG auto-trigger skipped Lead!) -> Lead
                self.assertEqual([m for m, _ in calls], ["CL-Lead", "CL-OwnerA", "CL-OwnerB", "CL-Lead"])
                tasks = {t["id"]: t for t in bundle["spec"]["tasks"]}
                self.assertEqual(tasks["T1"]["status"], "done")
                self.assertEqual(tasks["T2"]["status"], "done")
                self.assertTrue(any(ev.get("kind") == "task_dag_triggered" for ev in bundle["timeline"]))
                comp_events = [ev for ev in bundle["timeline"] if ev.get("kind") == "completed"]
                self.assertEqual(len(comp_events), 1)
                self.assertIn("本轮协作已收敛", comp_events[0]["content"])
                self.assertIn("同步回主线", comp_events[0]["content"])
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_fact_mismatch_blocks_and_returns_to_lead(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            calls: list[str] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Mismatch check",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA", "CL-OwnerB"],
                        "tasks": [
                            {"id": "T1", "title": "Check path", "owner": "CL-OwnerA", "depends_on": []},
                            {"id": "T2", "title": "Serve", "owner": "CL-OwnerB", "depends_on": ["T1"]},
                        ],
                    }
                )
                room_id = created["room"]["room_id"]

                def fake_run(harness, prompt, *, thread_entry=None, **kwargs):
                    m = thread_entry["name"]
                    calls.append(m)
                    if m == "CL-OwnerA":
                        return _fake_turn_result(
                            "核对发现路径不存在，拒绝硬编。\n"
                            "```ffa-dispatch\n"
                            '{"intent": "report", "to": ["CL-Lead"], "task_id": "T1", "blocker": "blocked_fact_mismatch: round2 dir missing", "message": "路径不存在"}\n'
                            "```"
                        )
                    return _fake_turn_result("收到打回，我稍后核对。")

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "@CL-OwnerA 开始核对目录")
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual(calls, ["CL-OwnerA", "CL-Lead"])
                self.assertNotIn("CL-OwnerB", calls)
                tasks = {t["id"]: t for t in bundle["spec"]["tasks"]}
                self.assertEqual(tasks["T1"]["status"], "blocked")
                self.assertIn("blocked_fact_mismatch", tasks["T1"]["blocker"])
                self.assertEqual(tasks["T2"]["status"], "pending")
                self.assertTrue(any(ev.get("kind") == "fact_mismatch_blocked" for ev in bundle["timeline"]))
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_clarify_toggle_readonly_and_question_gate_and_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            recorded_modes: list[tuple[str, str | None, bool]] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                # 1) Peer clarify enabled -> peer executes in mode="plan" + dangerously_skip_permissions=False
                r1 = coord.create_room(
                    {
                        "title": "Clarify + Gate",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA", "CL-OwnerB"],
                        "allow_peer_clarify": True,
                        "max_auto_hops": 6,
                    }
                )
                rid1 = r1["room"]["room_id"]
                step = {"n": 0}

                def fake_clarify(harness, prompt, *, thread_entry=None, mode=None, dangerously_skip_permissions=False, **kwargs):
                    m = thread_entry["name"]
                    recorded_modes.append((m, mode, dangerously_skip_permissions))
                    step["n"] += 1
                    if m == "CL-OwnerA" and step["n"] == 1:
                        return _fake_turn_result(
                            "需要确认字段名\n```ffa-dispatch\n"
                            '{"intent": "clarify", "to": ["CL-OwnerB"], "message": "API 要 method 参数吗？"}\n```'
                        )
                    if m == "CL-OwnerB":
                        return _fake_turn_result(
                            "是的\n```ffa-dispatch\n"
                            '{"intent": "report", "to": ["CL-OwnerA"], "message": "需要 method=lora-ft"}\n```'
                        )
                    if m == "CL-OwnerA" and step["n"] == 3:
                        return _fake_turn_result(
                            "请用户拍板：\n```ffa-question\n"
                            '[{"question": "是否保留旧接口？", "options": ["保留", "删除"]}]\n```'
                        )
                    return _fake_turn_result("已按人类选择完成！")

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_clarify):
                    coord.send_room_message(rid1, "@CL-OwnerA 检查并澄清接口")
                    b1 = _wait_room_settled(coord, rid1)
                    self.assertEqual(b1["room"]["status"], "waiting_user")
                    self.assertEqual(b1["room"]["pending_question"]["asked_by"], "CL-OwnerA")
                    # Verify CL-OwnerB ran in read-only plan mode with skip_perms=False
                    self.assertEqual(recorded_modes[1], ("CL-OwnerB", "plan", False))

                    coord.answer_room_question(rid1, "保留")
                    b2 = _wait_room_settled(coord, rid1)
                    self.assertEqual(b2["room"]["status"], "idle")

                # 2) Circuit breaker with max_auto_hops=1
                r2 = coord.create_room(
                    {
                        "title": "Breaker",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                        "max_auto_hops": 1,
                    }
                )
                rid2 = r2["room"]["room_id"]

                def fake_loop(harness, prompt, *, thread_entry=None, **kwargs):
                    m = thread_entry["name"]
                    if m == "CL-Lead":
                        return _fake_turn_result('```ffa-dispatch\n{"intent": "task", "to": ["CL-OwnerA"], "message": "go"}\n```')
                    return _fake_turn_result('```ffa-dispatch\n{"intent": "report", "to": ["CL-Lead"], "message": "back"}\n```')

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_loop):
                    coord.send_room_message(rid2, "ping pong")
                    b_cb = _wait_room_settled(coord, rid2)
                self.assertEqual(b_cb["room"]["status"], "paused")
                self.assertTrue(any(ev.get("kind") == "circuit_breaker" for ev in b_cb["timeline"]))
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_lead_read_only_survey_preserves_permissions_and_marks_timeline(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            cfg = replace(cfg, dangerously_skip_permissions=True)
            mgr = RunManager(cfg)
            seen: list[dict] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Read-only survey",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                    }
                )
                room_id = created["room"]["room_id"]
                self.assertEqual(created["room"]["max_auto_hops"], 16)

                def fake_run(harness, prompt, *, thread_entry=None, mode=None, dangerously_skip_permissions=False, **kwargs):
                    m = thread_entry["name"]
                    seen.append({"member": m, "prompt": prompt, "mode": mode, "skip": dangerously_skip_permissions})
                    if m == "CL-Lead":
                        return _fake_turn_result(
                            "我先派 CL-OwnerA 只读核查目录与代码契约。\n"
                            "```ffa-dispatch\n"
                            '{"intent": "task", "to": ["CL-OwnerA"], "task_id": "R1", "read_only": true, "message": "只读核查脚本参数"}\n'
                            "```"
                        )
                    return _fake_turn_result("已完成只读核查。")

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "把 OwnerA 接进控制台")
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual([x["member"] for x in seen], ["CL-Lead", "CL-OwnerA"])
                owner_call = seen[1]
                self.assertIn("【只读调研任务】", owner_call["prompt"])
                # Must keep SSH-capable permission flags instead of forcing mode="plan"
                self.assertNotEqual(owner_call["mode"], "plan")
                self.assertTrue(owner_call["skip"])

                owner_ev = [ev for ev in bundle["timeline"] if ev.get("type") == "agent" and ev.get("sender") == "CL-OwnerA"][-1]
                self.assertTrue(owner_ev.get("read_only"))
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_verify_and_challenge_one_round_reconciliation_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            calls: list[tuple[str, str]] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Verify 1-round",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                    }
                )
                room_id = created["room"]["room_id"]

                def fake_run(harness, prompt, *, thread_entry=None, **kwargs):
                    m = thread_entry["name"]
                    calls.append((m, prompt))
                    if m == "CL-Lead":
                        lead_round = sum(1 for who, _ in calls if who == "CL-Lead")
                        if lead_round == 1:
                            return _fake_turn_result(
                                "请挑刺复核口径。\n"
                                "```ffa-dispatch\n"
                                '{"intent": "verify", "to": ["CL-OwnerA"], "task_id": "V1", '
                                '"message": "检查 round2 与 Gain 口径", "evidence": ["index.json:round2"]}\n'
                                "```"
                            )
                        return _fake_turn_result(
                            "我还是想再让你复核一轮。\n"
                            "```ffa-dispatch\n"
                            '{"intent": "verify", "to": ["CL-OwnerA"], "task_id": "V1", '
                            '"message": "second verify attempt"}\n'
                            "```"
                        )
                    return _fake_turn_result(
                        "复核完成，发现口径差异。\n"
                        "```ffa-dispatch\n"
                        '{"intent": "report", "to": ["CL-Lead"], "task_id": "V1", '
                        '"message": "Gain 与 round2 分片不同", "evidence": ["build_index.py:120"]}\n'
                        "```"
                    )

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "核实 Gain 与 round2")
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual([m for m, _ in calls], ["CL-Lead", "CL-OwnerA", "CL-Lead"])
                self.assertIn("【挑刺复核模式 (Red-Team Verify)】", calls[1][1])
                self.assertIn("证据锚点：", calls[1][1])
                self.assertIn("index.json:round2", calls[1][1])

                owner_ev = [ev for ev in bundle["timeline"] if ev.get("type") == "agent" and ev.get("sender") == "CL-OwnerA"][0]
                self.assertEqual(owner_ev.get("intent"), "verify")
                self.assertTrue(owner_ev.get("read_only"))

                limit_events = [ev for ev in bundle["timeline"] if ev.get("kind") == "verify_limit_reached"]
                self.assertEqual(len(limit_events), 1)
                self.assertIn("1 轮证据对账上限", limit_events[0]["content"])
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_owner_challenge_defaults_to_lead_and_blocks_verify_bounce(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            calls: list[tuple[str, str]] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Challenge Lead",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                    }
                )
                room_id = created["room"]["room_id"]

                def fake_run(harness, prompt, *, thread_entry=None, **kwargs):
                    m = thread_entry["name"]
                    calls.append((m, prompt))
                    if m == "CL-OwnerA":
                        return _fake_turn_result(
                            "发现反证。\n"
                            "```ffa-dispatch\n"
                            '{"intent": "challenge", "message": "旧文档结论与现场产物矛盾", "evidence": ["metrics.json:nav=0.41"]}\n'
                            "```"
                        )
                    return _fake_turn_result(
                        "退回让 Owner 再查。\n"
                        "```ffa-dispatch\n"
                        '{"intent": "verify", "to": ["CL-OwnerA"], "message": "re-check please"}\n'
                        "```"
                    )

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "@CL-OwnerA 复核当前结论")
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual([m for m, _ in calls], ["CL-OwnerA", "CL-Lead"])
                self.assertIn("【反证质疑模式 (Challenge Reconciliation)】", calls[1][1])
                self.assertIn("metrics.json:nav=0.41", calls[1][1])

                lead_ev = [ev for ev in bundle["timeline"] if ev.get("type") == "agent" and ev.get("sender") == "CL-Lead"][0]
                self.assertEqual(lead_ev.get("intent"), "challenge")
                self.assertTrue(lead_ev.get("read_only"))

                limit_events = [ev for ev in bundle["timeline"] if ev.get("kind") == "verify_limit_reached"]
                self.assertEqual(len(limit_events), 1)
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_room_propagates_per_harness_model_and_effort_without_leaking_agy_model(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            cfg = replace(cfg, agy_model="gemini-agy-default")
            mgr = RunManager(cfg)
            recorded: list[dict] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Model Routing",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                    }
                )
                room_id = created["room"]["room_id"]

                def fake_run(harness, prompt, *, thread_entry=None, model=None, effort=None, **kwargs):
                    m = thread_entry["name"]
                    recorded.append({"member": m, "harness": harness, "model": model, "effort": effort})
                    if m == "CL-Lead" and len(recorded) == 1:
                        return _fake_turn_result(
                            "派发 Codex Owner。\n"
                            "```ffa-dispatch\n"
                            '{"intent": "task", "to": ["CL-OwnerA"], "task_id": "M1", "read_only": true, "message": "check"}\n'
                            "```"
                        )
                    return _fake_turn_result("done")

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(
                        room_id,
                        "请检查代码",
                        model_by_harness={"codex": "relaxycode/gpt-6.2-sol"},
                        effort_by_harness={"codex": "high"},
                    )
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual(bundle["room"]["model_by_harness"], {"codex": "relaxycode/gpt-6.2-sol"})
                self.assertEqual(bundle["room"]["effort_by_harness"], {"codex": "high"})
                self.assertEqual(
                    recorded,
                    [
                        {"member": "CL-Lead", "harness": "agy", "model": "gemini-agy-default", "effort": None},
                        {"member": "CL-OwnerA", "harness": "codex", "model": "relaxycode/gpt-6.2-sol", "effort": "high"},
                    ],
                )
                owner_ev = [ev for ev in bundle["timeline"] if ev.get("sender") == "CL-OwnerA"][-1]
                self.assertEqual(owner_ev.get("model"), "relaxycode/gpt-6.2-sol")
                self.assertEqual(owner_ev.get("effort"), "high")

                # Clearing codex override must NOT fall back to cfg.agy_model
                recorded.clear()
                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(
                        room_id,
                        "@CL-OwnerA 用默认配置再查一次",
                        model_by_harness={"codex": ""},
                        effort_by_harness={"codex": ""},
                    )
                    bundle2 = _wait_room_settled(coord, room_id)

                self.assertEqual(bundle2["room"]["model_by_harness"], {})
                self.assertEqual(bundle2["room"]["effort_by_harness"], {})
                self.assertEqual(
                    recorded,
                    [{"member": "CL-OwnerA", "harness": "codex", "model": None, "effort": None}],
                )
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_live_member_meta_caches_steps_focus_and_text_for_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Live Meta Cache",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                    }
                )
                room_id = created["room"]["room_id"]
                with coord._lock:
                    coord._active_members[room_id] = {"CL-Lead"}
                    coord._active_member_meta[(room_id, "CL-Lead")] = {
                        "role": "lead",
                        "harness": "codex",
                        "focus": "",
                        "status_text": "正在唤醒独立分支会话...",
                        "steps": [],
                        "text": "",
                    }

                coord._update_live_member_meta(
                    room_id,
                    "CL-Lead",
                    {"event": "step_update", "step_update": {"step_type": "focus", "focus": "统计 O-LoRA 指标"}},
                )
                coord._update_live_member_meta(
                    room_id,
                    "CL-Lead",
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "step_index": 1,
                            "tool_name": "exec",
                            "state": "ACTIVE",
                            "tool_info": {"name": "exec", "parameters": {"CommandLine": "ssh 955 summary"}},
                        },
                    },
                )
                coord._update_live_member_meta(
                    room_id,
                    "CL-Lead",
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "step_index": 1,
                            "tool_name": "exec",
                            "state": "DONE",
                            "tool_info": {"name": "exec", "parameters": {"CommandLine": "ssh 955 summary"}},
                        },
                    },
                )
                coord._update_live_member_meta(
                    room_id,
                    "CL-Lead",
                    {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "阶段汇总中"}},
                )

                bundle = coord.get_room_bundle(room_id)
                meta = bundle["room"]["active_member_meta"]["CL-Lead"]
                self.assertEqual(meta["focus"], "统计 O-LoRA 指标")
                self.assertEqual(meta["text"], "阶段汇总中")
                self.assertIn("正在调用工具：exec · ssh 955 summary", meta["status_text"])
                self.assertEqual(len(meta["steps"]), 1)
                self.assertEqual(meta["steps"][0]["label"], "exec")
                self.assertEqual(meta["steps"][0]["state"], "DONE")
                self.assertEqual(meta["steps"][0]["preview"], "ssh 955 summary")
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_room_image_routing_default_lead_and_at_mention_and_image_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            calls: list[dict] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {
                        "title": "Image Routing",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                    }
                )
                room_id = created["room"]["room_id"]
                img_path = str(Path(tmp) / "shot.png")

                def fake_run(harness, prompt, *, thread_entry=None, images=None, **kwargs):
                    calls.append({"member": thread_entry["name"], "prompt": prompt, "images": images})
                    return _fake_turn_result("已查看附图。")

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    # 1. Image-only message -> defaults to Lead
                    res1 = coord.send_room_message(room_id, "", images=[img_path])
                    bundle1 = _wait_room_settled(coord, room_id)
                    self.assertEqual(res1["targets"], ["CL-Lead"])
                    self.assertEqual(res1["event"]["images"], [img_path])
                    self.assertEqual(calls[-1]["member"], "CL-Lead")
                    self.assertEqual(calls[-1]["images"], [img_path])
                    self.assertIn("[用户附图，请使用 read_file 查看]", calls[-1]["prompt"])
                    self.assertIn(img_path, calls[-1]["prompt"])

                    # 2. @CL-OwnerA with image -> routes directly to CL-OwnerA
                    res2 = coord.send_room_message(room_id, "@CL-OwnerA 看下这张图", images=[img_path])
                    _wait_room_settled(coord, room_id)
                    self.assertEqual(res2["targets"], ["CL-OwnerA"])
                    self.assertEqual(calls[-1]["member"], "CL-OwnerA")
                    self.assertEqual(calls[-1]["images"], [img_path])
                    self.assertIn("@CL-OwnerA 看下这张图", calls[-1]["prompt"])
                    user_evs = [ev for ev in bundle1["timeline"] if ev.get("type") == "user"]
                    self.assertEqual(user_evs[0]["images"], [img_path])
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_live_process_waking_pid_and_trigger_sender_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            observed_mid: dict = {}
            published: list[dict] = []
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                orig_publish = coord._publish

                def spy_publish(rid: str, ev: dict) -> None:
                    published.append(ev)
                    orig_publish(rid, ev)

                coord._publish = spy_publish  # type: ignore[method-assign]
                created = coord.create_room(
                    {
                        "title": "Live Process Visibility",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA"],
                    }
                )
                room_id = created["room"]["room_id"]

                def fake_run(harness, prompt, *, thread_entry=None, on_process=None, **kwargs):
                    m = thread_entry["name"]
                    if m == "CL-OwnerA":
                        # Check starting state before on_process(proc)
                        pre = coord.get_room_bundle(room_id)["room"]["active_member_meta"]["CL-OwnerA"]
                        observed_mid["pre"] = dict(pre)
                        if callable(on_process):
                            on_process(SimpleNamespace(pid=424242))
                        mid = coord.get_room_bundle(room_id)["room"]["active_member_meta"]["CL-OwnerA"]
                        observed_mid["mid"] = dict(mid)
                        if callable(on_process):
                            on_process(None)
                        return _fake_turn_result(
                            "Owner done\n```ffa-dispatch\n"
                            '{"intent": "report", "to": ["CL-Lead"], "task_id": "P1", "message": "ok"}\n```'
                        )
                    return _fake_turn_result(
                        "Lead dispatch\n```ffa-dispatch\n"
                        '{"intent": "task", "to": ["CL-OwnerA"], "task_id": "P1", "read_only": true, "message": "go"}\n```'
                        if "Owner done" not in prompt
                        else "All good\n```ffa-dispatch\n" + '{"intent": "complete", "summary": "done"}\n' + "```"
                    )

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "检查进度展示")
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual(observed_mid["pre"]["sender"], "CL-Lead")
                self.assertEqual(observed_mid["pre"]["task_id"], "P1")
                self.assertEqual(observed_mid["pre"]["phase"], "starting")
                self.assertEqual(observed_mid["mid"]["phase"], "running")
                self.assertEqual(observed_mid["mid"]["pid"], 424242)
                self.assertIn("PID 424242", observed_mid["mid"]["status_text"])

                proc_events = [e for e in published if e.get("type") == "member_process" and e.get("member") == "CL-OwnerA"]
                self.assertGreaterEqual(len(proc_events), 2)
                self.assertEqual(proc_events[0]["pid"], 424242)
                self.assertEqual(proc_events[0]["phase"], "running")
                self.assertEqual(proc_events[-1]["phase"], "finalizing")

                waking_events = [e for e in published if e.get("type") == "member_start" and e.get("phase") == "waking"]
                self.assertTrue(any(e.get("member") == "CL-OwnerA" and e.get("sender") == "CL-Lead" for e in waking_events))

                owner_ev = [ev for ev in bundle["timeline"] if ev.get("type") == "agent" and ev.get("sender") == "CL-OwnerA"][0]
                self.assertEqual(owner_ev.get("trigger_sender"), "CL-Lead")
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_idle_timeout_triggers_on_silent_hang_and_allows_streaming_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            seen_events: list[dict] = []
            state_hang = {"response_text": "", "error": None, "usage": None}
            res_hang = run_streaming_cli(
                harness="codex",
                cmd=[sys.executable, "-u", "-c", "import time; print('tick1', flush=True); time.sleep(5)"],
                cwd=Path(tmp),
                conversation_id="conv-hang",
                env_overrides=None,
                config=cfg,
                line_handler=lambda line: state_hang.__setitem__("response_text", line.strip()),
                get_state=lambda: state_hang,
                on_event=seen_events.append,
                idle_timeout=0.35,
            )
            self.assertEqual(res_hang.outcome, "failed")
            self.assertIn("无新输出", res_hang.error or "")
            self.assertTrue(any(ev.get("event") == "idle_timeout" for ev in seen_events))

            seen_ok: list[dict] = []
            state_ok = {"response_text": "", "error": None, "usage": None}
            res_ok = run_streaming_cli(
                harness="codex",
                cmd=[
                    sys.executable,
                    "-u",
                    "-c",
                    "import time\nfor i in range(4):\n  print(f'step-{i}', flush=True)\n  time.sleep(0.18)\nprint('done', flush=True)",
                ],
                cwd=Path(tmp),
                conversation_id="conv-ok",
                env_overrides=None,
                config=cfg,
                line_handler=lambda line: state_ok.__setitem__("response_text", line.strip()),
                get_state=lambda: state_ok,
                on_event=seen_ok.append,
                idle_timeout=0.45,
            )
            self.assertEqual(res_ok.outcome, "completed")
            self.assertEqual(res_ok.response_text, "done")
            self.assertFalse(any(ev.get("event") == "idle_timeout" for ev in seen_ok))

    def test_stop_member_cancels_active_worker_without_pausing_room(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            started = threading.Event()
            release = threading.Event()
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {"title": "Stop Member", "group": "CL", "lead": "CL-Lead", "members": ["CL-OwnerA"]}
                )
                room_id = created["room"]["room_id"]

                def fake_run(harness, prompt, **kwargs):
                    started.set()
                    release.wait(timeout=3.0)
                    return _fake_turn_result(
                        "Should not hop\n```ffa-dispatch\n"
                        '{"intent": "task", "to": ["CL-Lead"], "message": "stale"}\n```',
                        outcome="interrupted_or_unknown",
                        error="用户已停止",
                    )

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "@CL-OwnerA 执行长任务")
                    self.assertTrue(started.wait(timeout=2.0))
                    stop_res = coord.stop_member(room_id, "CL-OwnerA")
                    self.assertTrue(stop_res["ok"])
                    release.set()
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual(bundle["room"]["status"], "idle")
                self.assertEqual(bundle["room"]["active_members"], [])
                kinds = [ev.get("kind") for ev in bundle["timeline"] if ev.get("type") == "system"]
                self.assertIn("member_stopped", kinds)
                # Ensure CL-Lead was NOT auto-hopped after manual stop
                self.assertFalse(any(ev.get("type") == "agent" and ev.get("sender") == "CL-Lead" for ev in bundle["timeline"]))
            finally:
                release.set()
                coord.shutdown()
                mgr.shutdown()

    def test_compact_envelope_and_owner_low_roundtrip_rules(self) -> None:
        self.assertIn("禁止短命令空轮询", TEAMWORK_SYSTEM_RULES)
        self.assertIn("write_stdin", TEAMWORK_SYSTEM_RULES)
        room = {"room_id": "r1", "title": "测试群", "group": "CL", "lead": "CL-Lead", "members": ["CL-Lead", "CL-OwnerA"]}
        spec = {
            "goal": "验证精简信封",
            "constraints": ["禁卡0"],
            "tasks": [
                {"id": "T1", "title": "已完成", "owner": "CL-OwnerA", "status": "done", "depends_on": []},
                {"id": "T2", "title": "当前任务", "owner": "CL-OwnerA", "status": "in_progress", "depends_on": ["T1"]},
            ],
        }
        bb = {"shared_notes": ["note1"], "projects": [{"name": "CL-OwnerA", "status": "active", "milestone": "M1"}]}
        full_p = build_member_team_message_prompt(
            room=room, spec=spec, recipient="CL-OwnerA", recipient_role="owner",
            sender="CL-Lead", intent="task", message="do T2", task_id="T2",
            blackboard_data=bb, compact_envelope=False,
        )
        compact_p = build_member_team_message_prompt(
            room=room, spec=spec, recipient="CL-OwnerA", recipient_role="owner",
            sender="CL-Lead", intent="task", message="do T2", task_id="T2",
            blackboard_data=None, compact_envelope=True,
        )
        self.assertIn(TEAMWORK_SYSTEM_RULES, full_p)
        self.assertIn(TEAMWORK_COMPACT_REMINDER, compact_p)
        self.assertIn("ffa-question", compact_p)
        self.assertIn('"questions"', compact_p)
        self.assertNotIn("项目群 Blackboard 摘要", compact_p)
        self.assertNotIn("[T1]", compact_p)
        self.assertIn("[T2]", compact_p)
        self.assertLess(len(compact_p), len(full_p) // 2)

    def test_branch_rollover_by_size_and_turn_count(self) -> None:
        self.assertEqual(BRANCH_ROLLOVER_MAX_BYTES, 4 * 1024 * 1024)
        self.assertEqual(BRANCH_ROLLOVER_MAX_TURNS, 10)
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            try:
                coord = TeamworkCoordinator(cfg, mgr)
                created = coord.create_room(
                    {"title": "Rollover Test", "group": "CL", "lead": "CL-Lead", "members": ["CL-OwnerA"]}
                )
                room_id = created["room"]["room_id"]
                rollout = Path(tmp) / "fake_rollout.jsonl"
                rollout.write_bytes(b"x" * 2048)

                entry = coord.store.load_branch_entry(room_id, "CL-OwnerA")
                entry = {
                    **entry,
                    "active_harness": "codex",
                    "bindings": {"codex": {"session_id": "old-sid-1", "native_path": str(rollout), "synced_up_to_seq": 1}},
                }
                coord.store.save_branch_entry(room_id, entry)
                coord.store.save_member_branch_state(
                    room_id,
                    "CL-OwnerA",
                    {
                        "initialized_session_id": "old-sid-1",
                        "blackboard_hash": "abc123",
                        "turns_since_rollover": 2,
                    },
                )

                std_keys = {"name", "thread_type", "group", "conversation_id", "cwd", "plans_md", "plans_js", "created_at", "active_harness", "ledger_file", "bindings"}

                def fake_switch_sync(c, args, *, harness_config_override=None):
                    e = coord.store.load_branch_entry(room_id, "CL-OwnerA")
                    cleaned = {k: v for k, v in e.items() if k in std_keys}
                    if args[0] == "switch":
                        cleaned["active_harness"] = "codex"
                        cleaned["bindings"] = {"codex": {"session_id": "new-sid-2", "native_path": str(Path(tmp) / "new.jsonl"), "synced_up_to_seq": 1}}
                    coord.store.save_branch_entry(room_id, cleaned)
                    return {"ok": True}

                with (
                    patch("flowforge.teamwork.store.is_ra_enabled", return_value=True),
                    patch("flowforge.teamwork.store.run_ra_thread_json", side_effect=fake_switch_sync),
                ):
                    hcfg_p = coord.store.harnesses_override_path(room_id)
                    hcfg_data = json.loads(hcfg_p.read_text(encoding="utf-8"))
                    hcfg_data["profiles"] = {"codex": {"driver": "codex"}}
                    hcfg_p.write_text(json.dumps(hcfg_data, ensure_ascii=False), encoding="utf-8")

                    # 1. Below thresholds -> no rollover
                    e0, info0 = coord.store.maybe_rollover_member_branch(room_id, "CL-OwnerA", "codex", max_bytes=4096, max_turns=6)
                    self.assertIsNone(info0)
                    self.assertEqual(e0["bindings"]["codex"]["session_id"], "old-sid-1")

                    # 2. Exceed size threshold -> triggers rollover and preserves metadata in branch_state.json
                    e1, info1 = coord.store.maybe_rollover_member_branch(room_id, "CL-OwnerA", "codex", max_bytes=1024, max_turns=6)
                    self.assertIsNotNone(info1)
                    self.assertEqual(info1["old_session_id"], "old-sid-1")
                    self.assertEqual(info1["new_session_id"], "new-sid-2")
                    st1 = coord.store.load_member_branch_state(room_id, "CL-OwnerA")
                    self.assertEqual(st1["rollover_count"], 1)
                    self.assertEqual(st1["turns_since_rollover"], 0)
                    self.assertIsNone(st1["initialized_session_id"])

                    # 3. Run two turns via TeamworkCoordinator on same session -> 2nd turn uses compact_envelope & skip_ui_protocol_header
                    seen_calls: list[dict] = []

                    def fake_turn_dispatch(harness, prompt, *, thread_entry=None, skip_ui_protocol_header=False, **kwargs):
                        cid = kwargs.get("conversation_id") or "new-sid-2"
                        if thread_entry and thread_entry.get("name") == "CL-OwnerA":
                            seen_calls.append({"prompt": prompt, "skip_ui_protocol_header": skip_ui_protocol_header})
                            return _fake_turn_result("Owner ok\n```ffa-dispatch\n" + '{"intent": "report", "to": ["CL-Lead"], "message": "done"}\n```', conv_id=cid)
                        return _fake_turn_result("Lead ok\n```ffa-dispatch\n" + '{"intent": "complete", "summary": "done"}\n```', conv_id=cid)

                    with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_turn_dispatch):
                        coord.send_room_message(room_id, "@CL-OwnerA round 1")
                        _wait_room_settled(coord, room_id)
                        coord.send_room_message(room_id, "@CL-OwnerA round 2")
                        _wait_room_settled(coord, room_id)

                    self.assertEqual(len(seen_calls), 2)
                    self.assertFalse(seen_calls[0]["skip_ui_protocol_header"])
                    self.assertIn(TEAMWORK_SYSTEM_RULES, seen_calls[0]["prompt"])
                    self.assertTrue(seen_calls[1]["skip_ui_protocol_header"])
                    self.assertNotIn(TEAMWORK_SYSTEM_RULES, seen_calls[1]["prompt"])
                    self.assertIn(TEAMWORK_COMPACT_REMINDER, seen_calls[1]["prompt"])

                    st_after = coord.store.load_member_branch_state(room_id, "CL-OwnerA")
                    self.assertEqual(st_after["initialized_session_id"], "new-sid-2")
                    self.assertEqual(st_after["turns_since_rollover"], 2)
                    self.assertEqual(st_after["rollover_count"], 1)

                    # 4. Record one more turn (total 3) -> triggers rollover by turn threshold
                    coord.store.record_branch_turn_state(room_id, "CL-OwnerA", session_id="new-sid-2", blackboard_hash="h1")
                    e2, info2 = coord.store.maybe_rollover_member_branch(room_id, "CL-OwnerA", "codex", max_bytes=9999999, max_turns=3)
                    self.assertIsNotNone(info2)
                    st2 = coord.store.load_member_branch_state(room_id, "CL-OwnerA")
                    self.assertEqual(st2["rollover_count"], 2)
                    self.assertEqual(st2["turns_since_rollover"], 0)
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_multi_lead_peer_clarify_readonly_dispatch_and_write_redirect(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            cfg = replace(cfg, dangerously_skip_permissions=True)
            mgr = RunManager(cfg)
            coord = TeamworkCoordinator(cfg, mgr)
            try:
                created = coord.create_room(
                    {
                        "title": "Multi-Lead Portal",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "co_leads": ["CL-OwnerA"],
                        "members": ["CL-OwnerB"],
                        "allow_peer_clarify": False,
                        "max_auto_hops": 12,
                    }
                )
                room = created["room"]
                room_id = room["room_id"]
                self.assertEqual(room["topology"], "multi_lead_star")
                self.assertEqual(room["co_leads"], ["CL-OwnerA"])
                self.assertEqual(room["members"], ["CL-Lead", "CL-OwnerA", "CL-OwnerB"])

                calls: list[dict] = []

                def fake_run(harness, prompt, *, thread_entry=None, mode=None, dangerously_skip_permissions=False, **kwargs):
                    # Extract recipient from prompt header
                    rec_m = re.search(r"你的身份：([^\s(]+)\s*\(([^)]+)\)", prompt)
                    rec = rec_m.group(1) if rec_m else (thread_entry["name"] if thread_entry else "?")
                    role = rec_m.group(2) if rec_m else "?"
                    calls.append({
                        "member": rec,
                        "role": role,
                        "mode": mode,
                        "skip": dangerously_skip_permissions,
                        "prompt": prompt,
                    })

                    if rec == "CL-Lead" and len([c for c in calls if c["member"] == "CL-Lead"]) == 1:
                        # Primary Lead clarifies directly with Co-Lead even when allow_peer_clarify=False
                        return _fake_turn_result(
                            "请协作 Lead 对齐接口。\n"
                            '```ffa-dispatch\n'
                            '{"intent": "clarify", "to": ["CL-OwnerA"], "message": "请确认实验参数展示字段"}\n'
                            '```'
                        )
                    if rec == "CL-OwnerA" and len([c for c in calls if c["member"] == "CL-OwnerA"]) == 1:
                        # Co-Lead dispatches read_only task directly to Owner
                        return _fake_turn_result(
                            "先请 OwnerB 只读核查参数。\n"
                            '```ffa-dispatch\n'
                            '{"intent": "task", "to": ["CL-OwnerB"], "read_only": true, "message": "只读检查 lr 和 rank"}\n'
                            '```'
                        )
                    if rec == "CL-OwnerB":
                        # Owner reports back to Co-Lead (empty `to` defaults to trigger_sender Co-Lead!)
                        return _fake_turn_result(
                            "已核查：lr=1e-4, rank=16。\n"
                            '```ffa-dispatch\n'
                            '{"intent": "report", "message": "lr=1e-4, rank=16"}\n'
                            '```'
                        )
                    if rec == "CL-OwnerA" and len([c for c in calls if c["member"] == "CL-OwnerA"]) == 2:
                        # Co-Lead tries a WRITE task -> must be redirected to Primary Lead!
                        return _fake_turn_result(
                            "需要 OwnerB 写导出脚本。\n"
                            '```ffa-dispatch\n'
                            '{"intent": "task", "to": ["CL-OwnerB"], "read_only": false, "message": "修改导出脚本"}\n'
                            '```'
                        )
                    if rec == "CL-Lead" and len([c for c in calls if c["member"] == "CL-Lead"]) == 2:
                        # Primary Lead can also send `report` directly to Co-Lead (e.g. replying to Co-Lead clarify)
                        return _fake_turn_result(
                            "已确认写任务提议并同步给协作 Lead。\n"
                            '```ffa-dispatch\n'
                            '{"intent": "report", "to": ["CL-OwnerA"], "message": "已收到写任务提议，可进入收尾", "evidence": ["spec.py:12"]}\n'
                            '```'
                        )
                    if rec == "CL-OwnerA" and len([c for c in calls if c["member"] == "CL-OwnerA"]) == 3:
                        # Co-Lead proposes complete -> redirected to Primary Lead to close round
                        return _fake_turn_result(
                            "协作侧已对齐完成。\n"
                            '```ffa-dispatch\n'
                            '{"intent": "complete", "summary": "协作侧确认完成"}\n'
                            '```'
                        )
                    if rec == "CL-Lead":
                        # Primary Lead receives redirected complete and closes round
                        return _fake_turn_result(
                            "本轮方案对齐完毕。\n"
                            '```ffa-dispatch\n'
                            '{"intent": "complete", "summary": "方案与字段对齐完成"}\n'
                            '```'
                        )
                    return _fake_turn_result("ok")

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "协商共享网页参数展示方案")
                    bundle = _wait_room_settled(coord, room_id)

                seq = [(c["member"], c["role"]) for c in calls]
                self.assertEqual(
                    seq,
                    [
                        ("CL-Lead", "lead"),
                        ("CL-OwnerA", "co_lead"),
                        ("CL-OwnerB", "owner"),
                        ("CL-OwnerA", "co_lead"),
                        ("CL-Lead", "lead"),
                        ("CL-OwnerA", "co_lead"),
                        ("CL-Lead", "lead"),
                    ],
                )
                self.assertTrue(calls[1]["skip"])
                self.assertNotEqual(calls[1]["mode"], "plan")
                self.assertIn("提议向 `CL-OwnerB` 派发写任务", calls[4]["prompt"])
                self.assertIn("spec.py:12", calls[5]["prompt"])
                self.assertEqual(bundle["room"]["status"], "completed")

                # Settings update can change co_leads dynamically
                updated = coord.update_room_settings(room_id, {"co_leads": []})
                self.assertEqual(updated["co_leads"], [])
                self.assertEqual(updated["topology"], "star")
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_parse_ffa_dispatch_accepts_action_and_structured_objective_fields(self) -> None:
        raw = (
            "先派发 T14。\n"
            "```ffa-dispatch\n"
            "{\n"
            '  "action": "task",\n'
            '  "to": "Qwen3VL-LoRA-FT",\n'
            '  "task_id": "T14",\n'
            '  "title": "纯 CPU 统计 token 分布",\n'
            '  "objective": "统计 COSINE 全量训练样本并生成 probe_dataset_128.json",\n'
            '  "details": {"host": "955", "strict_rules": ["CUDA_VISIBLE_DEVICES=\\"\\""]},\n'
            '  "expected_artifacts": ["/tmp/probe_dataset_128.json"]\n'
            "}\n"
            "```\n"
        )
        dispatches, clean = parse_ffa_dispatches(raw)
        self.assertEqual(len(dispatches), 1)
        d = dispatches[0]
        self.assertEqual(d["intent"], "task")
        self.assertEqual(d["to"], ["Qwen3VL-LoRA-FT"])
        self.assertEqual(d["task_id"], "T14")
        self.assertIn("纯 CPU 统计 token 分布", d["message"])
        self.assertIn("probe_dataset_128.json", d["message"])
        self.assertIn("955", d["message"])
        self.assertEqual(clean, "先派发 T14。")

    def test_fan_in_ignores_stale_spec_in_progress_and_buffers_parallel_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            coord = TeamworkCoordinator(cfg, mgr)
            try:
                created = coord.create_room(
                    {
                        "title": "Stale Spec Fan-in",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerA", "CL-OwnerB"],
                        "tasks": [
                            {
                                "id": "T_STALE",
                                "title": "Historical stale task",
                                "owner": "CL-OwnerB",
                                "status": "in_progress",
                            },
                            {
                                "id": "T14",
                                "title": "Active CPU task",
                                "owner": "CL-OwnerA",
                                "status": "in_progress",
                            },
                        ],
                    }
                )
                room_id = created["room"]["room_id"]
                seen: list[tuple[str, str]] = []

                def fake_run(harness, prompt, *, thread_entry=None, **kwargs):
                    m = thread_entry["name"] if thread_entry else "?"
                    seen.append((m, prompt))
                    if m == "CL-OwnerA":
                        return _fake_turn_result(
                            "T14 完成。\n"
                            '```ffa-dispatch\n'
                            '{"intent": "report", "to": ["CL-Lead"], "task_id": "T14", "message": "T14 指标 5760 条全通"}\n'
                            '```'
                        )
                    return _fake_turn_result(
                        "已收到 T14 汇报。\n"
                        '```ffa-dispatch\n'
                        '{"intent": "complete", "summary": "ok"}\n'
                        '```'
                    )

                with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                    coord.send_room_message(room_id, "@CL-OwnerA 执行 T14")
                    bundle = _wait_room_settled(coord, room_id)

                self.assertEqual([m for m, _ in seen], ["CL-OwnerA", "CL-Lead"])
                self.assertIn("T14 指标 5760 条全通", seen[1][1])
                self.assertEqual(bundle["room"]["status"], "completed")
            finally:
                coord.shutdown()
                mgr.shutdown()

    def test_cross_room_activity_injection_and_write_conflict_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = _make_fake_workspace(Path(tmp))
            mgr = RunManager(cfg)
            coord = TeamworkCoordinator(cfg, mgr)
            try:
                room_a = coord.create_room(
                    {
                        "title": "CL 实验调度",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerB"],
                        "tasks": [
                            {
                                "id": "T1",
                                "title": "汇总 O-LoRA 参数",
                                "owner": "CL-OwnerB",
                                "status": "done",
                                "artifacts_produced": ["/tmp/cl_results_summary.json"],
                            }
                        ],
                    }
                )["room"]["room_id"]
                room_b = coord.create_room(
                    {
                        "title": "统一共享门户",
                        "group": "CL",
                        "lead": "CL-Lead",
                        "members": ["CL-OwnerB"],
                    }
                )["room"]["room_id"]

                notes = coord.store.summarize_cross_room_activity(room_b, "CL-OwnerB")
                self.assertTrue(any("/tmp/cl_results_summary.json" in n for n in notes))

                # Simulate CL-OwnerB running a non-read-only write turn in Room A
                with coord._lock:
                    coord._active_members[room_a] = {"CL-OwnerB"}
                    coord._active_member_meta[(room_a, "CL-OwnerB")] = {
                        "role": "owner",
                        "read_only": False,
                        "phase": "running",
                    }

                seen_prompts: list[str] = []

                def fake_run(harness, prompt, *, thread_entry=None, **kwargs):
                    seen_prompts.append(prompt)
                    return _fake_turn_result("done")

                try:
                    # 1. Write task in Room B for CL-OwnerB MUST be intercepted with cross_room_conflict
                    with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                        coord._schedule_member_turn(
                            room_b,
                            member="CL-OwnerB",
                            sender="CL-Lead",
                            intent="task",
                            task_id="T9",
                            message="修改配置文件",
                            read_only_task=False,
                        )
                        bundle_b = _wait_room_settled(coord, room_b)
                    conflict_evs = [e for e in bundle_b["timeline"] if e.get("kind") == "cross_room_conflict"]
                    self.assertEqual(len(conflict_evs), 1)
                    self.assertIn("CL 实验调度", conflict_evs[0]["content"])

                    # 2. Read-only task in Room B for CL-OwnerB IS allowed and receives both warning & cross-room directory
                    seen_prompts.clear()
                    with patch("flowforge.teamwork.router.run_harness_turn", side_effect=fake_run):
                        coord._schedule_member_turn(
                            room_b,
                            member="CL-OwnerB",
                            sender="CL-Lead",
                            intent="task",
                            task_id="T10",
                            message="只读核查最新指标",
                            read_only_task=True,
                        )
                        _wait_room_settled(coord, room_b)
                    self.assertEqual(len(seen_prompts), 1)
                    self.assertIn("跨群并发写提醒", seen_prompts[0])
                    self.assertIn("跨群动态目录", seen_prompts[0])
                    self.assertIn("/tmp/cl_results_summary.json", seen_prompts[0])
                finally:
                    with coord._lock:
                        coord._active_members.pop(room_a, None)
                        coord._active_member_meta.pop((room_a, "CL-OwnerB"), None)
            finally:
                coord.shutdown()
                mgr.shutdown()


class TeamworkApiTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg, _ = _make_fake_workspace(Path(self._tmp.name))
        self.manager = RunManager(self.cfg)
        return create_app(self.cfg, manager=self.manager)

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        self._tmp.cleanup()

    async def test_blackboard_and_room_rest_and_archive_lock(self) -> None:
        resp_bb = await self.client.request("GET", "/api/groups/CL/blackboard")
        self.assertEqual(resp_bb.status, 200)
        bb_json = await resp_bb.json()
        self.assertTrue(bb_json["ok"])
        self.assertEqual(bb_json["data"]["group"], "CL")

        resp_create = await self.client.request(
            "POST",
            "/api/rooms",
            json={
                "title": "API Room",
                "group": "CL",
                "lead": "CL-Lead",
                "members": ["CL-OwnerA"],
                "goal": "API roundtrip",
            },
        )
        self.assertEqual(resp_create.status, 201)
        created = await resp_create.json()
        room_id = created["room"]["room_id"]

        resp_list = await self.client.request("GET", "/api/rooms")
        self.assertEqual(resp_list.status, 200)
        rooms = (await resp_list.json())["rooms"]
        self.assertEqual(len(rooms), 1)
        self.assertEqual(rooms[0]["room_id"], room_id)

        resp_patch = await self.client.request(
            "PATCH",
            f"/api/rooms/{room_id}",
            json={
                "title": "API Room v2",
                "group": "",
                "lead": "CL-OwnerA",
                "members": ["CL-OwnerB"],
                "allow_peer_clarify": True,
                "max_auto_hops": 12,
            },
        )
        self.assertEqual(resp_patch.status, 200)
        patched_room = (await resp_patch.json())["room"]
        self.assertEqual(patched_room["title"], "API Room v2")
        self.assertEqual(patched_room["group"], "")
        self.assertEqual(patched_room["lead"], "CL-OwnerA")
        self.assertEqual(patched_room["members"], ["CL-OwnerA", "CL-OwnerB"])
        self.assertTrue(patched_room["allow_peer_clarify"])
        self.assertEqual(patched_room["max_auto_hops"], 12)

        # Verify newly added CL-OwnerB got an isolated forked branch ledger
        teamwork = self.app[TEAMWORK_KEY]
        b_entry = teamwork.store.load_branch_entry(room_id, "CL-OwnerB")
        self.assertEqual(b_entry["thread_type"], "room_branch")
        self.assertEqual(b_entry["bindings"], {})

        # Restore CL-Lead without CL-OwnerB and verify branch file persists while member list shrinks;
        # also verify removing an actively executing member returns 409 Conflict
        with teamwork._lock:
            teamwork._active_members.setdefault(room_id, set()).add("CL-OwnerB")
        try:
            resp_busy = await self.client.request(
                "PATCH",
                f"/api/rooms/{room_id}",
                json={"lead": "CL-Lead", "members": ["CL-OwnerA"]},
            )
            self.assertEqual(resp_busy.status, 409)
        finally:
            with teamwork._lock:
                teamwork._active_members.get(room_id, set()).discard("CL-OwnerB")

        resp_patch2 = await self.client.request(
            "PATCH",
            f"/api/rooms/{room_id}",
            json={"group": "CL", "lead": "CL-Lead", "members": ["CL-OwnerA"]},
        )
        self.assertEqual(resp_patch2.status, 200)
        patched2 = (await resp_patch2.json())["room"]
        self.assertEqual(patched2["group"], "CL")
        self.assertEqual(patched2["lead"], "CL-Lead")
        self.assertEqual(patched2["members"], ["CL-Lead", "CL-OwnerA"])
        self.assertTrue(Path(b_entry["ledger_file"]).is_file())

        resp_spec = await self.client.request(
            "PATCH",
            f"/api/rooms/{room_id}/spec",
            json={
                "goal": "Updated goal",
                "tasks": [{"id": "T1", "title": "Task 1", "owner": "CL-OwnerA", "depends_on": []}],
            },
        )
        self.assertEqual(resp_spec.status, 200)
        self.assertEqual((await resp_spec.json())["spec"]["goal"], "Updated goal")

        # SSE snapshot check
        resp_sse = await self.client.request("GET", f"/api/rooms/{room_id}/stream")
        self.assertEqual(resp_sse.status, 200)
        first_chunk = await resp_sse.content.readline()
        self.assertIn(b"snapshot", first_chunk)
        resp_sse.close()

        # Checkpoint sync preview & execution (non-locking)
        resp_sync_prev = await self.client.request("GET", f"/api/rooms/{room_id}/archive-preview?mode=sync")
        self.assertEqual(resp_sync_prev.status, 200)
        sync_prev_json = await resp_sync_prev.json()
        self.assertEqual(sync_prev_json["mode"], "sync")
        self.assertIn("阶段同步 #1", sync_prev_json["suggested_title"])
        self.assertIn("作战群阶段同步：", sync_prev_json["suggested_summary"])

        # Sync conflict while active_members non-empty -> 409
        with teamwork._lock:
            teamwork._active_members.setdefault(room_id, set()).add("CL-Lead")
        try:
            resp_sync_busy = await self.client.request(
                "POST",
                f"/api/rooms/{room_id}/sync",
                json={"targets": ["CL-Lead"], "title": "Busy", "summary": "Should fail"},
            )
            self.assertEqual(resp_sync_busy.status, 409)
        finally:
            with teamwork._lock:
                teamwork._active_members.get(room_id, set()).discard("CL-Lead")

        resp_sync = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/sync",
            json={"targets": ["CL-Lead", "CL-OwnerA"], "title": "Milestone 1", "summary": "Checkpoint summary"},
        )
        self.assertEqual(resp_sync.status, 200)
        sync_json = await resp_sync.json()
        self.assertTrue(sync_json["ok"])
        self.assertEqual(sync_json["room"]["status"], "idle")
        self.assertIsNotNone(sync_json["room"]["last_synced_at"])
        self.assertEqual(len(sync_json["room"]["sync_history"]), 1)
        self.assertEqual(sync_json["room"]["sync_history"][0]["title"], "Milestone 1")
        self.assertTrue((teamwork.store.room_dir(room_id) / "checkpoints" / "checkpoint_01.md").is_file())
        self.assertEqual(sync_json["event"]["kind"], "checkpoint_synced")

        # Room remains editable after checkpoint sync
        resp_spec_after_sync = await self.client.request(
            "PATCH",
            f"/api/rooms/{room_id}/spec",
            json={
                "goal": "Updated goal round 2",
                "model_by_harness": {"codex": "relaxycode/gpt-6.2-sol"},
                "effort_by_harness": {"codex": "high"},
            },
        )
        self.assertEqual(resp_spec_after_sync.status, 200)
        self.assertEqual((await resp_spec_after_sync.json())["spec"]["goal"], "Updated goal round 2")
        detail_after_spec = await (await self.client.request("GET", f"/api/rooms/{room_id}")).json()
        self.assertEqual(detail_after_spec["room"]["model_by_harness"], {"codex": "relaxycode/gpt-6.2-sol"})
        self.assertEqual(detail_after_spec["room"]["effort_by_harness"], {"codex": "high"})

        # Room image upload (single & model_file compressed) + /api/media fetch
        from aiohttp import FormData

        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        form = FormData()
        form.add_field("file", png_bytes, filename="room_shot.png", content_type="image/png")
        resp_up = await self.client.request("POST", f"/api/rooms/{room_id}/uploads", data=form)
        self.assertEqual(resp_up.status, 200)
        up_json = await resp_up.json()
        self.assertTrue(Path(up_json["path"]).is_file())
        self.assertFalse(up_json["compressed"])
        self.assertTrue(up_json["url"].startswith("/api/media?path="))
        resp_media = await self.client.request("GET", up_json["url"])
        self.assertEqual(resp_media.status, 200)
        self.assertEqual(await resp_media.read(), png_bytes)

        jpg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
        form_comp = FormData()
        form_comp.add_field("file", png_bytes, filename="room_hd.png", content_type="image/png")
        form_comp.add_field("model_file", jpg_bytes, filename="room_hd.jpg", content_type="image/jpeg")
        resp_up2 = await self.client.request("POST", f"/api/rooms/{room_id}/uploads", data=form_comp)
        self.assertEqual(resp_up2.status, 200)
        up2_json = await resp_up2.json()
        self.assertTrue(up2_json["compressed"])
        self.assertEqual(up2_json["model_size"], len(jpg_bytes))
        self.assertTrue(up2_json["path"].endswith("-model.jpg"))
        self.assertTrue(Path(up2_json["original_path"]).is_file())
        self.assertEqual(Path(up2_json["path"]).read_bytes(), jpg_bytes)
        self.assertEqual(Path(up2_json["original_path"]).read_bytes(), png_bytes)

        # Stopping a non-active member returns 409 Conflict
        resp_stop_idle = await self.client.request("POST", f"/api/rooms/{room_id}/members/CL-OwnerA/stop", json={})
        self.assertEqual(resp_stop_idle.status, 409)

        # Waiting user question dismiss clears pending_question & waiting_user task -> idle (0 token)
        cur_rm = teamwork.store.load_room(room_id)
        teamwork.store.save_room(
            {
                **cur_rm,
                "status": "waiting_user",
                "pending_question": {
                    "id": "q-test-1",
                    "asked_by": "CL-Lead",
                    "questions": [{"question": "Pick one?", "options": ["A", "B"], "is_multi_select": False}],
                },
            }
        )
        teamwork._mark_task_status(room_id, "T1", status="waiting_user", owner="CL-Lead")
        resp_dismiss = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/questions/dismiss",
            json={"question_id": "q-test-1"},
        )
        self.assertEqual(resp_dismiss.status, 200)
        dis_json = await resp_dismiss.json()
        self.assertTrue(dis_json["ok"])
        self.assertTrue(dis_json["dismissed"])
        self.assertEqual(dis_json["room"]["status"], "idle")
        self.assertIsNone(dis_json["room"]["pending_question"])
        self.assertEqual(dis_json["event"]["kind"], "question_skipped")
        spec_after_dis = teamwork.store.load_spec(room_id)
        self.assertEqual(spec_after_dis["tasks"][0]["status"], "pending")
        self.assertEqual(teamwork.get_room_bundle(room_id)["room"]["active_members"], [])

        # Zero-token system-event alert + dedupe + stays idle
        resp_sys1 = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/system-event",
            json={
                "kind": "watchdog_alert",
                "sender": "watchdog",
                "content": "检测到 CL-OwnerA (PID 9999) OOM 退出",
                "dedupe_key": "wd:exp1:crashed:9999",
                "meta": {"exp_id": "exp1"},
            },
        )
        self.assertEqual(resp_sys1.status, 200)
        sys1_json = await resp_sys1.json()
        self.assertTrue(sys1_json["ok"])
        self.assertFalse(sys1_json["deduped"])
        self.assertEqual(sys1_json["event"]["kind"], "watchdog_alert")

        resp_sys2 = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/system-event",
            json={
                "kind": "watchdog_alert",
                "sender": "watchdog",
                "content": "检测到 CL-OwnerA (PID 9999) OOM 退出",
                "dedupe_key": "wd:exp1:crashed:9999",
            },
        )
        self.assertEqual(resp_sys2.status, 200)
        self.assertTrue((await resp_sys2.json())["deduped"])

        detail_after_sys = await (await self.client.request("GET", f"/api/rooms/{room_id}")).json()
        self.assertEqual(detail_after_sys["room"]["status"], "idle")
        self.assertEqual(detail_after_sys["room"]["active_members"], [])

        resp_prev = await self.client.request("GET", f"/api/rooms/{room_id}/archive-preview")
        self.assertEqual(resp_prev.status, 200)
        prev_json = await resp_prev.json()
        self.assertEqual(prev_json["mode"], "archive")
        self.assertIn("API Room", prev_json["suggested_summary"])

        resp_arch = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/archive",
            json={"targets": ["CL-Lead", "CL-OwnerA"], "title": "Done", "summary": "Merged summary"},
        )
        self.assertEqual(resp_arch.status, 200)
        arch_json = await resp_arch.json()
        self.assertEqual(arch_json["room"]["status"], "archived")

        # Syncing an archived room returns 409 Conflict
        resp_sync_arch = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/sync",
            json={"targets": ["CL-Lead"], "title": "After archive", "summary": "Nope"},
        )
        self.assertEqual(resp_sync_arch.status, 409)

        # Sending message or uploading image to archived room returns 409 Conflict
        form_arch = FormData()
        form_arch.add_field("file", png_bytes, filename="room_shot2.png", content_type="image/png")
        resp_up_arch = await self.client.request("POST", f"/api/rooms/{room_id}/uploads", data=form_arch)
        self.assertEqual(resp_up_arch.status, 409)

        resp_msg = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/messages",
            json={"content": "hello"},
        )
        self.assertEqual(resp_msg.status, 409)

        resp_sys_arch = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/system-event",
            json={"content": "should fail on archived"},
        )
        self.assertEqual(resp_sys_arch.status, 409)

        resp_dis_arch = await self.client.request(
            "POST",
            f"/api/rooms/{room_id}/questions/dismiss",
            json={},
        )
        self.assertEqual(resp_dis_arch.status, 409)

        # DELETE conflict while active_members non-empty -> 409
        with teamwork._lock:
            teamwork._active_members.setdefault(room_id, set()).add("CL-Lead")
        try:
            resp_del_busy = await self.client.request("DELETE", f"/api/rooms/{room_id}")
            self.assertEqual(resp_del_busy.status, 409)
        finally:
            with teamwork._lock:
                teamwork._active_members.get(room_id, set()).discard("CL-Lead")

        # DELETE succeeds cleanly, removes room dir, keeps main ledgers untouched
        main_owner_ledger = Path(self.cfg.threads_file).parent / "ledgers" / "CL__CL-OwnerA.jsonl"
        self.assertTrue(main_owner_ledger.is_file())
        resp_del = await self.client.request("DELETE", f"/api/rooms/{room_id}")
        self.assertEqual(resp_del.status, 200)
        del_json = await resp_del.json()
        self.assertTrue(del_json["ok"])
        self.assertTrue(del_json["deleted"])
        self.assertEqual(del_json["room_id"], room_id)
        self.assertFalse(teamwork.store.room_dir(room_id).exists())
        self.assertTrue(main_owner_ledger.is_file())

        resp_gone = await self.client.request("GET", f"/api/rooms/{room_id}")
        self.assertEqual(resp_gone.status, 404)


if __name__ == "__main__":
    unittest.main()
