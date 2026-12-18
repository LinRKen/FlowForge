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

from flowforge.config import FlowForgeConfig
from flowforge.web.server import create_app


def _write_fake_agy(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, signal, sys, time\n"
        "args = sys.argv[1:]\n"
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
        "    for _ in range(50):\n"
        "        if interrupted:\n"
        "            print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'ERROR', 'error': 'interrupted', 'finished_reason': 'interrupted'}}), flush=True)\n"
        "            sys.exit(1)\n"
        "        time.sleep(0.05)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv, 'step_index': 3, 'step_type': 'agent_response', 'state': 'DONE', 'text_delta': 'OK:' + prompt}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'OK:' + prompt}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class WebApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.proj = self.root / "proj"
        self.proj.mkdir()
        self.data_dir = self.root / "agy_data"
        self.fake_agy = _write_fake_agy(self.root / "fake_agy.py")

        tp = self.data_dir / "brain" / "conv-web-1" / ".system_generated" / "logs" / "transcript.jsonl"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(
            "\n".join(
                [
                    json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\nTUI init\n</USER_REQUEST>"}),
                    json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Ready"}),
                    json.dumps({"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\nfirst prompt\n</USER_REQUEST>"}),
                    json.dumps({"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "OK:first prompt"}),
                ]
            ) + "\n",
            encoding="utf-8",
        )

        self.cfg = FlowForgeConfig(
            agy_executable=str(self.fake_agy),
            agy_data_dir=self.data_dir,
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
        self._tmp.cleanup()

    async def test_static_meta_templates_and_context_limits(self) -> None:
        r_idx = await self.client.get("/")
        self.assertEqual(r_idx.status, 200)
        html = await r_idx.text()
        self.assertIn("FlowForge", html)
        self.assertNotIn("tab-studio", html)
        self.assertNotIn("tab-monitor", html)

        r_js = await self.client.get("/static/app.js")
        self.assertEqual(r_js.status, 200)

        r_meta = await self.client.get("/api/meta")
        self.assertEqual(r_meta.status, 200)
        meta = await r_meta.json()
        self.assertIn("state_db_path", meta)

        # Removed Plan Studio / Run Monitor routes return 404
        self.assertEqual((await self.client.get("/api/plans")).status, 404)
        self.assertEqual((await self.client.get("/api/runs")).status, 404)
        self.assertEqual((await self.client.get("/api/templates")).status, 404)

        # D3 custom context limits CRUD
        r_put = await self.client.put(
            "/api/context-limits",
            json={"harness": "codex", "model_pattern": "gpt-*", "soft_limit_tokens": 90000},
        )
        self.assertEqual(r_put.status, 200)
        items = (await r_put.json())["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["soft_limit_tokens"], 90000)

        r_del = await self.client.delete("/api/context-limits?harness=codex&model_pattern=gpt-*")
        self.assertEqual(r_del.status, 200)
        self.assertEqual((await r_del.json())["items"], [])

    async def test_chat_interrupt_returns_signal_and_records_outcome(self) -> None:
        async with self.client.get("/api/conversations/conv-web-1/stream") as sse_resp:
            start_resp = await self.client.post(
                "/api/conversations/conv-web-1/chat",
                json={"prompt": "SLOW_INT test", "cwd": str(self.proj)},
            )
            self.assertEqual(start_resp.status, 200)

            events = []
            interrupted = False
            while len(events) < 30:
                line = await asyncio.wait_for(sse_resp.content.readline(), timeout=5.0)
                if not line:
                    break
                txt = line.decode("utf-8").strip()
                if txt.startswith("data:"):
                    ev = json.loads(txt[5:].strip())
                    events.append(ev)
                    if ev.get("type") == "stream_event" and not interrupted:
                        int_resp = await self.client.post("/api/conversations/conv-web-1/interrupt", json={})
                        self.assertEqual(int_resp.status, 200)
                        data = await int_resp.json()
                        self.assertTrue(data["signal_sent"])
                        interrupted = True
                    if ev.get("type") == "worker_done":
                        break

        self.assertTrue(any(e.get("type") == "interrupt_sent" for e in events))
        self.assertTrue(any(e.get("type") == "chat_end" and e.get("outcome") != "completed" for e in events))


if __name__ == "__main__":
    unittest.main()
