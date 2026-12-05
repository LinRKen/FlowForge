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


def _unit(uid: int, *, prompt=None, script=None, caption=None):
    return {
        "id": uid,
        "scope": "feat(web)" if prompt else "test(web)",
        "source_branch": "feat/web-ui",
        "target_branch": None,
        "caption": caption or f"unit {uid}",
        "prompt": prompt,
        "script": script,
        "note": None,
    }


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

        # Seed a TUI turn + FFa turn step in transcript.jsonl for conv-web-1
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

    async def _wait_for_status(self, run_id: str, targets: set[str], timeout: float = 5.0) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            resp = await self.client.get(f"/api/runs/{run_id}")
            data = await resp.json()
            if data["state"]["status"] in targets and not data["is_active"]:
                return data
            await asyncio.sleep(0.05)
        raise AssertionError(f"Run {run_id} did not reach {targets}")

    async def test_static_meta_templates_and_plans_crud(self) -> None:
        r_idx = await self.client.get("/")
        self.assertEqual(r_idx.status, 200)
        self.assertIn("FlowForge-agy", await r_idx.text())

        r_js = await self.client.get("/static/app.js")
        self.assertEqual(r_js.status, 200)

        r_meta = await self.client.get("/api/meta")
        self.assertEqual(r_meta.status, 200)
        meta = await r_meta.json()
        self.assertEqual(meta["plans_dir"], str(self.cfg.plans_dir))

        r_tpls = await self.client.get("/api/templates")
        tpls = await r_tpls.json()
        self.assertIn("commit_feat", [t["name"] for t in tpls["items"]])

        r_ren = await self.client.get("/api/templates/commit_feat/render")
        self.assertEqual(r_ren.status, 200)
        self.assertIn("feat(", (await r_ren.json())["text"])

        # Validate invalid & valid plans
        bad = await self.client.post("/api/plans/validate", json={"raw": {"units": []}})
        self.assertFalse((await bad.json())["valid"])

        plan_raw = {"units": [_unit(1, prompt="hello"), _unit(2, script="echo hi")]}
        good = await self.client.post("/api/plans/validate", json={"raw": plan_raw})
        self.assertTrue((await good.json())["valid"])

        # Save & load builtin
        saved = await self.client.post("/api/plans/save", json={"name": "demo", "raw": plan_raw})
        self.assertEqual(saved.status, 200)
        listed = await (await self.client.get("/api/plans")).json()
        self.assertEqual([i["name"] for i in listed["items"]], ["demo.json"])
        loaded = await (await self.client.get("/api/plans/load?name=demo.json")).json()
        self.assertEqual(loaded["raw"], plan_raw)

        # Save & load absolute path
        ext_path = self.root / "external_plan.json"
        saved_ext = await self.client.post("/api/plans/save", json={"path": str(ext_path), "raw": plan_raw})
        self.assertEqual(saved_ext.status, 200)
        loaded_ext = await (await self.client.get(f"/api/plans/load?path={ext_path}")).json()
        self.assertEqual(loaded_ext["raw"], plan_raw)

        deleted = await self.client.delete("/api/plans/demo.json")
        self.assertEqual(deleted.status, 200)

    async def test_start_sse_inspect_turns_edit_trailing_plan_and_resume(self) -> None:
        source_plan = {
            "units": [
                _unit(1, prompt="first prompt"),
                _unit(2, script="echo original > out.txt"),
            ]
        }
        await self.client.post("/api/plans/save", json={"name": "flow.json", "raw": source_plan})

        start_resp = await self.client.post(
            "/api/runs/start",
            json={
                "plan_name": "flow.json",
                "project_root": str(self.proj),
                "conversation_id": "conv-web-1",
                "pause_after": [1],
                "run_id": "web-run-1",
            },
        )
        self.assertEqual(start_resp.status, 200)

        # Read SSE frames until pause arrives
        sse_events = []
        async with self.client.get("/api/runs/web-run-1/stream") as sse_resp:
            self.assertEqual(sse_resp.status, 200)
            while True:
                line = await asyncio.wait_for(sse_resp.content.readline(), timeout=3.0)
                if not line:
                    break
                text = line.decode("utf-8").strip()
                if text.startswith("data:"):
                    ev = json.loads(text[5:].strip())
                    sse_events.append(ev)
                    if ev.get("type") in {"pause", "worker_done"} or (
                        ev.get("type") == "snapshot" and ev.get("state", {}).get("status") == "paused"
                    ):
                        break

        detail = await self._wait_for_status("web-run-1", {"paused"})
        self.assertEqual(detail["locked_count"], 1)

        insp = await (await self.client.get("/api/runs/web-run-1/inspect")).json()
        self.assertEqual(insp["unit"]["id"], 1)
        self.assertEqual(insp["received"]["response_text"], "OK:first prompt")

        turns = await (await self.client.get("/api/runs/web-run-1/turns")).json()
        self.assertEqual([t["source"] for t in turns["items"]], ["tui", "flowforge"])

        # Attempting to modify locked unit 1 must return 409
        bad_edit = {
            "units": [
                _unit(1, prompt="TAMPERED"),
                _unit(2, script="echo modified > out.txt"),
            ]
        }
        r_bad = await self.client.put("/api/runs/web-run-1/plan", json={"raw": bad_edit})
        self.assertEqual(r_bad.status, 409)

        # Editing unexecuted unit 2 & appending unit 3 succeeds without touching source flow.json
        good_edit = {
            "units": [
                _unit(1, prompt="first prompt"),
                _unit(2, script="echo edited_step2 > out.txt"),
                _unit(3, script="echo added_step3 >> out.txt"),
            ]
        }
        r_ok = await self.client.put(
            "/api/runs/web-run-1/plan",
            json={"raw": good_edit, "breakpoints": []},
        )
        self.assertEqual(r_ok.status, 200)

        # Source plan remains untouched
        src_after = await (await self.client.get("/api/plans/load?name=flow.json")).json()
        self.assertEqual(src_after["raw"], source_plan)

        # Resume next completes edited units
        res_resp = await self.client.post("/api/runs/web-run-1/resume", json={"action": "next"})
        self.assertEqual(res_resp.status, 200)
        final_detail = await self._wait_for_status("web-run-1", {"completed"})
        self.assertEqual(final_detail["state"]["last_unit_id"], 3)
        self.assertEqual(
            (self.proj / "out.txt").read_text(encoding="utf-8").splitlines(),
            ["edited_step2", "added_step3"],
        )
        self.assertTrue(any(e["event"] == "plan_edited" for e in final_detail["events"]))

    async def test_interrupt_sends_real_sigint_and_enforces_confirm_state(self) -> None:
        slow_plan = {
            "units": [
                _unit(1, prompt="SLOW_INT"),
                _unit(2, script="echo after_int > recovered.txt"),
            ]
        }
        await self.client.post("/api/plans/save", json={"name": "slow.json", "raw": slow_plan})
        start_resp = await self.client.post(
            "/api/runs/start",
            json={
                "plan_name": "slow.json",
                "project_root": str(self.proj),
                "conversation_id": "conv-web-int",
                "run_id": "web-run-int",
            },
        )
        self.assertEqual(start_resp.status, 200)

        # Wait briefly so fake_agy starts running, then interrupt via API
        await asyncio.sleep(0.25)
        int_resp = await self.client.post("/api/runs/web-run-int/interrupt")
        self.assertEqual(int_resp.status, 200)
        self.assertTrue((await int_resp.json())["signal_sent"])

        stopped = await self._wait_for_status("web-run-int", {"interrupted"})
        self.assertTrue(stopped["state"]["needs_state_confirmation"])

        # Resume without confirm_state must fail with 400
        no_conf = await self.client.post(
            "/api/runs/web-run-int/resume",
            json={"action": "next", "confirm_state": False},
        )
        self.assertEqual(no_conf.status, 400)

        # Resume with confirm_state=True skips interrupted unit 1 and runs unit 2
        with_conf = await self.client.post(
            "/api/runs/web-run-int/resume",
            json={"action": "next", "confirm_state": True},
        )
        self.assertEqual(with_conf.status, 200)
        done = await self._wait_for_status("web-run-int", {"completed"})
        self.assertEqual(done["state"]["status"], "completed")
        self.assertEqual((self.proj / "recovered.txt").read_text(encoding="utf-8").strip(), "after_int")
