from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig
from flowforge.web.__main__ import (
    build_parser,
    diff_snapshots,
    query_active_tasks,
    snapshot_watched_files,
)
from flowforge.web.server import create_app


class WebReloaderUnitTests(unittest.TestCase):
    def test_build_parser_reload_defaults_and_flags(self) -> None:
        parser = build_parser()
        args_default = parser.parse_args([])
        self.assertTrue(args_default.reload)
        self.assertEqual(args_default.reload_interval, 1.0)

        args_disabled = parser.parse_args(["--no-reload", "--reload-interval", "0.5"])
        self.assertFalse(args_disabled.reload)
        self.assertEqual(args_disabled.reload_interval, 0.5)

    def test_snapshot_and_diff_detects_py_changes_and_ignores_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "src"
            pycache = pkg / "__pycache__"
            pycache.mkdir(parents=True)
            mod = pkg / "mod.py"
            mod.write_text("x = 1\n", encoding="utf-8")
            (pycache / "mod.cpython-312.pyc").write_bytes(b"pyc")
            cfg = root / "config.yaml"
            cfg.write_text("web:\n  port: 8765\n", encoding="utf-8")

            snap1 = snapshot_watched_files([pkg], [cfg])
            self.assertIn(str(mod), snap1)
            self.assertIn(str(cfg), snap1)
            self.assertFalse(any("__pycache__" in k for k in snap1))
            self.assertEqual(diff_snapshots(snap1, snap1), [])

            # Modify mod.py (also bump mtime explicitly to defeat coarse filesystem clocks)
            mod.write_text("x = 22\n", encoding="utf-8")
            st = mod.stat()
            os.utime(mod, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            added = pkg / "extra.py"
            added.write_text("y = 3\n", encoding="utf-8")

            snap2 = snapshot_watched_files([pkg], [cfg])
            changed = diff_snapshots(snap1, snap2)
            self.assertEqual(changed, sorted([str(mod), str(added)]))

            added.unlink()
            snap3 = snapshot_watched_files([pkg], [cfg])
            self.assertEqual(diff_snapshots(snap2, snap3), [str(added)])


class WebReloaderServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = FlowForgeConfig(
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
        self._tmp.cleanup()

    async def test_meta_exposes_runtime_boot_id_active_tasks_and_static_version(self) -> None:
        resp = await self.client.get("/api/meta")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        rt = data["runtime"]
        self.assertEqual(len(rt["boot_id"]), 12)
        self.assertEqual(rt["active_tasks"], 0)
        self.assertEqual(len(rt["static_version"]), 12)

    async def test_query_active_tasks_reads_live_test_server(self) -> None:
        port = self.server.port
        self.assertIsNotNone(port)
        # query_active_tasks uses synchronous urllib, so run in executor
        import asyncio

        loop = asyncio.get_running_loop()
        active = await loop.run_in_executor(None, lambda: query_active_tasks("127.0.0.1", int(port)))
        self.assertEqual(active, 0)

        unreachable = await loop.run_in_executor(None, lambda: query_active_tasks("127.0.0.1", 1))
        self.assertEqual(unreachable, 0)


if __name__ == "__main__":
    unittest.main()
