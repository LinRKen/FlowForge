"""Unit tests for the FlowForge-agy generic plugin layer and external agy-account-switch plugin."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from flowforge.agy.runner import AgyTurnResult
from flowforge.config import FlowForgeConfig, load_config
from flowforge.plugins import PluginHostAPI, PluginManager, set_active_plugin_manager
from flowforge.runners.base import run_harness_turn
from flowforge.web.server import create_app
from flowforge.web.threads import rebind_ra_agy_session

EXTERNAL_AGY_PLUGIN_DIR = Path("/home/lrk/FlowForge-agy-plugins/agy-account-switch")


def _fake_result(
    *,
    outcome: str = "completed",
    conversation_id: str | None = "conv-1",
    response_text: str = "ok",
    error: str | None = None,
    stderr_text: str = "",
) -> AgyTurnResult:
    return AgyTurnResult(
        invocation_id="inv-test",
        conversation_id=conversation_id,
        cwd="/tmp",
        command=("agy",),
        returncode=0 if outcome == "completed" else 1,
        result_status="SUCCESS" if outcome == "completed" else "ERROR",
        finished_reason="stop" if outcome == "completed" else "error",
        response_text=response_text,
        error=error,
        observed_step_indices=(),
        user_step_indices=(),
        tool_errors=(),
        permission_denied_detected=False,
        permission_denials=(),
        outcome=outcome,
        log_path=None,
        stderr_text=stderr_text,
        usage=None,
        duration_seconds=0.1,
        started_at="2026-12-14T12:00:00+08:00",
        completed_at="2026-12-14T12:00:01+08:00",
    )


class PluginSystemAndAgySwitchTests(unittest.TestCase):
    def tearDown(self) -> None:
        set_active_plugin_manager(None)

    def test_config_loads_plugins_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.yaml"
            cfg_path.write_text(
                f"plugins:\n  - {EXTERNAL_AGY_PLUGIN_DIR}\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.plugins, (EXTERNAL_AGY_PLUGIN_DIR.resolve(),))

    def test_rebind_ra_agy_session_updates_threads_json_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "threads.json"
            tf.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "updated_at": "2026-12-14T10:00:00+08:00",
                        "threads": [
                            {
                                "name": "VIS",
                                "conversation_id": "11111111-1111-1111-1111-111111111111",
                                "active_harness": "agy",
                                "bindings": {
                                    "agy": {
                                        "session_id": "11111111-1111-1111-1111-111111111111",
                                        "native_path": "/tmp/old.jsonl",
                                        "synced_up_to_seq": 5,
                                        "native_cursor": {"last_step_index": 20},
                                        "injected_keys": [],
                                        "pending_delta_from_seq": None,
                                    }
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = FlowForgeConfig(threads_file=tf)
            ok = rebind_ra_agy_session(cfg, "VIS", "22222222-2222-2222-2222-222222222222")
            self.assertTrue(ok)
            doc = json.loads(tf.read_text(encoding="utf-8"))
            t = doc["threads"][0]
            self.assertEqual(t["conversation_id"], "22222222-2222-2222-2222-222222222222")
            self.assertEqual(t["bindings"]["agy"]["session_id"], "22222222-2222-2222-2222-222222222222")
            self.assertEqual(t["bindings"]["agy"]["synced_up_to_seq"], 5)
            self.assertEqual(t["bindings"]["agy"]["native_cursor"], {})

    def test_agy_plugin_quota_suspend_concurrency_guard_and_cross_account_retry(self) -> None:
        if not EXTERNAL_AGY_PLUGIN_DIR.is_dir():
            self.skipTest("External agy-account-switch plugin directory not present")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ledger = root / "ledger.jsonl"
            ledger.write_text(
                json.dumps({"seq": 1, "role": "user", "text": "hello"}, ensure_ascii=False)
                + "\n"
                + json.dumps({"seq": 2, "role": "assistant", "text": "hi"}, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )
            cfg = FlowForgeConfig(
                runs_dir=root / "runtime" / "runs",
                plans_dir=root / "runtime" / "plans",
                protocol_log_dir=root / "logs",
                plugins=(EXTERNAL_AGY_PLUGIN_DIR,),
            )

            active_turns: list[dict[str, object]] = [{"scope": "chat", "harness": "agy", "label": "VIS", "pid": 1234}]
            resumed_payloads: list[dict[str, object]] = []
            host = PluginHostAPI(
                cfg,
                list_active_turns_fn=lambda: list(active_turns),
                resume_turn_fn=lambda payload: (resumed_payloads.append(payload) or {"ok": True}),
            )
            pm = PluginManager(cfg, host=host)
            set_active_plugin_manager(pm)
            plugin = pm.get("agy-account-switch")
            self.assertIsNotNone(plugin)
            assert plugin is not None

            # 1) Concurrency guard blocks switch while an AGY turn is active
            with self.assertRaisesRegex(RuntimeError, "正在执行的 AGY 会话"):
                plugin.start_switch_wizard()  # type: ignore[attr-defined]

            # 2) Quota exhaustion suspends turn into queue and allows one-click resume
            with mock.patch.object(
                plugin,
                "_query_official_status",
                return_value={
                    "signed_in": True,
                    "email": "acct-a@example.com",
                    "login_status_text": "Signed in as acct-a@example.com",
                    "groups": [],
                    "summary": {"gemini_5h_pct": 0.0, "gemini_weekly_pct": 50.0},
                    "usage_error": None,
                    "checked_at": "2026-12-14T12:00:00+08:00",
                },
            ):
                with mock.patch(
                    "flowforge.runners.agy_runner.run_agy_turn",
                    return_value=_fake_result(
                        outcome="failed",
                        conversation_id="11111111-1111-1111-1111-111111111111",
                        error="RESOURCE_EXHAUSTED: Five Hour Limit exceeded",
                    ),
                ):
                    res = run_harness_turn(
                        "agy",
                        "继续分析",
                        conversation_id="11111111-1111-1111-1111-111111111111",
                        cwd=root,
                        config=cfg,
                        turn_meta={"scope": "chat", "conv_id": "11111111-1111-1111-1111-111111111111", "thread_name": "chat-1"},
                    )
            self.assertEqual(res.outcome, "failed")
            suspended = plugin._load_suspended_turns()  # type: ignore[attr-defined]
            self.assertEqual(len(suspended), 1)
            self.assertEqual(suspended[0]["prompt"], "继续分析")

            resumed_resp = plugin.resume_suspended_turns()  # type: ignore[attr-defined]
            self.assertEqual(len(resumed_resp["resumed"]), 1)
            self.assertEqual(len(resumed_payloads), 1)
            self.assertEqual(len(plugin._load_suspended_turns()), 0)  # type: ignore[attr-defined]

            # 3) Cross-account session rejection: tries original conv_id on attempt 1,
            #    then transparently retries with force_ledger_replay=True & conv_id=None on attempt 2!
            calls: list[dict[str, object]] = []

            def _fake_run_agy_turn(prompt: str, **kwargs: object) -> AgyTurnResult:
                calls.append({"prompt": prompt, "conv_id": kwargs.get("conversation_id"), "replay": kwargs.get("force_ledger_replay")})
                if len(calls) == 1:
                    return _fake_result(
                        outcome="failed",
                        conversation_id="11111111-1111-1111-1111-111111111111",
                        error="Permission denied: conversation not found for current account",
                    )
                return _fake_result(
                    outcome="completed",
                    conversation_id="22222222-2222-2222-2222-222222222222",
                    response_text="recovered cleanly",
                )

            with mock.patch.object(
                plugin,
                "_query_official_status",
                return_value={
                    "signed_in": True,
                    "email": "acct-b@example.com",
                    "login_status_text": "Signed in as acct-b@example.com",
                    "groups": [],
                    "summary": {"gemini_5h_pct": 100.0, "gemini_weekly_pct": 100.0},
                    "usage_error": None,
                    "checked_at": "2026-12-14T12:05:00+08:00",
                },
            ):
                with mock.patch("flowforge.runners.agy_runner.run_agy_turn", side_effect=_fake_run_agy_turn):
                    retry_res = run_harness_turn(
                        "agy",
                        "接着刚才做",
                        conversation_id="11111111-1111-1111-1111-111111111111",
                        cwd=root,
                        config=cfg,
                        thread_entry={"name": "chat-1", "registry": "chat", "ledger_file": str(ledger)},
                        turn_meta={"scope": "chat", "conv_id": "11111111-1111-1111-1111-111111111111", "thread_name": "chat-1"},
                    )

            self.assertEqual(retry_res.outcome, "completed")
            self.assertEqual(retry_res.conversation_id, "22222222-2222-2222-2222-222222222222")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["conv_id"], "11111111-1111-1111-1111-111111111111")
            self.assertFalse(calls[0]["replay"])
            self.assertIsNone(calls[1]["conv_id"])
            self.assertTrue(calls[1]["replay"])

    def test_web_app_exposes_plugins_and_ui_asset_safely(self) -> None:
        if not EXTERNAL_AGY_PLUGIN_DIR.is_dir():
            self.skipTest("External agy-account-switch plugin directory not present")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = FlowForgeConfig(
                    runs_dir=root / "runtime" / "runs",
                    plans_dir=root / "runtime" / "plans",
                    protocol_log_dir=root / "logs",
                    plugins=(EXTERNAL_AGY_PLUGIN_DIR,),
                )
                app = create_app(cfg)
                async with TestClient(TestServer(app)) as client:
                    r = await client.get("/api/plugins")
                    self.assertEqual(r.status, 200)
                    data = await r.json()
                    self.assertEqual(len(data["plugins"]), 1)
                    self.assertEqual(data["plugins"][0]["id"], "agy-account-switch")
                    self.assertEqual(data["plugins"][0]["ui_url"], "/api/plugins/agy-account-switch/ui/ui.js")

                    r_ui = await client.get("/api/plugins/agy-account-switch/ui/ui.js")
                    self.assertEqual(r_ui.status, 200)
                    body = await r_ui.text()
                    self.assertIn("export async function mountPlugin", body)

                    r_bad = await client.get("/api/plugins/agy-account-switch/ui/../../etc/passwd")
                    self.assertIn(r_bad.status, (403, 404))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
