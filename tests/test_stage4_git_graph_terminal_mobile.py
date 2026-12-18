from __future__ import annotations

import asyncio
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.build.git_graph import build_git_graph, compute_commit_diff, execute_git_action
from flowforge.config import FlowForgeConfig
from flowforge.web.server import create_app


def _make_branched_repo(repo: Path) -> dict[str, str]:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)

    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "c1 base"], check=True, capture_output=True)
    c1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat/x"], check=True, capture_output=True)
    (repo / "feat.txt").write_text("feature line\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "c2 feat"], check=True, capture_output=True)
    c2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)
    (repo / "a.txt").write_text("base\nmain update\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "c3 main"], check=True, capture_output=True)
    c3 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run(["git", "-C", str(repo), "merge", "--no-ff", "feat/x", "-m", "c4 merge feat/x"], check=True, capture_output=True)
    c4 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return {"c1": c1, "c2": c2, "c3": c3, "c4": c4}


def _write_fast_agy(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1]\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'OK:' + prompt}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Stage4GitGraphTerminalMobileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "git_demo"
        self.shas = _make_branched_repo(self.repo)
        self.fake_agy = _write_fast_agy(self.root / "fake_agy.py")
        self.cfg = FlowForgeConfig(
            agy_executable=str(self.fake_agy),
            agy_data_dir=self.root / "agy_data",
            protocol_log_dir=self.root / "logs",
            runs_dir=self.root / "runtime" / "runs",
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
        await asyncio.sleep(0.1)
        self._tmp.cleanup()

    async def test_git_graph_classic_and_pinned_modes_and_arbitrary_diff(self) -> None:
        # Classic mode (default)
        r_classic = await self.client.get(f"/api/git/graph?repo={self.repo}&mode=classic")
        self.assertEqual(r_classic.status, 200)
        gc = await r_classic.json()
        self.assertEqual(gc["mode"], "classic")
        self.assertEqual(len(gc["commits"]), 4)
        self.assertGreaterEqual(gc["max_lanes"], 2)

        # Pinned-main mode keeps main first-parent commits strictly on lane 0
        r_pinned = await self.client.get(f"/api/git/graph?repo={self.repo}&mode=pinned_main")
        self.assertEqual(r_pinned.status, 200)
        gp = await r_pinned.json()
        self.assertEqual(gp["mode"], "pinned_main")
        by_hash = {c["hash"]: c for c in gp["commits"]}
        self.assertEqual(by_hash[self.shas["c4"]]["lane"], 0)
        self.assertEqual(by_hash[self.shas["c3"]]["lane"], 0)
        self.assertEqual(by_hash[self.shas["c1"]]["lane"], 0)
        self.assertGreaterEqual(by_hash[self.shas["c2"]]["lane"], 1)

        # Arbitrary 2-commit diff (c1 -> c4)
        r_diff = await self.client.get(
            f"/api/git/diff?repo={self.repo}&from={self.shas['c1']}&to={self.shas['c4']}"
        )
        self.assertEqual(r_diff.status, 200)
        diff = await r_diff.json()
        self.assertIn("feat.txt", diff["patch"])
        self.assertIn("main update", diff["patch"])

        # Push action enforces B6 policy (force push blocked with 409)
        r_force = await self.client.post(
            "/api/git/action",
            json={"repo": str(self.repo), "action": "push", "branch": "main", "force": True},
        )
        self.assertEqual(r_force.status, 409)
        self.assertFalse((await r_force.json())["ok"])

    async def test_pty_terminal_websocket_echo_and_cleanup(self) -> None:
        async with self.client.ws_connect(f"/api/terminal/ws?cwd={self.repo}") as ws:
            ready = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
            self.assertEqual(ready["type"], "ready")
            self.assertEqual(ready["cwd"], str(self.repo.resolve()))

            await ws.send_json({"type": "input", "data": "echo FLOWFORGE_PTY_OK\n"})
            collected = ""
            deadline = asyncio.get_running_loop().time() + 4.0
            while asyncio.get_running_loop().time() < deadline:
                msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                if msg.get("type") == "output":
                    collected += msg.get("data", "")
                    if "FLOWFORGE_PTY_OK" in collected:
                        break
            self.assertIn("FLOWFORGE_PTY_OK", collected)

    async def test_d8_1_idempotency_key_prevents_duplicate_chat_submit(self) -> None:
        headers = {"X-Idempotency-Key": "mobile-retry-001"}
        r1 = await self.client.post(
            "/api/conversations/conv-idem-1/chat",
            json={"prompt": "approve step", "cwd": str(self.repo)},
            headers=headers,
        )
        self.assertEqual(r1.status, 200)
        d1 = await r1.json()
        self.assertFalse(d1.get("idempotent_replay", False))

        # Immediate duplicate retry with same X-Idempotency-Key returns exact cached turn_id instead of 409!
        r2 = await self.client.post(
            "/api/conversations/conv-idem-1/chat",
            json={"prompt": "approve step", "cwd": str(self.repo)},
            headers=headers,
        )
        self.assertEqual(r2.status, 200)
        d2 = await r2.json()
        self.assertTrue(d2.get("idempotent_replay"))
        self.assertEqual(d2["turn_id"], d1["turn_id"])

        # Static index serves Stage 4 tabs & terminal drawer
        r_idx = await self.client.get("/")
        html = await r_idx.text()
        self.assertIn("tab-build", html)
        self.assertIn("tab-git", html)
        self.assertIn("terminal-drawer", html)


if __name__ == "__main__":
    unittest.main()
