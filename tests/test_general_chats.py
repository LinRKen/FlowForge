from __future__ import annotations

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig
from flowforge.ra_bridge import collect_r1_instructions_for_cwd
from flowforge.web.chats import (
    bind_initial_agy_session,
    chats_registry_file,
    chats_root_for_config,
    create_chat_thread,
    derive_chat_title,
    ensure_chat_harness_config,
    load_all_threads,
    load_chats_registry,
    update_chat_meta,
)
from flowforge.web.server import create_app


def _write_fake_ra_thread(path: Path, calls_log: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        f"calls_log = Path({repr(str(calls_log))})\n"
        "cfg_path = None\n"
        "if '--json' in args:\n"
        "    args.remove('--json')\n"
        "if '--config' in args:\n"
        "    idx = args.index('--config')\n"
        "    cfg_path = Path(args[idx + 1])\n"
        "    del args[idx:idx + 2]\n"
        "with open(calls_log, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'cfg': str(cfg_path) if cfg_path else None, 'args': args}, ensure_ascii=False) + '\\n')\n"
        "cfg = json.loads(cfg_path.read_text(encoding='utf-8'))\n"
        "tf = Path(cfg['threads_file'])\n"
        "ledger_dir = Path(cfg['ledgers_dir'])\n"
        "ledger_dir.mkdir(parents=True, exist_ok=True)\n"
        "tf.parent.mkdir(parents=True, exist_ok=True)\n"
        "doc = json.loads(tf.read_text(encoding='utf-8')) if tf.exists() else {'schema_version': 2, 'updated_at': None, 'threads': []}\n"
        "cmd = args[0]\n"
        "if cmd == 'init':\n"
        "    name = args[1]\n"
        "    harness = args[args.index('--harness') + 1]\n"
        "    cwd = args[args.index('--cwd') + 1]\n"
        "    sid = f'{harness}-init-{name[-6:]}'\n"
        "    entry = {\n"
        "        'name': name,\n"
        "        'thread_type': 'chat',\n"
        "        'group': None,\n"
        "        'conversation_id': sid,\n"
        "        'cwd': cwd,\n"
        "        'plans_md': None,\n"
        "        'plans_js': None,\n"
        "        'created_at': '2026-12-08T18:00:00+08:00',\n"
        "        'active_harness': harness,\n"
        "        'ledger_file': str(ledger_dir / f'{name}.jsonl'),\n"
        "        'bindings': {harness: {'session_id': sid, 'native_path': '', 'synced_up_to_seq': 0, 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': None}},\n"
        "    }\n"
        "    doc['threads'].append(entry)\n"
        "    doc['updated_at'] = '2026-12-08T18:00:00+08:00'\n"
        "    tf.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'action': 'init', 'name': name, 'active_harness': harness, 'session_id': sid}))\n"
        "elif cmd == 'switch':\n"
        "    name, target = args[1], args[2]\n"
        "    entry = next(t for t in doc['threads'] if t['name'] == name)\n"
        "    entry['active_harness'] = target\n"
        "    b = entry.setdefault('bindings', {}).setdefault(target, {'session_id': f'{target}-sw-{name[-6:]}', 'native_path': '', 'synced_up_to_seq': 0, 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': None})\n"
        "    entry['conversation_id'] = b['session_id']\n"
        "    tf.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'action': 'switch', 'active_harness': target, 'session_id': b['session_id'], 'pending_delta_from_seq': b.get('pending_delta_from_seq')}))\n"
        "elif cmd == 'sync':\n"
        "    name = args[1]\n"
        "    from_h = args[args.index('--from') + 1]\n"
        "    entry = next(t for t in doc['threads'] if t['name'] == name)\n"
        "    lf = Path(entry['ledger_file'])\n"
        "    lf.parent.mkdir(parents=True, exist_ok=True)\n"
        "    existing = [json.loads(ln) for ln in lf.read_text(encoding='utf-8').splitlines() if ln.strip()] if lf.exists() else []\n"
        "    seq = (existing[-1]['seq'] if existing else 0) + 1\n"
        "    lf.write_text('\\n'.join([json.dumps(x) for x in existing] + [json.dumps({'seq': seq, 'turn_id': f't-{seq}', 'origin_harness': from_h, 'ts': '2026-12-08T18:01:00Z', 'user_text': 'hi', 'assistant_text': 'ok', 'tool_summary': ''})]) + '\\n', encoding='utf-8')\n"
        "    b = entry['bindings'].setdefault(from_h, {'session_id': entry.get('conversation_id') or name, 'synced_up_to_seq': 0, 'native_cursor': {}, 'injected_keys': [], 'pending_delta_from_seq': None})\n"
        "    b['synced_up_to_seq'] = seq\n"
        "    tf.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'action': 'sync', 'ledger_seq': seq}))\n"
        "elif cmd == 'open':\n"
        "    name, target = args[1], args[2]\n"
        "    print(json.dumps({'ok': True, 'action': 'open_dry_run', 'open_command': f'ra-thread open {name} {target}', 'native_tui_command': f'{target} resume'}))\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _setup_workspace_fixture(root: Path) -> dict[str, Path]:
    ws = root / "remote-agy"
    (ws / ".git").mkdir(parents=True)
    (ws / ".agents" / "rules").mkdir(parents=True)
    (ws / ".agents" / "rules" / "ra-only.md").write_text(
        "---\ntrigger: always_on\n---\n\nRA_WORKSPACE_RULE_SENTINEL\n",
        encoding="utf-8",
    )
    proj_cwd = ws / "projects" / "EXP" / "DemoRa"
    proj_cwd.mkdir(parents=True)

    ra_admin = root / "remote-agy-admin"
    ra_admin.mkdir(parents=True)
    ra_threads_file = ra_admin / "threads.json"
    ra_threads_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "updated_at": "2026-12-08T17:00:00+08:00",
                "threads": [
                    {
                        "name": "DemoRa",
                        "thread_type": "project",
                        "group": "EXP",
                        "conversation_id": "ra-conv-1",
                        "cwd": str(proj_cwd),
                        "plans_md": str(proj_cwd / "PLANS.md"),
                        "plans_js": None,
                        "created_at": "2026-12-08T17:00:00+08:00",
                        "active_harness": "agy",
                        "ledger_file": str(ra_admin / "ledgers" / "DemoRa.jsonl"),
                        "bindings": {"agy": {"session_id": "ra-conv-1", "synced_up_to_seq": 0}},
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    ra_hcfg = ra_admin / "harnesses.json"
    ra_hcfg.write_text(
        json.dumps(
            {
                "workspace_root": str(ws),
                "threads_file": str(ra_threads_file),
                "ledgers_dir": str(ra_admin / "ledgers"),
                "default_harness": "agy",
                "profiles": {"agy": {"driver": "agy"}, "codex": {"driver": "codex"}, "claude": {"driver": "claude_code"}},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    calls_log = root / "ra_calls.jsonl"
    fake_ra = _write_fake_ra_thread(root / "fake_ra_thread.py", calls_log)

    cfg = FlowForgeConfig(
        agy_executable="agy",
        agy_data_dir=root / "agy_data",
        protocol_log_dir=root / "runtime" / "logs",
        runs_dir=root / "runtime" / "runs",
        plans_dir=root / "runtime" / "plans",
        threads_file=ra_threads_file,
        ra_harness_config=ra_hcfg,
        ra_thread_bin=fake_ra,
        timezone=ZoneInfo("Asia/Shanghai"),
    )
    return {"cfg": cfg, "ws": ws, "ra_threads_file": ra_threads_file, "calls_log": calls_log}


class GeneralChatsUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        fx = _setup_workspace_fixture(self.root)
        self.cfg: FlowForgeConfig = fx["cfg"]
        self.ws: Path = fx["ws"]
        self.ra_threads_file: Path = fx["ra_threads_file"]
        self.calls_log: Path = fx["calls_log"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_agy_and_codex_chats_isolated_from_ra(self) -> None:
        ra_before = self.ra_threads_file.read_text(encoding="utf-8")

        agy_chat = create_chat_thread(
            self.cfg,
            first_prompt="第一行标题\n\n[用户附图，请使用 read_file 查看]\n- /tmp/a.png",
            harness="agy",
        )
        self.assertEqual(agy_chat["registry"], "chat")
        self.assertEqual(agy_chat["thread_type"], "chat")
        self.assertEqual(agy_chat["active_harness"], "agy")
        self.assertTrue(agy_chat["session_pending"])
        self.assertEqual(agy_chat["conversation_id"], agy_chat["name"])
        self.assertEqual(agy_chat["bindings"], {})
        self.assertEqual(agy_chat["title"], "第一行标题")
        self.assertTrue(Path(agy_chat["cwd"]).is_dir())
        self.assertIn("workspaces", agy_chat["cwd"])
        self.assertFalse(agy_chat["custom_cwd"])

        codex_chat = create_chat_thread(
            self.cfg,
            first_prompt="这是一个超过二十四个字符的普通对话首条测试消息用于检验截断",
            harness="codex",
        )
        self.assertEqual(codex_chat["registry"], "chat")
        self.assertEqual(codex_chat["active_harness"], "codex")
        self.assertFalse(codex_chat["session_pending"])
        self.assertTrue(codex_chat["conversation_id"].startswith("codex-init-"))
        self.assertTrue(codex_chat["title"].endswith("..."))
        self.assertLessEqual(len(codex_chat["title"]), 27)

        # Ra threads.json remains completely untouched
        self.assertEqual(self.ra_threads_file.read_text(encoding="utf-8"), ra_before)

        # Verify ra-thread init used harnesses.chat.json (isolated chats.json and ledgers)
        chat_hcfg = ensure_chat_harness_config(self.cfg)
        assert chat_hcfg is not None
        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["cfg"], str(chat_hcfg))
        self.assertEqual(calls[0]["args"][:2], ["init", codex_chat["name"]])

        # Verify AGY provisional chat_id promotes to minted real AGY UUID
        real_uuid = "11111111-2222-3333-4444-555555555555"
        promoted = bind_initial_agy_session(self.cfg, agy_chat["name"], real_uuid)
        assert promoted is not None
        self.assertFalse(promoted["session_pending"])
        self.assertEqual(promoted["conversation_id"], real_uuid)
        self.assertEqual(promoted["bindings"]["agy"]["session_id"], real_uuid)

    def test_meta_pin_rename_archive_and_r1_isolation(self) -> None:
        c1 = create_chat_thread(self.cfg, title="普通对话 A", harness="agy")
        c2 = create_chat_thread(self.cfg, title="普通对话 B", harness="agy")

        with self.assertRaises(ValueError):
            update_chat_meta(self.cfg, c1["name"], title="   ")

        update_chat_meta(self.cfg, c1["name"], title="重命名 A", pinned=True)
        listed = load_chats_registry(self.cfg)
        self.assertEqual([x["name"] for x in listed], [c1["name"], c2["name"]])
        self.assertEqual(listed[0]["title"], "重命名 A")

        # Archiving c1 pushes it after active c2
        update_chat_meta(self.cfg, c1["name"], archived=True)
        listed2 = load_chats_registry(self.cfg)
        self.assertEqual([x["name"] for x in listed2], [c2["name"], c1["name"]])
        self.assertTrue(listed2[1]["archived"])

        # Restore c1
        update_chat_meta(self.cfg, c1["name"], archived=False)
        listed3 = load_chats_registry(self.cfg)
        self.assertFalse(listed3[0]["archived"])

        # Strict R1 isolation: isolated chat workspace MUST NOT load Ra workspace rules
        chat_cwd = Path(c1["cwd"])
        r1_isolated = collect_r1_instructions_for_cwd(self.cfg, chat_cwd, allow_workspace_fallback=False)
        self.assertEqual(r1_isolated, "")
        self.assertNotIn("RA_WORKSPACE_RULE_SENTINEL", r1_isolated)

        # Whereas Ra project or bound custom repo with .agents/rules DOES load its own rules
        r1_ra = collect_r1_instructions_for_cwd(
            self.cfg,
            self.ws / "projects" / "EXP" / "DemoRa",
            allow_workspace_fallback=False,
        )
        self.assertIn("RA_WORKSPACE_RULE_SENTINEL", r1_ra)

        custom_repo = self.root / "user-repo"
        (custom_repo / ".agents" / "rules").mkdir(parents=True)
        (custom_repo / ".agents" / "rules" / "repo-rule.md").write_text(
            "---\ntrigger: always_on\n---\n\nCUSTOM_REPO_RULE_OK\n",
            encoding="utf-8",
        )
        r1_custom = collect_r1_instructions_for_cwd(self.cfg, custom_repo, allow_workspace_fallback=False)
        self.assertIn("CUSTOM_REPO_RULE_OK", r1_custom)
        self.assertNotIn("RA_WORKSPACE_RULE_SENTINEL", r1_custom)

        # Title helper sanity
        self.assertEqual(derive_chat_title(""), "新对话")
        self.assertEqual(derive_chat_title("[用户附图，请使用 read_file 查看]\n- x.png"), "新对话")
        self.assertTrue(chats_registry_file(self.cfg).parent == chats_root_for_config(self.cfg))
        merged = load_all_threads(self.cfg)
        self.assertEqual(merged["chat_count"], 2)
        self.assertEqual(merged["ra_count"], 1)


class GeneralChatsWebApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        fx = _setup_workspace_fixture(self.root)
        self.cfg: FlowForgeConfig = fx["cfg"]
        self.calls_log: Path = fx["calls_log"]
        self.app = create_app(self.cfg)
        self.server = TestServer(self.app)
        await self.server.start_server()
        self.client = TestClient(self.server)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.close()
        self._tmp.cleanup()

    async def test_chats_crud_switch_and_turns_api(self) -> None:
        # 1. Create an AGY general chat via POST /api/chats
        r_create = await self.client.post(
            "/api/chats",
            json={"first_prompt": "帮我看看这段 SQL", "harness": "agy"},
        )
        self.assertEqual(r_create.status, 200)
        created = await r_create.json()
        self.assertTrue(created["ok"])
        chat = created["chat"]
        chat_id = chat["name"]
        self.assertEqual(chat["registry"], "chat")
        self.assertTrue(chat["session_pending"])
        self.assertEqual(chat["title"], "帮我看看这段 SQL")

        # 2. Merged GET /api/threads returns both chat + ra counts
        r_threads = await self.client.get("/api/threads")
        self.assertEqual(r_threads.status, 200)
        td = await r_threads.json()
        self.assertTrue(td["chats_enabled"])
        self.assertEqual(td["chat_count"], 1)
        self.assertEqual(td["ra_count"], 1)
        self.assertEqual(len(td["threads"]), 2)

        # 3. Turns on pending AGY chat returns clean empty items without error
        r_turns = await self.client.get(f"/api/conversations/{chat_id}/turns")
        self.assertEqual(r_turns.status, 200)
        turns_data = await r_turns.json()
        self.assertEqual(turns_data["items"], [])
        self.assertIsNone(turns_data["error"])

        # 4. PATCH /api/chats/{chat_id} updates title, pinned, archived
        r_patch = await self.client.patch(
            f"/api/chats/{chat_id}",
            json={"title": "SQL 优化讨论", "pinned": True, "archived": True},
        )
        self.assertEqual(r_patch.status, 200)
        patched = (await r_patch.json())["chat"]
        self.assertEqual(patched["title"], "SQL 优化讨论")
        self.assertTrue(patched["pinned"])
        self.assertTrue(patched["archived"])

        # Empty title returns HTTP 400
        r_bad = await self.client.patch(f"/api/chats/{chat_id}", json={"title": "   "})
        self.assertEqual(r_bad.status, 400)

        # 5. Switch general chat to codex via isolated harnesses.chat.json
        r_sw = await self.client.post(
            f"/api/threads/{chat_id}/switch",
            json={"target": "codex", "eager": False},
        )
        self.assertEqual(r_sw.status, 200)
        sw = await r_sw.json()
        self.assertTrue(sw["ok"])
        self.assertEqual(sw["thread"]["active_harness"], "codex")
        self.assertEqual(sw["switch"]["active_harness"], "codex")
        sid = sw["switch"]["session_id"]
        self.assertTrue(sid.startswith("codex-sw-"))

        chat_hcfg = ensure_chat_harness_config(self.cfg)
        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(calls[-1]["cfg"], str(chat_hcfg))
        self.assertEqual(calls[-1]["args"][:3], ["switch", chat_id, "codex"])

        # Switched chat turns endpoint still returns 200 cleanly
        r_turns_sw = await self.client.get(f"/api/conversations/{sid}/turns")
        self.assertEqual(r_turns_sw.status, 200)
