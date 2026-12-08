from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig, load_config
from flowforge.ra_bridge import (
    build_pending_agy_prompt,
    collect_r1_instructions_for_cwd,
    list_models_for_harness,
    load_canonical_turns_as_ffa,
)
from flowforge.runners import run_harness_turn
from flowforge.web.server import create_app
from flowforge.web.threads import load_threads_registry, resolve_thread_entry


def _write_fake_codex(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "args = sys.argv[1:]\n"
        "prompt = args[-1]\n"
        "if 'HOLD_OPEN' in prompt:\n"
        "    time.sleep(2.5)\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': args[-2]}), flush=True)\n"
        "print(json.dumps({'type': 'item.started', 'item': {'type': 'command_execution', 'id': 'cmd1'}}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'command_execution', 'id': 'cmd1'}}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'id': 'm1', 'text': 'CODEX_OK:' + prompt + '|ARGS=' + ' '.join(args[:-2])}}), flush=True)\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 12, 'output_tokens': 4}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _write_fake_agy(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1]\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 1, 'step_type': 'agent_response', 'state': 'DONE', 'text_delta': prompt}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'AGY_GOT:' + prompt}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _write_fake_ra_thread(path: Path, threads_file: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "tf = Path(" + repr(str(threads_file)) + ")\n"
        "if '--json' in args: args.remove('--json')\n"
        "if '--config' in args:\n"
        "    idx = args.index('--config'); del args[idx:idx+2]\n"
        "cmd = args[0]\n"
        "data = json.loads(tf.read_text(encoding='utf-8'))\n"
        "if cmd == 'switch':\n"
        "    name, target = args[1], args[2]\n"
        "    entry = next(t for t in data['threads'] if t['name'] == name)\n"
        "    entry['active_harness'] = target\n"
        "    b = entry['bindings'].setdefault(target, {'session_id': f'{target}-sid-1', 'synced_up_to_seq': 1, 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': 2 if target == 'agy' else None})\n"
        "    if target == 'agy' and '--eager' not in args:\n"
        "        b['pending_delta_from_seq'] = 1\n"
        "    entry['conversation_id'] = b['session_id']\n"
        "    tf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'action': 'switch', 'active_harness': target, 'session_id': b['session_id']}))\n"
        "elif cmd == 'sync':\n"
        "    print(json.dumps({'ok': True, 'action': 'sync', 'ledger_seq': 1}))\n"
        "elif cmd == 'open':\n"
        "    name, target = args[1], args[2]\n"
        "    print(json.dumps({'ok': True, 'action': 'open_dry_run', 'open_command': f'ra-thread open {name} {target}', 'native_tui_command': f'native {target}'}))\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class MultiHarnessWorkbenchTests(unittest.TestCase):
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

        self.admin_dir = self.root / "admin"
        (self.admin_dir / ".git").mkdir(parents=True)
        (self.admin_dir / ".agents" / "rules").mkdir(parents=True)
        (self.admin_dir / ".agents" / "rules" / "admin-rule.md").write_text(
            "---\ntrigger: always_on\n---\n\nAdmin strict guard.\n",
            encoding="utf-8",
        )

        self.codex_home = self.root / "codex_home"
        self.codex_home.mkdir()
        (self.codex_home / "config.toml").write_text('model = "yundu/gpt-6.2-sol"\n', encoding="utf-8")
        (self.codex_home / "opencodex-catalog.json").write_text(
            json.dumps({"models": [{"slug": "yundu/gpt-6.2-sol", "display_name": "GPT 6.2 Sol"}, {"slug": "yundu/gpt-6.2-astra", "display_name": "GPT 6.2 Astra"}]}),
            encoding="utf-8",
        )

        self.fake_codex = _write_fake_codex(self.root / "fake_codex")
        self.fake_agy = _write_fake_agy(self.root / "fake_agy")
        self.threads_file = self.admin_dir / "threads.json"
        self.ledger_file = self.root / "ledgers" / "EXP__Sandbox-Demo.jsonl"
        self.ledger_file.parent.mkdir(parents=True)
        self.ledger_file.write_text(
            json.dumps({
                "seq": 1,
                "turn_id": "t1",
                "origin_harness": "codex",
                "ts": "2026-12-08T12:00:00Z",
                "user_text": "记住暗语 FFA-WEB-518",
                "assistant_text": "已记住 FFA-WEB-518",
                "tool_summary": "run_command",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self.threads_file.write_text(
            json.dumps({
                "schema_version": 2,
                "updated_at": "2026-12-08T12:00:00+08:00",
                "threads": [{
                    "name": "Sandbox-Demo",
                    "thread_type": "project",
                    "group": "EXP",
                    "conversation_id": "codex-sid-1",
                    "cwd": str(self.proj_cwd),
                    "plans_md": None,
                    "plans_js": None,
                    "created_at": "2026-12-08T12:00:00+08:00",
                    "active_harness": "codex",
                    "ledger_file": str(self.ledger_file),
                    "bindings": {
                        "agy": {"session_id": "agy-sid-1", "synced_up_to_seq": 0, "native_cursor": {}, "injected_keys": [], "pending_delta_from_seq": 1},
                        "codex": {"session_id": "codex-sid-1", "synced_up_to_seq": 1, "native_cursor": {}, "injected_keys": [], "pending_delta_from_seq": None},
                    },
                }],
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        self.harnesses_file = self.admin_dir / "harnesses.json"
        self.harnesses_file.write_text(
            json.dumps({
                "workspace_root": str(self.ws),
                "ledgers_dir": str(self.ledger_file.parent),
                "threads_file": str(self.threads_file),
                "default_harness": "agy",
                "profiles": {
                    "agy": {"driver": "agy", "binary": str(self.fake_agy)},
                    "codex": {"driver": "codex", "binary": str(self.fake_codex), "codex_home": str(self.codex_home)},
                    "deepseek": {"driver": "deepseek_dsh", "binary": "nonexistent-dsh"},
                },
            }),
            encoding="utf-8",
        )
        self.fake_ra = _write_fake_ra_thread(self.root / "ra-thread", self.threads_file)

        self.cfg_yaml = self.root / "config.yaml"
        self.cfg_yaml.write_text(
            f"agy:\n  executable: {self.fake_agy}\n  data_dir: {self.root / 'agy_data'}\n"
            f"paths:\n  threads_file: {self.threads_file}\n  runs: {self.root / 'runs'}\n  plans: {self.root / 'plans'}\n  protocol_logs: {self.root / 'logs'}\n"
            f"ra:\n  harness_config: {self.harnesses_file}\n  thread_bin: {self.fake_ra}\n",
            encoding="utf-8",
        )
        self.cfg = load_config(self.cfg_yaml)
        self._old_codex_home = os.environ.pop("CODEX_HOME", None)

    def tearDown(self) -> None:
        if self._old_codex_home is not None:
            os.environ["CODEX_HOME"] = self._old_codex_home
        self.tmp.cleanup()

    def test_config_threads_and_r1_per_cwd(self) -> None:
        self.assertEqual(self.cfg.ra_harness_config, self.harnesses_file.resolve())
        self.assertEqual(self.cfg.ra_thread_bin, self.fake_ra.resolve())

        reg = load_threads_registry(self.threads_file)
        self.assertEqual(reg["schema_version"], 2)
        self.assertEqual(reg["threads"][0]["active_harness"], "codex")
        # Resolve by name, primary conv_id, and secondary binding session_id
        self.assertEqual(resolve_thread_entry(self.threads_file, "Sandbox-Demo")["name"], "Sandbox-Demo")
        self.assertEqual(resolve_thread_entry(self.threads_file, "codex-sid-1")["name"], "Sandbox-Demo")
        self.assertEqual(resolve_thread_entry(self.threads_file, "agy-sid-1")["name"], "Sandbox-Demo")

        self.assertIn("Never touch GPU 0.", collect_r1_instructions_for_cwd(self.cfg, self.proj_cwd))
        self.assertIn("Admin strict guard.", collect_r1_instructions_for_cwd(self.cfg, self.admin_dir))

    def test_codex_models_canonical_turns_and_runners(self) -> None:
        mres = list_models_for_harness(self.cfg, "codex")
        self.assertEqual([m["slug"] for m in mres["items"]], ["yundu/gpt-6.2-sol", "yundu/gpt-6.2-astra"])
        self.assertEqual(mres["supported_efforts"], ["low", "medium", "high", "xhigh"])

        ffa_turns = load_canonical_turns_as_ffa(self.ledger_file, "codex-sid-1")
        self.assertEqual(len(ffa_turns), 1)
        self.assertEqual(ffa_turns[0]["source"], "codex")
        self.assertEqual(ffa_turns[0]["outputs"][0]["step_type"], "PLANNER_RESPONSE")

        # Codex runner emits SSE events & injects R1 + image + plan mode
        img = self.root / "shot.png"
        img.write_bytes(b"\x89PNG\r\n")
        events: list[dict] = []
        res_cx = run_harness_turn(
            "codex",
            "检查项目",
            conversation_id="codex-sid-1",
            cwd=self.proj_cwd,
            config=self.cfg,
            mode="plan",
            model="yundu/gpt-6.2-sol",
            effort="low",
            images=[str(img)],
            on_event=events.append,
        )
        self.assertEqual(res_cx.outcome, "completed")
        self.assertIn("Never touch GPU 0.", res_cx.response_text)
        self.assertIn("read-only", res_cx.response_text)
        self.assertIn(str(img), res_cx.response_text)
        self.assertTrue(any(e.get("event") == "step_update" and e["step_update"]["step_type"] == "tool" for e in events))
        self.assertTrue(any(e.get("event") == "step_update" and e["step_update"]["step_type"] == "agent_response" for e in events))

        # AGY runner prepends lazy <synced-history-delta> when pending_delta_from_seq is set
        entry = resolve_thread_entry(self.threads_file, "Sandbox-Demo")
        lazy_prompt = build_pending_agy_prompt(self.ledger_file, 1, "问暗语")
        self.assertIn("<synced-history-delta>", lazy_prompt)
        self.assertIn("FFA-WEB-518", lazy_prompt)
        res_ag = run_harness_turn(
            "agy",
            "问暗语",
            conversation_id="agy-sid-1",
            cwd=self.proj_cwd,
            config=self.cfg,
            thread_entry=entry,
        )
        self.assertEqual(res_ag.outcome, "completed")
        self.assertIn("<synced-history-delta>", res_ag.response_text)
        self.assertIn("FFA-WEB-518", res_ag.response_text)

    def test_web_api_switch_turns_models_and_busy_guard(self) -> None:
        async def _run() -> None:
            app = create_app(self.cfg)
            async with TestClient(TestServer(app)) as client:
                # 1. Meta & Codex models
                rm = await client.get("/api/meta")
                meta = await rm.json()
                self.assertTrue(meta["ra"]["enabled"])
                self.assertIn("codex", meta["ra"]["harnesses"])

                rmod = await client.get("/api/harnesses/models?harness=codex")
                mods = await rmod.json()
                self.assertEqual(mods["default_model"], "yundu/gpt-6.2-sol")

                # 2. Turns come from canonical.jsonl
                rturns = await client.get("/api/conversations/codex-sid-1/turns")
                turns_data = await rturns.json()
                self.assertEqual(turns_data["source"], "canonical_ledger")
                self.assertEqual(turns_data["items"][0]["origin_harness"], "codex")

                # 3. /compact blocked on codex
                rcmp = await client.post("/api/conversations/codex-sid-1/compact", json={})
                self.assertEqual(rcmp.status, 400)

                # 4. /tui-cmd read-only
                rtui = await client.get("/api/conversations/codex-sid-1/tui-cmd")
                self.assertEqual(rtui.status, 200)
                self.assertIn("ra-thread open Sandbox-Demo codex", (await rtui.json())["command"])

                # 5. Switch codex -> agy (lazy)
                rsw = await client.post("/api/threads/Sandbox-Demo/switch", json={"target": "agy", "eager": False})
                self.assertEqual(rsw.status, 200)
                sw_json = await rsw.json()
                self.assertEqual(sw_json["thread"]["active_harness"], "agy")
                self.assertEqual(sw_json["thread"]["conversation_id"], "agy-sid-1")
                self.assertEqual(sw_json["thread"]["pending_delta_from_seq"], 1)

                # 6. Busy guard (409 when switching while chat is running)
                rsw_cx = await client.post("/api/threads/Sandbox-Demo/switch", json={"target": "codex"})
                self.assertEqual(rsw_cx.status, 200)
                await client.post("/api/conversations/codex-sid-1/chat", json={"prompt": "HOLD_OPEN"})
                await asyncio.sleep(0.1)
                r_busy = await client.post("/api/threads/Sandbox-Demo/switch", json={"target": "agy"})
                self.assertEqual(r_busy.status, 409)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
