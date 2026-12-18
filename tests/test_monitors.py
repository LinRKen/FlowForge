"""Comprehensive tests for FFa Universal Zero-Token Monitors subsystem."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig
from flowforge.monitors import (
    MonitorActor,
    MonitorEngine,
    MonitorPermissionError,
    MonitorStore,
    clip_digest,
    format_webhook_payload,
)
from flowforge.skills import discover_skills, match_explicit_skills
from flowforge.web.server import create_app
from flowforge.teamwork.protocol import parse_ffa_dispatches


def _make_cfg(tmp: Path) -> FlowForgeConfig:
    return FlowForgeConfig(
        plans_dir=tmp / "plans",
        runs_dir=tmp / "runs",
        skills_dir=Path("/home/lrk/FlowForge-agy/skills"),
        rules_dir=tmp / "rules",
        protocol_log_dir=tmp / "logs",
        threads_file=tmp / "threads.json",
    )


class UniversalMonitorsTests(unittest.IsolatedAsyncioTestCase):
    async def test_incremental_log_offset_prevents_old_oom_retrigger_and_auto_disarms_on_done(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            log_file = tmp / "probe.log"
            log_file.write_text("STEP 1 ok\nCUDA out of memory on bs=32\n", encoding="utf-8")

            wakes: list[tuple[str, str | None, str]] = []
            engine = MonitorEngine(
                cfg,
                wake_room_member=lambda rid, mem, msg, meta: wakes.append((rid, mem, msg)),
            )
            mon = engine.create_monitor(
                {
                    "name": "LoRA-FT 压测",
                    "target": {"type": "room", "room_id": "room-1", "member": "OwnerA"},
                    "probe": {"kind": "process_log", "log_path": str(log_file), "stall_sec": 0},
                    "policy": {"debounce_sec": 0, "cooldown_sec": 600, "auto_disarm_on_done": True},
                }
            )
            # First probe sees OOM in initial log -> triggers 1 error wake
            m1 = await engine.probe_now(mon["id"])
            self.assertEqual(m1["runtime"]["phase"], "error")
            self.assertEqual(len(wakes), 1)
            self.assertGreater(m1["runtime"]["log_offset"], 0)

            # Append healthy progress lines (no new error) -> old OOM must NOT re-trigger!
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write("CANDIDATE_START bs=16\nstep 1 loss=6.9\n")
            m2 = await engine.probe_now(mon["id"])
            self.assertEqual(m2["runtime"]["phase"], "running")
            self.assertEqual(len(wakes), 1)

            # Append done marker -> triggers done wake and auto-disarms to completed
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write('VRAM_PROBE_DONE {"status":"PASS","max_bs":16}\n')
            m3 = await engine.probe_now(mon["id"])
            self.assertEqual(m3["status"], "completed")
            self.assertEqual(len(wakes), 2)
            self.assertIn("VRAM_PROBE_DONE", wakes[-1][2])

    async def test_artifact_and_command_probes_and_digest_clipping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            res_dir = tmp / "results"
            res_dir.mkdir()
            (res_dir / "a.json").write_text('{"ok":1}', encoding="utf-8")

            chat_wakes: list[tuple[str, str]] = []
            engine = MonitorEngine(
                cfg,
                wake_chat=lambda cid, msg, meta: chat_wakes.append((cid, msg)),
            )

            art = engine.create_monitor(
                {
                    "name": "3 份结果凑齐",
                    "target": {"type": "chat", "chat_id": "chat-1"},
                    "probe": {"kind": "artifact", "dir": str(res_dir), "glob": "*.json", "min_count": 3},
                    "policy": {"debounce_sec": 0},
                }
            )
            r1 = await engine.probe_now(art["id"])
            self.assertEqual(r1["status"], "active")
            self.assertEqual(len(chat_wakes), 0)

            (res_dir / "b.json").write_text('{"ok":2}', encoding="utf-8")
            (res_dir / "c.json").write_text('{"ok":3}', encoding="utf-8")
            r2 = await engine.probe_now(art["id"])
            self.assertEqual(r2["status"], "completed")
            self.assertEqual(len(chat_wakes), 1)

            # Command probe: rc 10 => done, oversized output hard-clipped <= 1.5KB
            cmd_mon = engine.create_monitor(
                {
                    "name": "自定义命令探针",
                    "target": {"type": "chat", "chat_id": "chat-1"},
                    "probe": {
                        "kind": "command",
                        "command": "python3 -c \"print('\\n'.join(f'line-{i}-' + 'x'*80 for i in range(60)))\"; exit 10",
                    },
                    "policy": {"debounce_sec": 0},
                }
            )
            cm = await engine.probe_now(cmd_mon["id"])
            self.assertEqual(cm["status"], "completed")
            self.assertLessEqual(len(cm["runtime"]["last_digest"].encode("utf-8")), 1536)

    async def test_remote_host_batching_coalesces_two_monitors_into_one_ssh_call(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            engine = MonitorEngine(cfg)

            m1 = engine.create_monitor(
                {
                    "name": "GPU6",
                    "target": {"type": "room", "room_id": "room-1", "member": "OwnerA"},
                    "probe": {"kind": "process_log", "host": "955", "pid": 111, "gpus": [6]},
                }
            )
            m2 = engine.create_monitor(
                {
                    "name": "GPU7",
                    "target": {"type": "room", "room_id": "room-1", "member": "OwnerB"},
                    "probe": {"kind": "process_log", "host": "955", "pid": 222, "gpus": [7]},
                }
            )
            # Force both due immediately
            for m in (m1, m2):
                m["runtime"]["next_check_at"] = "2020-01-01T00:00:00+08:00"
                engine.store.save(m, flush_immediately=True)

            mock_batch = AsyncMock(
                return_value={
                    "results": {
                        m1["id"]: {"kind": "process_log", "alive": True, "ps_info": "111 S 01:00", "log": {"exists": False}, "gpus": []},
                        m2["id"]: {"kind": "process_log", "alive": True, "ps_info": "222 S 01:00", "log": {"exists": False}, "gpus": []},
                    }
                }
            )
            engine.ssh_pool.run_batched_remote_probe = mock_batch  # type: ignore[method-assign]

            stats = await engine.run_tick()
            self.assertEqual(stats["probed"], 2)
            self.assertEqual(mock_batch.await_count, 1)
            called_host, called_jobs = mock_batch.await_args.args[:2]
            self.assertEqual(called_host, "955")
            self.assertEqual({j["id"] for j in called_jobs}, {m1["id"], m2["id"]})

    async def test_permissions_pause_suppression_busy_queue_debounce_and_fanin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)

            paused_rooms: set[str] = set()
            busy_members: set[tuple[str, str]] = set()
            wakes: list[tuple[str, str | None, str]] = []
            banners: list[tuple[str, str, str]] = []

            engine = MonitorEngine(
                cfg,
                wake_room_member=lambda rid, mem, msg, meta: wakes.append((rid, mem, msg)),
                post_room_event=lambda rid, kind, content, dk, meta: banners.append((rid, kind, content)),
                is_room_paused=lambda rid: rid in paused_rooms,
                is_room_member_busy=lambda rid, mem: (rid, str(mem or "")) in busy_members,
                get_room_info=lambda rid: {"room_id": rid, "lead": "EXP", "members": ["EXP", "OwnerA", "OwnerB"]},
            )

            # Permission checks
            owner_a = MonitorActor(source="agent", room_id="room-1", member="OwnerA", role="owner")
            with self.assertRaises(MonitorPermissionError):
                engine.create_monitor(
                    {
                        "target": {"type": "room", "room_id": "room-1", "member": "OwnerB"},
                        "probe": {"kind": "timer", "delay_sec": 30},
                    },
                    actor=owner_a,
                )
            with self.assertRaises(MonitorPermissionError):
                engine.create_monitor(
                    {
                        "target": {"type": "room", "room_id": "room-2", "member": "OwnerA"},
                        "probe": {"kind": "timer", "delay_sec": 30},
                    },
                    actor=owner_a,
                )

            # Owner can create monitor for itself -> Fan-in sees active owner monitor!
            mon_a = engine.create_monitor(
                {
                    "name": "OwnerA Job",
                    "target": {"type": "room", "room_id": "room-1", "member": "OwnerA"},
                    "probe": {"kind": "timer", "delay_sec": 30, "prompt": "检查 A"},
                    "policy": {"debounce_sec": 0},
                },
                actor=owner_a,
            )
            self.assertTrue(
                engine.has_active_owner_monitor("room-1", exclude_member="OwnerB", owner_members={"OwnerA", "OwnerB"})
            )
            self.assertFalse(
                engine.has_active_owner_monitor("room-1", exclude_member="OwnerA", owner_members={"OwnerA", "OwnerB"})
            )

            # Busy-aware queueing: while OwnerA is busy, firing stays buffered until idle
            busy_members.add(("room-1", "OwnerA"))
            await engine.probe_now(mon_a["id"])
            self.assertEqual(len(wakes), 0)
            busy_members.discard(("room-1", "OwnerA"))
            delivered = await engine.flush_deliveries(force_all=True)
            self.assertEqual(delivered, 1)
            self.assertEqual(len(wakes), 1)

            # Pause room suppresses auto-wake (downgrades to banner_only)
            lead_actor = MonitorActor(source="agent", room_id="room-1", member="EXP", role="lead")
            mon_b = engine.create_monitor(
                {
                    "name": "Lead 盯 OwnerB",
                    "target": {"type": "room", "room_id": "room-1", "member": "OwnerB"},
                    "probe": {"kind": "timer", "delay_sec": 30},
                    "policy": {"debounce_sec": 0},
                },
                actor=lead_actor,
            )
            paused_rooms.add("room-1")
            engine.on_room_paused("room-1")
            await engine.probe_now(mon_b["id"])
            self.assertEqual(len(wakes), 1)  # still 1, not woken while paused!
            self.assertTrue(any("未自动唤醒" in b[2] for b in banners))

            # Archive/close cancels all active monitors in room
            mon_c = engine.create_monitor(
                {
                    "name": "待清理",
                    "target": {"type": "room", "room_id": "room-1", "member": "EXP"},
                    "probe": {"kind": "timer", "delay_sec": 300},
                },
                actor=lead_actor,
            )
            closed = engine.on_room_closed("room-1")
            self.assertGreaterEqual(closed, 1)
            self.assertEqual(engine.get_monitor(mon_c["id"])["status"], "cancelled")

    async def test_max_wakes_circuit_breaker_and_debounce_coalescing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            wakes: list[str] = []
            engine = MonitorEngine(cfg, wake_chat=lambda cid, msg, meta: wakes.append(msg))

            # Debounce coalescing: 2 timers for same chat within debounce window -> 1 wake
            t1 = engine.create_monitor(
                {
                    "name": "T1",
                    "target": {"type": "chat", "chat_id": "c1"},
                    "probe": {"kind": "timer", "delay_sec": 30, "prompt": "任务 1"},
                    "policy": {"debounce_sec": 30},
                }
            )
            t2 = engine.create_monitor(
                {
                    "name": "T2",
                    "target": {"type": "chat", "chat_id": "c1"},
                    "probe": {"kind": "timer", "delay_sec": 30, "prompt": "任务 2"},
                    "policy": {"debounce_sec": 30},
                }
            )
            for m in (t1, t2):
                m["runtime"]["next_check_at"] = "2020-01-01T00:00:00+08:00"
                engine.store.save(m, flush_immediately=True)
            await engine.run_tick()
            self.assertEqual(len(wakes), 0)  # still inside 30s debounce window
            await engine.flush_deliveries(force_all=True)
            self.assertEqual(len(wakes), 1)
            self.assertIn("共 2 项事件", wakes[0])

            # Max wakes circuit breaker (max_wakes=1 on repeat timer)
            rep = engine.create_monitor(
                {
                    "name": "RepeatTimer",
                    "target": {"type": "chat", "chat_id": "c2"},
                    "probe": {"kind": "timer", "delay_sec": 30, "repeat": True},
                    "policy": {"debounce_sec": 0, "max_wakes": 1, "auto_disarm_on_done": False},
                }
            )
            await engine.probe_now(rep["id"])
            self.assertEqual(engine.get_monitor(rep["id"])["runtime"]["wakes_used"], 1)
            await engine.probe_now(rep["id"])
            self.assertEqual(engine.get_monitor(rep["id"])["status"], "exhausted")

    async def test_watch_skill_discovery_dispatch_watch_and_webhook_formats(self) -> None:
        skills = discover_skills(None, global_skills_dir=Path("/home/lrk/FlowForge-agy/skills"))
        watch_skills = [s for s in skills if s.name == "watch"]
        self.assertEqual(len(watch_skills), 1)
        self.assertEqual(watch_skills[0].invocation, "auto")
        matched = match_explicit_skills("/watch 帮我盯 955 卡 6", skills)
        self.assertEqual([s.name for s in matched], ["watch"])

        text = """已启动压测。
```ffa-dispatch
{
  "intent": "watch",
  "task_id": "T15",
  "message": "挂监控等待完赛",
  "watch": {"name": "GPU6", "probe": {"kind": "process_log", "host": "955", "pid": 999}}
}
```"""
        disps, clean = parse_ffa_dispatches(text)
        self.assertEqual(len(disps), 1)
        self.assertEqual(disps[0]["intent"], "watch")
        self.assertEqual(disps[0]["watch"]["probe"]["pid"], 999)
        self.assertIn("已启动压测", clean)

        # CLI-registered watch signoff (`to: ["user"]`, no probe payload) parses cleanly with watch=None
        signoff_text = """监控已挂起。
```ffa-dispatch
{"intent": "watch", "to": ["user"], "task_id": "T20", "message": "已通过 ffa-watch 挂起监控，进入等待态"}
```"""
        s_disps, _ = parse_ffa_dispatches(signoff_text)
        self.assertEqual(len(s_disps), 1)
        self.assertEqual(s_disps[0]["intent"], "watch")
        self.assertIsNone(s_disps[0]["watch"])

        self.assertEqual(
            format_webhook_payload("https://open.feishu.cn/open-apis/bot/v2/hook/abc", title="T", body="B", meta={})["msg_type"],
            "text",
        )
        self.assertEqual(
            format_webhook_payload("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", title="T", body="B", meta={})["msgtype"],
            "text",
        )
        self.assertEqual(
            format_webhook_payload("https://api.day.app/key/", title="T", body="B", meta={})["title"],
            "T",
        )
        clipped = clip_digest("\n".join(f"line {i}" for i in range(100)), max_lines=10, max_bytes=300)
        self.assertLessEqual(len(clipped.encode("utf-8")), 300)

    async def test_http_rest_api_crud_and_actor_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            app = create_app(cfg)
            async with TestClient(TestServer(app)) as client:
                # Create via REST API as user
                resp = await client.post(
                    "/api/monitors",
                    json={
                        "name": "API Timer",
                        "target": {"type": "chat", "chat_id": "chat-api"},
                        "probe": {"kind": "timer", "delay_sec": 60},
                    },
                )
                self.assertEqual(resp.status, 201)
                data = await resp.json()
                mid = data["monitor"]["id"]

                # Agent from another chat gets 403 when trying to cancel
                forb = await client.post(
                    f"/api/monitors/{mid}/cancel",
                    headers={"X-FFA-Actor-Source": "agent", "X-FFA-Chat-Id": "other-chat"},
                    json={},
                )
                self.assertEqual(forb.status, 403)

                # Pause -> Resume -> Cancel as user
                p_res = await client.post(f"/api/monitors/{mid}/pause", json={})
                self.assertEqual(p_res.status, 200)
                self.assertEqual((await p_res.json())["monitor"]["status"], "paused")

                r_res = await client.post(f"/api/monitors/{mid}/resume", json={})
                self.assertEqual(r_res.status, 200)
                self.assertEqual((await r_res.json())["monitor"]["status"], "active")

                # Webhook config patch
                cfg_res = await client.patch(
                    "/api/monitors/config",
                    json={"default_webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test", "webhook_enabled": True},
                )
                self.assertEqual(cfg_res.status, 200)
                self.assertEqual(
                    (await cfg_res.json())["config"]["default_webhook_url"],
                    "https://open.feishu.cn/open-apis/bot/v2/hook/test",
                )

                c_res = await client.post(f"/api/monitors/{mid}/cancel", json={})
                self.assertEqual(c_res.status, 200)
                self.assertEqual((await c_res.json())["monitor"]["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
