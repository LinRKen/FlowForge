from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig
from flowforge.events_db import RuntimeStateDB
from flowforge.ledger.adapters.claude import ClaudeAdapter, encode_claude_project_dir
from flowforge.ledger.adapters.codex import ensure_codex_trusted_root
from flowforge.ledger.context_budget import (
    build_context_minimap,
    estimate_text_tokens,
    pack_turns_for_budget,
    resolve_soft_limit_tokens,
)
from flowforge.ledger.ledger import CanonicalLedger
from flowforge.ledger.models import CanonicalTurn, HarnessBinding
from flowforge.ledger.service import run_ledger_json_inprocess
from flowforge.web.server import create_app


class Stage2LedgerAndContextUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_canonical_ledger_preserves_d1_d2_fields_and_smart_packing(self) -> None:
        ledger_file = self.root / "demo.jsonl"
        ledger = CanonicalLedger(ledger_file)
        raw_turns = []
        for i in range(1, 25):
            raw_turns.append(
                {
                    "user_text": f"Turn {i} prompt " + ("详细背景说明" * 40),
                    "assistant_text": f"Turn {i} reply " + ("执行分析与输出细节" * 60),
                    "status": "interrupted" if i == 5 else "completed",
                    "error": "SIGINT" if i == 5 else None,
                    "tool_evidence": [{"kind": "file_change", "path": f"src/f{i}.py"}] if i == 5 else [],
                }
            )
        appended = ledger.append_turns("codex", raw_turns)
        self.assertEqual(len(appended), 24)

        reloaded = ledger.read_turns()
        self.assertEqual(reloaded[4].status, "interrupted")
        self.assertEqual(reloaded[4].error, "SIGINT")
        self.assertEqual(reloaded[4].tool_evidence[0]["path"], "src/f5.py")

        # Smart packing with small budget preserves Turn 1 + middle summary + recent 12 verbatim
        packed, meta = pack_turns_for_budget(
            reloaded,
            soft_limit_tokens=4500,
            keep_recent=12,
            ledger_path=ledger_file,
        )
        self.assertTrue(meta["compressed"])
        self.assertEqual(len(packed), 1 + 1 + 12)
        self.assertEqual(packed[0].seq, 1)
        self.assertEqual(packed[1].origin_harness, "canonical-compactor")
        self.assertIn(str(ledger_file), packed[1].user_text)
        self.assertIn("[interrupted]", packed[1].assistant_text)
        self.assertIn("src/f5.py", packed[1].assistant_text)
        self.assertEqual(packed[-1].seq, 24)

    def test_guardrail2_codex_auto_trust_and_claude_cwd_materialization(self) -> None:
        # Codex auto-trust worktree root
        codex_home = self.root / ".codex"
        wt_root = self.root / "worktrees"
        wt_root.mkdir()
        self.assertTrue(ensure_codex_trusted_root(codex_home, wt_root))
        # Idempotent second call
        self.assertFalse(ensure_codex_trusted_root(codex_home, wt_root))
        txt = (codex_home / "config.toml").read_text(encoding="utf-8")
        self.assertIn(str(wt_root.resolve()), txt)
        self.assertIn('trust_level = "trusted"', txt)

        # Claude materialize under new worktree cwd
        claude_home = self.root / ".claude"
        adapter = ClaudeAdapter("claude", {"claude_home": str(claude_home)})
        binding = HarnessBinding(session_id="11111111-2222-3333-4444-555555555555")
        turns = [
            CanonicalTurn(
                seq=1,
                turn_id="t1",
                origin_harness="agy",
                ts="2026-12-18T10:00:00Z",
                user_text="hello worktree",
                assistant_text="ready in worktree",
            )
        ]
        new_cwd = str(wt_root / "proj-a")
        mat = adapter.ensure_cwd_materialized(binding, new_cwd, turns)
        self.assertTrue(mat.is_file())
        self.assertIn(encode_claude_project_dir(new_cwd), str(mat))
        self.assertEqual(binding.synced_up_to_seq, 1)

    def test_inprocess_ledger_service_init_and_status(self) -> None:
        ws = self.root / "ws"
        ws.mkdir()
        hcfg = self.root / "harnesses.json"
        hcfg.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "default_harness": "agy",
                    "threads_file": str(self.root / "threads.json"),
                    "ledgers_dir": str(self.root / "ledgers"),
                    "locks_dir": str(self.root / "locks"),
                    "workspace_root": str(ws),
                    "profiles": {
                        "agy": {"driver": "agy", "binary": "agy", "data_dir": str(self.root / "agy_data")},
                        "codex": {"driver": "codex", "binary": "codex", "codex_home": str(self.root / ".codex")},
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        res_init = run_ledger_json_inprocess(
            ["init", "DemoInProc", "--harness", "agy", "--session-id", "conv-inproc-1", "--cwd", str(ws)],
            harness_config=hcfg,
        )
        self.assertEqual(res_init["thread"]["name"], "DemoInProc")
        res_status = run_ledger_json_inprocess(["status"], harness_config=hcfg)
        items = res_status.get("threads") or res_status.get("items") or []
        self.assertEqual(len(items), 1)

    def test_d3_token_estimator_and_custom_budget_resolution(self) -> None:
        self.assertGreater(estimate_text_tokens("你好世界，这是一个测试"), 5)
        db = RuntimeStateDB(self.root / "events.sqlite3")
        self.assertEqual(resolve_soft_limit_tokens(db, harness="codex", model="gpt-6"), 100_000)
        db.set_model_context_limit("codex", "gpt-*", soft_limit_tokens=72000)
        self.assertEqual(resolve_soft_limit_tokens(db, harness="codex", model="gpt-6"), 72000)


class Stage2ContextMinimapApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ledgers = self.root / "ledgers"
        self.ledgers.mkdir()
        self.ledger_file = self.ledgers / "DemoMinimap.jsonl"
        ledger = CanonicalLedger(self.ledger_file)
        ledger.append_turns(
            "agy",
            [
                {
                    "user_text": f"Question {i}: " + ("讨论架构与实验数据 " * 30),
                    "assistant_text": f"Answer {i}: " + ("详细方案与代码落地 " * 40),
                    "status": "interrupted" if i == 3 else "completed",
                }
                for i in range(1, 21)
            ],
        )
        self.threads_file = self.root / "threads.json"
        self.threads_file.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "threads": [
                        {
                            "name": "DemoMinimap",
                            "thread_type": "project",
                            "group": "CL",
                            "conversation_id": "conv-mm-1",
                            "cwd": str(self.root),
                            "active_harness": "codex",
                            "ledger_file": str(self.ledger_file),
                            "bindings": {"codex": {"session_id": "conv-mm-1"}},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.cfg = FlowForgeConfig(
            agy_data_dir=self.root / "agy_data",
            protocol_log_dir=self.root / "logs",
            runs_dir=self.root / "runs",
            plans_dir=self.root / "plans",
            threads_file=self.threads_file,
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        self.app = create_app(self.cfg)
        self.server = TestServer(self.app)
        await self.server.start_server()
        self.client = TestClient(self.server)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.close()
        self._tmp.cleanup()

    async def test_context_minimap_endpoint_reflects_custom_soft_limit(self) -> None:
        # With default 100k limit -> 20 turns uncompressed
        r1 = await self.client.get("/api/conversations/conv-mm-1/context-minimap?harness=codex")
        self.assertEqual(r1.status, 200)
        d1 = await r1.json()
        self.assertEqual(d1["turn_count"], 20)
        self.assertFalse(d1["compressed"])
        self.assertEqual(len(d1["segments"]), 20)
        self.assertEqual(d1["segments"][2]["status"], "interrupted")

        # Lower custom soft limit to 4000 tokens -> triggers Turn 1 + compressed middle + recent 12
        await self.client.put(
            "/api/context-limits",
            json={"harness": "codex", "model": "*", "soft_limit_tokens": 4000},
        )
        r2 = await self.client.get("/api/conversations/conv-mm-1/context-minimap?harness=codex")
        self.assertEqual(r2.status, 200)
        d2 = await r2.json()
        self.assertTrue(d2["compressed"])
        self.assertEqual(d2["segments"][0]["kind"], "turn")
        self.assertTrue(d2["segments"][0]["pinned_first"])
        self.assertEqual(d2["segments"][1]["kind"], "compressed")
        self.assertEqual(d2["segments"][1]["turn_count"], 7)
        self.assertEqual(len(d2["segments"]), 14)  # 1 + 1 + 12


if __name__ == "__main__":
    unittest.main()
