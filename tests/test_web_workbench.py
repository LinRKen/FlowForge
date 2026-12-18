from __future__ import annotations

import asyncio
import base64
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig, load_config
from flowforge.web.server import create_app
from flowforge.web.threads import discover_slash_commands, load_threads_registry


def _write_fake_agy(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, signal, sys, time\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['conversations', 'compact']:\n"
        "    print(f'Compacted conversation {args[2]} (500 KB -> 120 KB)')\n"
        "    sys.exit(0)\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1]\n"
        "interrupted = False\n"
        "def _on_sig(_s, _f):\n"
        "    global interrupted\n"
        "    interrupted = True\n"
        "signal.signal(signal.SIGINT, _on_sig)\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 2, 'step_type': 'user_input', 'state': 'DONE'}}), flush=True)\n"
        "if 'SLOW_INT' in prompt:\n"
        "    for _ in range(80):\n"
        "        if interrupted:\n"
        "            print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'ERROR', 'error': 'interrupted', 'finished_reason': 'interrupted'}}), flush=True)\n"
        "            sys.exit(1)\n"
        "        time.sleep(0.05)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 3, 'step_type': 'agent_response', 'state': 'ACTIVE', 'text_delta': 'Hello '}}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 3, 'step_type': 'agent_response', 'state': 'DONE', 'text_delta': prompt}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'Hello ' + prompt}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class WebWorkbenchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        # Simulated git repo with hierarchical .agents/skills
        self.repo = self.root / "repo"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / ".agents" / "skills" / "state-handoff").mkdir(parents=True)
        (self.repo / ".agents" / "skills" / "state-handoff" / "SKILL.md").write_text(
            "---\nname: state-handoff\ndescription: 根级状态交接技能\n---\n",
            encoding="utf-8",
        )
        self.proj = self.repo / "projects" / "CL" / "DemoProj"
        (self.proj / ".agents" / "skills" / "local-only").mkdir(parents=True)
        (self.proj / ".agents" / "skills" / "local-only" / "SKILL.md").write_text(
            "---\nname: local-only\ndescription: 子项目专用技能\n---\n",
            encoding="utf-8",
        )
        (self.proj / ".agents" / "skills" / "state-handoff").mkdir(parents=True)
        (self.proj / ".agents" / "skills" / "state-handoff" / "SKILL.md").write_text(
            "---\nname: state-handoff\ndescription: 子项目覆盖版本\n---\n",
            encoding="utf-8",
        )

        self.data_dir = self.root / "agy_data"
        self.fake_agy = _write_fake_agy(self.root / "fake_agy.py")

        tp = self.data_dir / "brain" / "conv-wb-1" / ".system_generated" / "logs" / "transcript.jsonl"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(
            "\n".join(
                [
                    json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\ninit\n</USER_REQUEST>"}),
                    json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Ready"}),
                ]
            ) + "\n",
            encoding="utf-8",
        )

        self.threads_file = self.root / "threads.json"
        self.threads_file.write_text(
            json.dumps(
                {
                    "updated_at": "2026-12-05T10:30:00+08:00",
                    "threads": [
                        {
                            "name": "DemoProj",
                            "thread_type": "project",
                            "group": "CL",
                            "conversation_id": "conv-wb-1",
                            "cwd": str(self.proj),
                            "plans_md": str(self.proj / "PLANS.md"),
                            "plans_js": None,
                            "created_at": "2026-12-05T10:00:00+08:00",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        self.cfg = FlowForgeConfig(
            agy_executable=str(self.fake_agy),
            agy_data_dir=self.data_dir,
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

    def test_config_threads_file_and_slash_discovery(self) -> None:
        cfg_file = self.root / "cfg.yaml"
        cfg_file.write_text(
            f"paths:\n  threads_file: {self.threads_file}\n",
            encoding="utf-8",
        )
        loaded = load_config(cfg_file)
        self.assertEqual(loaded.threads_file, self.threads_file)

        reg = load_threads_registry(self.threads_file)
        self.assertTrue(reg["exists"])
        self.assertEqual(len(reg["threads"]), 1)
        self.assertEqual(reg["threads"][0]["name"], "DemoProj")

        cmds = discover_slash_commands(self.proj)
        by_cmd = {c["command"]: c for c in cmds}
        self.assertIn("/help", by_cmd)
        self.assertIn("/compact", by_cmd)
        self.assertIn("/plan", by_cmd)
        self.assertEqual(by_cmd["/local-only"]["category"], "skill")
        # Closest-dir-wins deduplication
        self.assertEqual(by_cmd["/state-handoff"]["description"], "子项目覆盖版本")

    async def test_threads_turns_slash_api_and_chat_sse_stream(self) -> None:
        r_threads = await self.client.get("/api/threads")
        self.assertEqual(r_threads.status, 200)
        td = await r_threads.json()
        self.assertEqual(len(td["threads"]), 1)
        self.assertFalse(td["threads"][0]["runtime"]["active"])

        r_turns = await self.client.get("/api/conversations/conv-wb-1/turns")
        self.assertEqual(r_turns.status, 200)
        self.assertEqual(len((await r_turns.json())["items"]), 1)

        # Empty/new conversation returns empty items cleanly without error
        r_empty = await self.client.get("/api/conversations/conv-brand-new/turns")
        self.assertEqual(r_empty.status, 200)
        empty_data = await r_empty.json()
        self.assertEqual(empty_data["items"], [])
        self.assertIsNone(empty_data["error"])

        r_slash = await self.client.get("/api/conversations/conv-wb-1/slash-commands")
        self.assertEqual(r_slash.status, 200)
        slash_items = (await r_slash.json())["items"]
        self.assertTrue(any(i["command"] == "/state-handoff" for i in slash_items))

        # Subscribe SSE on conv-wb-1 then send a chat prompt
        received = []
        async with self.client.get("/api/conversations/conv-wb-1/stream") as sse_resp:
            self.assertEqual(sse_resp.status, 200)
            chat_resp = await self.client.post(
                "/api/conversations/conv-wb-1/chat",
                json={"prompt": "world", "overrides": {"mode": "plan"}},
            )
            self.assertEqual(chat_resp.status, 200)

            while len(received) < 20:
                line = await asyncio.wait_for(sse_resp.content.readline(), timeout=4.0)
                if not line:
                    break
                txt = line.decode("utf-8").strip()
                if txt.startswith("data:"):
                    ev = json.loads(txt[5:].strip())
                    received.append(ev)
                    if ev.get("type") == "worker_done":
                        break

        types = [e.get("type") for e in received]
        self.assertIn("snapshot", types)
        self.assertIn("replay_done", types)
        self.assertIn("chat_start", types)
        self.assertIn("chat_end", types)
        self.assertTrue(
            any(
                e.get("type") == "stream_event"
                and e.get("payload", {}).get("step_update", {}).get("text_delta") == "Hello "
                for e in received
            )
        )
        end_ev = [e for e in received if e.get("type") == "chat_end"][0]
        self.assertEqual(end_ev["outcome"], "completed")
        self.assertTrue(end_ev["response_text"].startswith("Hello "))
        self.assertIn("<ffa-ui-protocol>", end_ev["response_text"])
        self.assertTrue(end_ev["response_text"].endswith("world"))

        # Compact while idle succeeds
        r_cmp = await self.client.post("/api/conversations/conv-wb-1/compact", json={})
        self.assertEqual(r_cmp.status, 200)
        cmp_data = await r_cmp.json()
        self.assertTrue(cmp_data["ok"])
        self.assertIn("Compacted conversation conv-wb-1", cmp_data["stdout"])

    async def test_live_plan_run_mirrors_to_conversation_stream_and_mutex_blocks_chat(self) -> None:
        plan_raw = {
            "units": [
                {
                    "id": 1,
                    "scope": "feat(wb)",
                    "source_branch": None,
                    "target_branch": None,
                    "caption": "mirror check",
                    "prompt": "SLOW_INT mirrored unit",
                    "script": None,
                    "note": None,
                }
            ]
        }
        await self.client.post("/api/plans/save", json={"name": "mirror.json", "raw": plan_raw})

        async with self.client.get("/api/conversations/conv-wb-1/stream") as sse_resp:
            start_resp = await self.client.post(
                "/api/runs/start",
                json={
                    "plan_name": "mirror.json",
                    "project_root": str(self.proj),
                    "conversation_id": "conv-wb-1",
                    "run_id": "run-mirror-1",
                },
            )
            self.assertEqual(start_resp.status, 200)

            # While plan run is active, chat & compact MUST return 409 conflict
            r_chat_busy = await self.client.post(
                "/api/conversations/conv-wb-1/chat",
                json={"prompt": "should conflict"},
            )
            self.assertEqual(r_chat_busy.status, 409)

            r_cmp_busy = await self.client.post("/api/conversations/conv-wb-1/compact", json={})
            self.assertEqual(r_cmp_busy.status, 409)

            # Wait briefly for unit_start & subprocess spawn, then interrupt via conversation endpoint
            events = []
            interrupted_sent = False
            while len(events) < 30:
                line = await asyncio.wait_for(sse_resp.content.readline(), timeout=5.0)
                if not line:
                    break
                txt = line.decode("utf-8").strip()
                if txt.startswith("data:"):
                    ev = json.loads(txt[5:].strip())
                    events.append(ev)
                    if ev.get("type") == "stream_event" and not interrupted_sent:
                        r_int = await self.client.post("/api/conversations/conv-wb-1/interrupt", json={})
                        self.assertEqual(r_int.status, 200)
                        self.assertTrue((await r_int.json())["signal_sent"])
                        interrupted_sent = True
                    if ev.get("type") == "worker_done":
                        break

        unit_starts = [e for e in events if e.get("type") == "unit_start"]
        self.assertTrue(unit_starts)
        self.assertEqual(unit_starts[0].get("prompt"), "SLOW_INT mirrored unit")
        self.assertTrue(any(e.get("type") == "interrupt_sent" for e in events))
        self.assertTrue(
            any(e.get("type") == "unit_end" and e.get("outcome") == "interrupted_or_unknown" for e in events)
        )

    async def test_image_upload_and_media_allowlist(self) -> None:
        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        form = aiohttp.FormData()
        form.add_field("file", tiny_png, filename="shot.png", content_type="image/png")
        r_up = await self.client.post("/api/conversations/conv-wb-1/uploads", data=form)
        self.assertEqual(r_up.status, 200)
        up = await r_up.json()
        saved_path = Path(up["path"])
        self.assertTrue(saved_path.is_file())
        self.assertIn("uploads/conv-wb-1/", str(saved_path))
        self.assertEqual(up["size"], len(tiny_png))

        r_get = await self.client.get(up["url"])
        self.assertEqual(r_get.status, 200)
        self.assertEqual(r_get.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(await r_get.read(), tiny_png)

        bad_form = aiohttp.FormData()
        bad_form.add_field("file", b"not an image", filename="note.txt", content_type="text/plain")
        r_bad_up = await self.client.post("/api/conversations/conv-wb-1/uploads", data=bad_form)
        self.assertEqual(r_bad_up.status, 400)

        r_passwd = await self.client.get("/api/media", params={"path": "/etc/passwd"})
        self.assertEqual(r_passwd.status, 403)

        outside_png = Path("/tmp/ffa-outside-allowlist-test.png")
        r_outside = await self.client.get("/api/media", params={"path": str(outside_png)})
        self.assertEqual(r_outside.status, 403)


if __name__ == "__main__":
    unittest.main()
