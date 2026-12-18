from __future__ import annotations

import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig
from flowforge.runners.agy_runner import run_agy_turn
from flowforge.web.chats import (
    create_chat_thread,
    fork_chat_thread,
    load_chats_registry,
    touch_chat_updated_at,
)
from flowforge.web.checkpoints import (
    MAX_SNAPSHOT_FILE_BYTES,
    capture_turn_before,
    finalize_turn_checkpoint,
    load_chat_checkpoints,
    materialize_tree_to_dir,
    preview_rewind_code,
    restore_workspace_paths,
    undo_last_code_restore,
)
from flowforge.web.server import create_app
from flowforge.web.traces import append_trace_record, load_trace_records, prune_traces_for_dropped_turns, traces_dir_for_config


def _write_fake_agy(path: Path, calls_log: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1] if '--conversation' in args else None\n"
        f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'conv': conv, 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
        "minted = conv or '99999999-aaaa-bbbb-cccc-dddddddddddd'\n"
        "print(json.dumps({'event': 'init', 'conversation_id': minted}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': minted, 'step_index': 1, 'step_type': 'agent_response', 'state': 'DONE', 'text_delta': 'OK'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': minted, 'status': 'SUCCESS', 'response': 'OK'}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _write_fake_ra_thread_with_rewind(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if '--json' in args: args.remove('--json')\n"
        "cfg_path = None\n"
        "if '--config' in args:\n"
        "    i = args.index('--config')\n"
        "    cfg_path = Path(args[i + 1])\n"
        "    del args[i:i+2]\n"
        "cfg = json.loads(cfg_path.read_text(encoding='utf-8'))\n"
        "tf = Path(cfg['threads_file'])\n"
        "ld = Path(cfg['ledgers_dir'])\n"
        "ld.mkdir(parents=True, exist_ok=True)\n"
        "doc = json.loads(tf.read_text(encoding='utf-8')) if tf.exists() else {'schema_version': 2, 'updated_at': None, 'threads': []}\n"
        "cmd = args[0]\n"
        "if cmd == 'init':\n"
        "    name = args[1]\n"
        "    h = args[args.index('--harness') + 1]\n"
        "    cwd = args[args.index('--cwd') + 1]\n"
        "    sid = f'{h}-init-{name[-6:]}'\n"
        "    entry = {\n"
        "        'name': name, 'thread_type': 'chat', 'group': None, 'conversation_id': sid, 'cwd': cwd,\n"
        "        'plans_md': None, 'plans_js': None, 'created_at': '2026-12-08T19:00:00+08:00',\n"
        "        'active_harness': h, 'ledger_file': str(ld / f'{name}.jsonl'),\n"
        "        'bindings': {h: {'session_id': sid, 'native_path': '', 'synced_up_to_seq': 0, 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': None}},\n"
        "    }\n"
        "    doc['threads'].append(entry)\n"
        "    tf.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'action': 'init', 'session_id': sid}))\n"
        "elif cmd == 'switch':\n"
        "    name, target = args[1], args[2]\n"
        "    entry = next(t for t in doc['threads'] if t['name'] == name)\n"
        "    entry['active_harness'] = target\n"
        "    b = entry.setdefault('bindings', {}).setdefault(target, {'session_id': f'{target}-sw-{name[-6:]}', 'native_path': '', 'synced_up_to_seq': 0, 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': None})\n"
        "    entry['conversation_id'] = b['session_id']\n"
        "    tf.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'action': 'switch', 'active_harness': target, 'session_id': b['session_id']}))\n"
        "elif cmd == 'sync':\n"
        "    name = args[1]\n"
        "    entry = next(t for t in doc['threads'] if t['name'] == name)\n"
        "    lf = Path(entry['ledger_file'])\n"
        "    turns = [json.loads(ln) for ln in lf.read_text(encoding='utf-8').splitlines() if ln.strip()] if lf.exists() else []\n"
        "    seq = max((int(t.get('seq', 0)) for t in turns), default=0)\n"
        "    print(json.dumps({'ok': True, 'action': 'sync', 'ledger_seq': seq}))\n"
        "elif cmd == 'rewind':\n"
        "    name = args[1]\n"
        "    to_seq = int(args[args.index('--to-seq') + 1])\n"
        "    entry = next(t for t in doc['threads'] if t['name'] == name)\n"
        "    lf = Path(entry['ledger_file'])\n"
        "    turns = [json.loads(ln) for ln in lf.read_text(encoding='utf-8').splitlines() if ln.strip()] if lf.exists() else []\n"
        "    kept = [t for t in turns if int(t.get('seq', 0)) <= to_seq]\n"
        "    dropped = [t for t in turns if int(t.get('seq', 0)) > to_seq]\n"
        "    lf.write_text(''.join(json.dumps(t, ensure_ascii=False) + '\\n' for t in kept), encoding='utf-8')\n"
        "    active = entry['active_harness']\n"
        "    for h in list(entry.get('bindings', {}).keys()):\n"
        "        if entry['bindings'][h].get('synced_up_to_seq', 0) > to_seq or (dropped and h == active):\n"
        "            entry['bindings'].pop(h, None)\n"
        "    if active == 'agy':\n"
        "        entry['conversation_id'] = name\n"
        "    else:\n"
        "        new_sid = f'{active}-rew-{to_seq}'\n"
        "        entry['bindings'][active] = {'session_id': new_sid, 'native_path': '', 'synced_up_to_seq': len(kept), 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': None}\n"
        "        entry['conversation_id'] = new_sid\n"
        "    tf.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'action': 'rewind', 'to_seq': to_seq, 'kept_count': len(kept), 'dropped_count': len(dropped), 'dropped_turns': dropped, 'session_id': entry['conversation_id'], 'session_pending': active == 'agy' and 'agy' not in entry['bindings']}))\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _make_config(root: Path) -> tuple[FlowForgeConfig, Path, Path]:
    ra_admin = root / "ra_admin"
    ra_admin.mkdir(parents=True)
    ws = root / "ws"
    (ws / ".git").mkdir(parents=True)
    proj = ws / "projects" / "EXP" / "DemoRa"
    proj.mkdir(parents=True)

    ra_tf = ra_admin / "threads.json"
    ra_tf.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "threads": [
                    {
                        "name": "DemoRa",
                        "thread_type": "project",
                        "group": "EXP",
                        "conversation_id": "ra-conv-1",
                        "cwd": str(proj),
                        "created_at": "2026-12-08T19:00:00+08:00",
                        "active_harness": "agy",
                        "ledger_file": str(ra_admin / "ledgers" / "DemoRa.jsonl"),
                        "bindings": {"agy": {"session_id": "ra-conv-1", "synced_up_to_seq": 0}},
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    ra_hcfg = ra_admin / "harnesses.json"
    ra_hcfg.write_text(
        json.dumps(
            {
                "workspace_root": str(ws),
                "threads_file": str(ra_tf),
                "ledgers_dir": str(ra_admin / "ledgers"),
                "default_harness": "agy",
                "profiles": {"agy": {"driver": "agy"}, "codex": {"driver": "codex"}},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    fake_ra = _write_fake_ra_thread_with_rewind(root / "fake_ra.py")
    agy_calls = root / "agy_calls.jsonl"
    fake_agy = _write_fake_agy(root / "fake_agy.py", agy_calls)

    cfg = FlowForgeConfig(
        agy_executable=str(fake_agy),
        agy_data_dir=root / "agy_data",
        protocol_log_dir=root / "runtime" / "logs",
        runs_dir=root / "runtime" / "runs",
        plans_dir=root / "runtime" / "plans",
        threads_file=ra_tf,
        ra_harness_config=ra_hcfg,
        ra_thread_bin=fake_ra,
        timezone=ZoneInfo("Asia/Shanghai"),
    )
    return cfg, agy_calls, proj


class ShadowCheckpointsAndLazyAgyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg, self.agy_calls, _ = _make_config(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_shadow_git_lifecycle_conflicts_undo_git_head_and_large_file(self) -> None:
        repo = self.root / "user_repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        (repo / "中文.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "keep.txt").write_text("unchanged\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
        head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

        chat = create_chat_thread(self.cfg, title="Repo Chat", harness="agy", cwd=str(repo))
        cid = chat["name"]

        # Turn 1 edits 中文.py and creates new_agent.txt + >10MB file (skipped by snapshot)
        pre1 = capture_turn_before(self.cfg, cid, repo)
        (repo / "中文.py").write_text("x = 2\n", encoding="utf-8")
        (repo / "new_agent.txt").write_text("created\n", encoding="utf-8")
        with (repo / "huge.bin").open("wb") as fh:
            fh.seek(MAX_SNAPSHOT_FILE_BYTES + 1024)
            fh.write(b"\x01")
        cp1 = finalize_turn_checkpoint(self.cfg, cid, repo, pre1, seq=1, turn_id="t1")
        paths1 = {f["path"] for f in cp1["files"]}
        self.assertEqual(paths1, {"中文.py", "new_agent.txt"})
        self.assertNotIn("huge.bin", paths1)

        # Turn 2 also commits in user's repo to advance HEAD & creates conflicting edit
        pre2 = capture_turn_before(self.cfg, cid, repo)
        (repo / "中文.py").write_text("x = 3\n", encoding="utf-8")
        (repo / "post_manual.py").write_text("agent_v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "中文.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "agent commit"], cwd=repo, check=True, capture_output=True)
        finalize_turn_checkpoint(self.cfg, cid, repo, pre2, seq=2, turn_id="t2")

        # User manually modifies post_manual.py AFTER Turn 2
        (repo / "post_manual.py").write_text("user_manual_edit\n", encoding="utf-8")

        ssh_trace = [{"steps": [{"kind": "tool", "params": {"CommandLine": "ssh 955 nvidia-smi"}}]}]
        prev = preview_rewind_code(self.cfg, cid, repo, 0, dropped_traces=ssh_trace)
        self.assertTrue(prev["has_checkpoint"])
        self.assertTrue(prev["git_head_changed"])
        self.assertTrue(prev["ssh_detected"])
        by_path = {f["path"]: f for f in prev["files"]}
        self.assertFalse(by_path["中文.py"]["conflict"])
        self.assertTrue(by_path["中文.py"]["default_selected"])
        self.assertTrue(by_path["post_manual.py"]["conflict"])
        self.assertFalse(by_path["post_manual.py"]["default_selected"])
        self.assertIn("x = 3", by_path["中文.py"]["diff"])

        # User's .git HEAD untouched by Shadow Git
        head_now = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(head_before, head_now)

        # Restore non-conflict paths only
        selected = [f["path"] for f in prev["files"] if not f["conflict"]]
        skipped = [f["path"] for f in prev["files"] if f["conflict"]]
        rest = restore_workspace_paths(
            self.cfg,
            cid,
            repo,
            prev["target_tree"],
            paths=selected,
            rewound_to_seq=0,
            skipped_conflicts=skipped,
            save_pre_rewind=True,
        )
        self.assertTrue(rest["pre_rewind_available"])
        self.assertEqual((repo / "中文.py").read_text(encoding="utf-8"), "x = 1\n")
        self.assertFalse((repo / "new_agent.txt").exists())
        # Manual edit preserved!
        self.assertEqual((repo / "post_manual.py").read_text(encoding="utf-8"), "user_manual_edit\n")
        # >10MB file was never tracked/deleted
        self.assertTrue((repo / "huge.bin").exists())

        # Undo code restore brings back x=3 and new_agent.txt
        undo_res = undo_last_code_restore(self.cfg, cid, repo)
        self.assertTrue(undo_res["ok"])
        self.assertFalse(undo_res["pre_rewind_available"])
        self.assertEqual((repo / "中文.py").read_text(encoding="utf-8"), "x = 3\n")
        self.assertTrue((repo / "new_agent.txt").exists())

    def test_materialize_tree_to_dir_and_lazy_agy_replay(self) -> None:
        chat = create_chat_thread(self.cfg, title="Sandbox AGY", harness="agy")
        cid = chat["name"]
        cwd = Path(chat["cwd"])

        pre1 = capture_turn_before(self.cfg, cid, cwd)
        (cwd / "src").mkdir()
        (cwd / "src" / "a.txt").write_text("v1\n", encoding="utf-8")
        finalize_turn_checkpoint(self.cfg, cid, cwd, pre1, seq=1, turn_id="t1")

        pre2 = capture_turn_before(self.cfg, cid, cwd)
        (cwd / "src" / "a.txt").write_text("v2\n", encoding="utf-8")
        (cwd / "src" / "b.txt").write_text("extra\n", encoding="utf-8")
        finalize_turn_checkpoint(self.cfg, cid, cwd, pre2, seq=2, turn_id="t2")

        fork_dest = self.root / "fork_sandbox"
        used_cp = materialize_tree_to_dir(self.cfg, cid, cwd, 1, fork_dest)
        self.assertTrue(used_cp)
        self.assertEqual((fork_dest / "src" / "a.txt").read_text(encoding="utf-8"), "v1\n")
        self.assertFalse((fork_dest / "src" / "b.txt").exists())

        # Lazy AGY turn after rewind/fork (bindings={}, ledger has 1 turn)
        lf = Path(chat["ledger_file"])
        lf.parent.mkdir(parents=True, exist_ok=True)
        lf.write_text(
            json.dumps({"seq": 1, "turn_id": "t1", "origin_harness": "codex", "ts": "2026-12-08T19:00:00Z", "user_text": "历史问题1", "assistant_text": "历史回答1", "tool_summary": ""}) + "\n",
            encoding="utf-8",
        )
        res = run_agy_turn(
            "后续问题2",
            conversation_id=cid,
            cwd=cwd,
            config=self.cfg,
            thread_entry=chat,
        )
        self.assertEqual(res.outcome, "completed")
        self.assertEqual(res.conversation_id, "99999999-aaaa-bbbb-cccc-dddddddddddd")
        calls = [json.loads(ln) for ln in self.agy_calls.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertIsNone(calls[-1]["conv"])
        self.assertIn("<synced-history-delta>", calls[-1]["prompt"])
        self.assertIn("历史问题1", calls[-1]["prompt"])
        self.assertIn("后续问题2", calls[-1]["prompt"])


class RewindAndForkWebApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg, _, _ = _make_config(self.root)
        self.app = create_app(self.cfg)
        self.server = TestServer(self.app)
        await self.server.start_server()
        self.client = TestClient(self.server)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.close()
        self._tmp.cleanup()

    async def test_rewind_fork_undo_and_ra_rejection(self) -> None:
        # 1. Ra project thread MUST return HTTP 400 on rewind/fork endpoints
        r_ra_prev = await self.client.get("/api/chats/DemoRa/rewind-preview?to_seq=0")
        self.assertEqual(r_ra_prev.status, 400)
        r_ra_rew = await self.client.post("/api/chats/DemoRa/rewind", json={"to_seq": 0})
        self.assertEqual(r_ra_rew.status, 400)
        r_ra_fork = await self.client.post("/api/chats/DemoRa/fork", json={"up_to_seq": 1})
        self.assertEqual(r_ra_fork.status, 400)
        r_ra_undo = await self.client.post("/api/chats/DemoRa/undo-code-restore", json={})
        self.assertEqual(r_ra_undo.status, 400)

        # 2. Seed an AGY general chat with 2 ledger turns, 2 checkpoints, and 2 trace records
        chat = create_chat_thread(self.cfg, title="API Rewind Chat", harness="agy")
        cid = chat["name"]
        cwd = Path(chat["cwd"])
        lf = Path(chat["ledger_file"])
        lf.parent.mkdir(parents=True, exist_ok=True)
        lf.write_text(
            "".join(
                [
                    json.dumps({"seq": 1, "turn_id": "t1", "origin_harness": "agy", "ts": "2026-12-08T19:00:00Z", "user_text": "第一轮问", "assistant_text": "第一轮答", "tool_summary": ""}) + "\n",
                    json.dumps({"seq": 2, "turn_id": "t2", "origin_harness": "agy", "ts": "2026-12-08T19:01:00Z", "user_text": "第二轮问", "assistant_text": "第二轮答", "tool_summary": "run_command"}) + "\n",
                ]
            ),
            encoding="utf-8",
        )
        tdir = traces_dir_for_config(self.cfg)
        append_trace_record(tdir, {"trace_id": "t1", "thread_name": cid, "conversation_id": cid, "steps": [{"kind": "tool", "params": {"Path": "f1.py"}}]})
        append_trace_record(tdir, {"trace_id": "t2", "thread_name": cid, "conversation_id": cid, "steps": [{"kind": "tool", "params": {"CommandLine": "ssh 955 ls"}}]})

        p1 = capture_turn_before(self.cfg, cid, cwd)
        (cwd / "f1.py").write_text("turn1 = True\n", encoding="utf-8")
        finalize_turn_checkpoint(self.cfg, cid, cwd, p1, seq=1, turn_id="t1")

        p2 = capture_turn_before(self.cfg, cid, cwd)
        (cwd / "f1.py").write_text("turn2 = True\n", encoding="utf-8")
        (cwd / "f2.py").write_text("created_in_t2\n", encoding="utf-8")
        finalize_turn_checkpoint(self.cfg, cid, cwd, p2, seq=2, turn_id="t2")

        # 3. Preview rewind to seq=1 -> sees f1.py diff, f2.py deletion, ssh_detected=True
        r_prev = await self.client.get(f"/api/chats/{cid}/rewind-preview?to_seq=1")
        self.assertEqual(r_prev.status, 200)
        prev = await r_prev.json()
        self.assertEqual(prev["kept_count"], 1)
        self.assertEqual(prev["dropped_count"], 1)
        self.assertEqual(prev["refill_prompt"], "第二轮问")
        self.assertTrue(prev["code"]["ssh_detected"])
        self.assertEqual({f["path"] for f in prev["code"]["files"]}, {"f1.py", "f2.py"})

        # 4. Fork at seq=1 FIRST -> forked chat gets turn 1 + f1.py=="turn1 = True\n" without f2.py + trace t1
        r_fork = await self.client.post(f"/api/chats/{cid}/fork", json={"up_to_seq": 1, "title": "Branch #1"})
        self.assertEqual(r_fork.status, 200)
        forked = (await r_fork.json())["chat"]
        fork_id = forked["name"]
        self.assertTrue(forked["session_pending"])
        fork_cwd = Path(forked["cwd"])
        self.assertEqual((fork_cwd / "f1.py").read_text(encoding="utf-8"), "turn1 = True\n")
        self.assertFalse((fork_cwd / "f2.py").exists())
        self.assertEqual(len(load_trace_records(tdir, thread_name=fork_id, conversation_id=fork_id)), 1)

        # CRITICAL check: GET /api/conversations/{fork_id}/turns returns Turn 1 even though session_pending=True!
        r_fork_turns = await self.client.get(f"/api/conversations/{fork_id}/turns")
        self.assertEqual(r_fork_turns.status, 200)
        ft_data = await r_fork_turns.json()
        self.assertEqual(len(ft_data["items"]), 1)
        self.assertEqual(ft_data["items"][0]["inputs"][0]["text"], "第一轮问")

        # 5. Execute rewind on original chat to seq=1 with restore_code=True
        r_rew = await self.client.post(f"/api/chats/{cid}/rewind", json={"to_seq": 1, "restore_code": True})
        self.assertEqual(r_rew.status, 200)
        rew = await r_rew.json()
        self.assertTrue(rew["ok"])
        self.assertEqual(rew["refill_prompt"], "第二轮问")
        self.assertTrue(rew["code_restore"]["pre_rewind_available"])
        self.assertEqual((cwd / "f1.py").read_text(encoding="utf-8"), "turn1 = True\n")
        self.assertFalse((cwd / "f2.py").exists())
        self.assertEqual([r["trace_id"] for r in load_trace_records(tdir, thread_name=cid, conversation_id=cid)], ["t1"])

        # Rewound AGY chat (session_pending=True) still serves Turn 1 + checkpoint + pre_rewind_available
        r_turns_after = await self.client.get(f"/api/conversations/{cid}/turns")
        self.assertEqual(r_turns_after.status, 200)
        ta_data = await r_turns_after.json()
        self.assertEqual(len(ta_data["items"]), 1)
        self.assertTrue(ta_data["pre_rewind_available"])
        self.assertEqual(ta_data["items"][0]["checkpoint"]["changed_count"], 1)

        # 6. 1-click undo code restore brings back turn2 files without altering ledger
        r_undo = await self.client.post(f"/api/chats/{cid}/undo-code-restore", json={})
        self.assertEqual(r_undo.status, 200)
        undo_data = await r_undo.json()
        self.assertFalse(undo_data["pre_rewind_available"])
        self.assertEqual((cwd / "f1.py").read_text(encoding="utf-8"), "turn2 = True\n")
        self.assertTrue((cwd / "f2.py").exists())
