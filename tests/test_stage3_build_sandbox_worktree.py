from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.build.bg_manager import BackgroundProcessManager
from flowforge.build.remote_checkpoints import (
    capture_local_shadow_snapshot,
    evaluate_rewind_safety,
    restore_local_shadow_snapshot,
)
from flowforge.build.sandbox import SandboxPolicy, build_bwrap_argv, build_sandbox_runner_hooks, is_bwrap_available
from flowforge.build.ssh_shim import validate_ssh_request
from flowforge.build.vault import (
    add_extra_writable_root,
    bootstrap_project_zero_token,
    check_workspace_health,
    load_build_project,
    set_lock_level,
)
from flowforge.build.workflows import evaluate_push_policy
from flowforge.build.worktree import WorktreeManager
from flowforge.config import FlowForgeConfig
from flowforge.monitors.models import MonitorActor, normalize_monitor_create
from flowforge.web.server import create_app


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text(
        "import unittest\nfrom app import VALUE\nclass T(unittest.TestCase):\n    def test_v(self):\n        self.assertGreaterEqual(VALUE, 1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


class Stage3BuildSandboxWorktreeUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_b1_zero_token_bootstrap_locks_and_writable_roots(self) -> None:
        repo = self.root / "myrepo"
        _init_git_repo(repo)
        vault_root = self.root / "vault"

        res = bootstrap_project_zero_token(
            vault_root=vault_root,
            name="DemoBuild",
            group="CL",
            local_repo=repo,
            git_workflow="experiment-flow",
        )
        self.assertEqual(res["tokens_used"], 0)
        proj = load_build_project(Path(res["project"]["vault_dir"]))
        self.assertEqual(proj.mode, "local")
        self.assertEqual(proj.sandbox_tier, "workspace")
        self.assertTrue(len(proj.verify_commands) >= 1)
        self.assertTrue(check_workspace_health(proj)["healthy"])

        # S4 extra writable root
        extra = self.root / "shared_outputs"
        extra.mkdir()
        updated = add_extra_writable_root(Path(proj.vault_dir), extra)
        self.assertIn(str(extra.resolve()), updated.extra_writable_roots)

        # Optional L0-L3 lock toggle
        lock_on = set_lock_level(Path(proj.vault_dir), enabled=True)
        self.assertTrue(lock_on["locks_enabled"])
        lock_off = set_lock_level(Path(proj.vault_dir), enabled=False)
        self.assertFalse(lock_off["locks_enabled"])

    def test_b6_three_tier_git_push_policy(self) -> None:
        # Tier 1: feature_auto allows feature branch, blocks main
        d_feat = evaluate_push_policy(raw_command="git push origin feat/new-ui", push_policy="feature_auto")
        self.assertTrue(d_feat.allowed)

        d_main = evaluate_push_policy(raw_command="git push origin main", push_policy="feature_auto")
        self.assertFalse(d_main.allowed)
        self.assertEqual(d_main.tier, "protected_requires_approval")

        # Tier 2: main_auto allows fast-forward main
        d_main_ok = evaluate_push_policy(raw_command="git push origin main", push_policy="main_auto")
        self.assertTrue(d_main_ok.allowed)

        # Tier 3: force push & remote branch deletion hard-blocked even in main_auto!
        d_force = evaluate_push_policy(raw_command="git push --force origin feat/x", push_policy="main_auto")
        self.assertFalse(d_force.allowed)
        self.assertEqual(d_force.severity, "danger")

        d_del = evaluate_push_policy(raw_command="git push origin :feat/old", push_policy="main_auto")
        self.assertFalse(d_del.allowed)
        self.assertTrue(d_del.is_delete)

        # Explicit user override allows it with warning
        d_override = evaluate_push_policy(
            raw_command="git push --force origin feat/x",
            push_policy="feature_auto",
            allow_dangerous_override=True,
        )
        self.assertTrue(d_override.allowed)
        self.assertEqual(d_override.severity, "warn")

    def test_s0_s1_s3_real_bwrap_sandbox_and_ssh_shim_guardrails(self) -> None:
        # S1 SSH policy unit check
        ok_955, _, meta = validate_ssh_request(
            tool="ssh",
            argv=["955", "nvidia-smi"],
            allowed_hosts={"955"},
        )
        self.assertTrue(ok_955)
        self.assertFalse(meta["is_write"])

        bad_host, reason, _ = validate_ssh_request(
            tool="ssh",
            argv=["evil-host", "ls"],
            allowed_hosts={"955"},
        )
        self.assertFalse(bad_host)
        self.assertIn("白名单", reason)

        bad_cmd, reason2, _ = validate_ssh_request(
            tool="ssh",
            argv=["955", "git push --force origin main"],
            allowed_hosts={"955"},
        )
        self.assertFalse(bad_cmd)
        self.assertIn("高危规则", reason2)

        # Real bwrap test on WSL2 host!
        if not is_bwrap_available():
            self.skipTest("bwrap not available on this host")

        ws = self.root / "sandbox_ws"
        outside = self.root / "outside_dir"
        ws.mkdir()
        outside.mkdir()
        (outside / "secret.txt").write_text("readable", encoding="utf-8")

        shim_dir = self.root / "shims"
        audit_log = self.root / "audit" / "ssh_audit.jsonl"
        policy = SandboxPolicy(
            tier="workspace",
            cwd=ws,
            harness="agy",
            allowed_ssh_hosts=["955"],
            ssh_shim_dir=shim_dir,
            ssh_audit_log=audit_log,
        )
        hooks = build_sandbox_runner_hooks(policy)
        # Guardrail #1: AGY MUST receive --no-server when inside bwrap
        self.assertTrue(hooks["no_server"])
        self.assertTrue(hooks["sandbox_meta"]["active"])

        # 1) Write inside workspace succeeds
        cmd_ok = build_bwrap_argv(policy, ["/bin/bash", "-c", f"echo hi > {ws}/inside.txt"])
        r_ok = subprocess.run(cmd_ok, capture_output=True, text=True, timeout=10)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual((ws / "inside.txt").read_text(encoding="utf-8").strip(), "hi")

        # 2) Write outside workspace is blocked by ro-bind /
        cmd_ro = build_bwrap_argv(policy, ["/bin/bash", "-c", f"echo nope > {outside}/hacked.txt"])
        r_ro = subprocess.run(cmd_ro, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(r_ro.returncode, 0)
        self.assertFalse((outside / "hacked.txt").exists())

        # 3) Guardrail #3: calling /usr/bin/ssh directly to a non-whitelisted host is intercepted & audited!
        cmd_ssh_block = build_bwrap_argv(policy, ["/usr/bin/ssh", "forbidden-host", "id"])
        r_ssh = subprocess.run(cmd_ssh_block, capture_output=True, text=True, timeout=10)
        self.assertEqual(r_ssh.returncode, 126)
        self.assertIn("白名单", r_ssh.stderr)
        self.assertTrue(audit_log.is_file())

    def test_b2_b3_b4_b5_worktree_lifecycle_verify_gate_and_undo(self) -> None:
        repo = self.root / "wt_repo"
        _init_git_repo(repo)
        vault_root = self.root / "wt_vault"
        res = bootstrap_project_zero_token(
            vault_root=vault_root,
            name="WtProj",
            local_repo=repo,
            verify_commands=[f"{sys.executable} -m unittest discover -s tests"],
        )
        proj = load_build_project(Path(res["project"]["vault_dir"]))
        wt_mgr = WorktreeManager(
            worktrees_root=self.root / "worktrees",
            state_dir=self.root / "wt_meta",
            codex_home=self.root / ".codex",
        )

        # Create 3 worktrees (hits max_worktrees=3); 4th must fail
        wt1 = wt_mgr.create_worktree(proj, task_slug="feat-one")
        wt2 = wt_mgr.create_worktree(proj, task_slug="feat-two")
        wt3 = wt_mgr.create_worktree(proj, task_slug="feat-three")
        with self.assertRaises(ValueError):
            wt_mgr.create_worktree(proj, task_slug="feat-four")

        # Codex auto-trust Guardrail #2 fired
        self.assertIn("worktrees", (self.root / ".codex" / "config.toml").read_text(encoding="utf-8"))

        # Break test in wt1 -> B5 blocks merge + 3-strike circuit breaker trips on 3rd failure
        (Path(wt1["path"]) / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
        m_fail1 = wt_mgr.merge_worktree(proj, wt1["id"], run_verify=True)
        self.assertFalse(m_fail1["ok"])
        self.assertFalse(m_fail1["circuit_open"])
        wt_mgr.merge_worktree(proj, wt1["id"], run_verify=True)
        m_fail3 = wt_mgr.merge_worktree(proj, wt1["id"], run_verify=True)
        self.assertTrue(m_fail3["circuit_open"])

        # Fix test in wt1 -> B5 passes, pre-merge backup ref saved, merged to main, worktree auto-cleaned!
        (Path(wt1["path"]) / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        m_ok = wt_mgr.merge_worktree(proj, wt1["id"], run_verify=True)
        self.assertTrue(m_ok["ok"])
        self.assertIn("refs/flowforge/pre-merge/", m_ok["backup_ref"])
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8").strip(), "VALUE = 42")
        self.assertFalse(Path(wt1["path"]).exists())

        # One-click undo restores VALUE = 1
        undo = wt_mgr.undo_merge(proj, m_ok["backup_ref"])
        self.assertTrue(undo["ok"])
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8").strip(), "VALUE = 1")

        # Discard wt2 with monitor warning
        disc = wt_mgr.discard_worktree(
            proj,
            wt2["id"],
            active_monitors=[{"id": "mon-1", "target": f"build:default/WtProj/{wt2['id']}"}],
        )
        self.assertTrue(disc["ok"])
        self.assertEqual(len(disc["affected_monitors"]), 1)
        self.assertIsNotNone(disc["monitor_warning"])

        # Cleanup wt3
        wt_mgr.discard_worktree(proj, wt3["id"])

    def test_d5_shadow_snapshot_and_hard_block_rewind_safety(self) -> None:
        ws = self.root / "cp_ws"
        ws.mkdir()
        (ws / "main.py").write_text("v = 1\n", encoding="utf-8")
        store = self.root / "cp_store"

        snap1 = capture_local_shadow_snapshot(ws, store_dir=store, project_key="proj-cp", label="turn-1")
        (ws / "main.py").write_text("v = 2\n", encoding="utf-8")
        snap2 = capture_local_shadow_snapshot(ws, store_dir=store, project_key="proj-cp", label="turn-2")

        # External human edit diverges from snap2 -> hard-blocked!
        (ws / "main.py").write_text("v = 999\n", encoding="utf-8")
        cur_snap = capture_local_shadow_snapshot(ws, store_dir=store, project_key="proj-cp", label="now")

        audit = self.root / "ssh_audit.jsonl"
        audit.write_text(
            json.dumps({"ts": "2099-01-01T00:00:00+00:00", "tool": "ssh", "host": "955", "remote_cmd": "touch /tmp/x", "allowed": True, "is_write": True}) + "\n",
            encoding="utf-8",
        )

        safe_check = evaluate_rewind_safety(
            target_snapshot=snap1.as_dict(),
            expected_post_tree=snap2.tree_hash,
            current_tree=cur_snap.tree_hash,
            ssh_audit_log=audit,
            force=False,
        )
        self.assertFalse(safe_check["allowed"])
        self.assertTrue(safe_check["hard_blocked"])
        codes = {b["code"] for b in safe_check["blockers"]}
        self.assertIn("human_edit_conflict", codes)
        self.assertIn("unbound_write_ssh", codes)

        # Remote unreachable hard-block
        rem_check = evaluate_rewind_safety(
            target_snapshot={"location": "remote", "remote_host": "955", "created_at": "2026-01-01T00:00:00Z"},
            remote_reachable=False,
        )
        self.assertFalse(rem_check["allowed"])
        self.assertEqual(rem_check["blockers"][0]["code"], "remote_unreachable")

        # Explicit restore works when allowed
        restore_local_shadow_snapshot(ws, store_dir=store, project_key="proj-cp", tree_hash=snap1.tree_hash)
        self.assertEqual((ws / "main.py").read_text(encoding="utf-8").strip(), "v = 1")

    def test_s2_bg_manager_and_build_monitor_target(self) -> None:
        bg = BackgroundProcessManager(self.root / "bg")
        rec = bg.start(name="demo-svc", command="echo started; sleep 10", cwd=self.root)
        time.sleep(0.15)
        listed = bg.list_processes()
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0]["alive"])
        self.assertIn("started", bg.read_logs(rec["id"]))
        stopped = bg.stop(rec["id"])
        self.assertEqual(stopped["status"], "stopped")

        # Monitor supports build target type
        mon = normalize_monitor_create(
            {
                "name": "build-watch",
                "target": {"type": "build", "build_target": "CL/Demo/main"},
                "probe": {"kind": "timer", "delay_sec": 30},
            },
            actor=MonitorActor(source="user"),
        )
        self.assertEqual(mon["target"]["type"], "build")
        self.assertEqual(mon["target"]["build_target"], "CL/Demo/main")


class Stage3BuildApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "api_repo"
        _init_git_repo(self.repo)
        self.cfg = FlowForgeConfig(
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
        self._tmp.cleanup()

    async def test_build_projects_worktrees_and_push_check_api(self) -> None:
        r_wf = await self.client.get("/api/build/workflows")
        self.assertEqual(r_wf.status, 200)
        wf_data = await r_wf.json()
        self.assertGreaterEqual(len(wf_data["presets"]), 4)

        r_boot = await self.client.post(
            "/api/build/projects/bootstrap",
            json={"name": "ApiProj", "group": "CL", "local_repo": str(self.repo), "verify_commands": []},
        )
        self.assertEqual(r_boot.status, 201)
        pid = (await r_boot.json())["project"]["project_id"]

        r_list = await self.client.get("/api/build/projects")
        self.assertEqual(len((await r_list.json())["items"]), 1)

        r_wt = await self.client.post(
            f"/api/build/projects/{pid}/worktrees",
            json={"task": "api-branch"},
        )
        self.assertEqual(r_wt.status, 201)
        wt_id = (await r_wt.json())["worktree"]["id"]

        r_disc = await self.client.post(f"/api/build/projects/{pid}/worktrees/{wt_id}/discard", json={})
        self.assertEqual(r_disc.status, 200)

        r_push = await self.client.post(
            "/api/build/push-check",
            json={"command": "git push --force origin main"},
        )
        self.assertEqual(r_push.status, 200)
        self.assertFalse((await r_push.json())["allowed"])


if __name__ == "__main__":
    unittest.main()
