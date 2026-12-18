from __future__ import annotations

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from flowforge.config import FlowForgeConfig, load_config
from flowforge.defaults import DEFAULT_RULES_DIR, DEFAULT_SKILLS_DIR
from flowforge.interfaces.transcript import extract_user_request_text
from flowforge.rules import discover_rules
from flowforge.runners import run_harness_turn
from flowforge.runners.ui_protocol import strip_ffa_ui_protocol
from flowforge.skills import discover_skills, match_explicit_skills
from flowforge.web.chats import create_chat_thread, fork_chat_thread
from flowforge.web.server import create_app


def _write_fake_cli(path: Path, harness_name: str, calls_log: Path) -> Path:
    if harness_name == "agy":
        body = (
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "prompt = args[args.index('-p') + 1]\n"
            "conv = args[args.index('--conversation') + 1] if '--conversation' in args else None\n"
            f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'harness': 'agy', 'args': args, 'conv': conv, 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
            "sid = conv or '11111111-2222-3333-4444-555555555555'\n"
            "print(json.dumps({'event': 'init', 'conversation_id': sid}), flush=True)\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': sid, 'status': 'SUCCESS', 'response': 'OK'}}), flush=True)\n"
        )
    elif harness_name == "codex":
        body = (
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "prompt = args[-1]\n"
            "conv = args[-2]\n"
            f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'harness': 'codex', 'args': args[:-2], 'conv': conv, 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': conv}), flush=True)\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'id': 'm1', 'text': 'OK'}}), flush=True)\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 5, 'output_tokens': 2}}), flush=True)\n"
        )
    elif harness_name == "claude":
        body = (
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "prompt = args[-1]\n"
            "conv = args[args.index('--resume') + 1]\n"
            f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'harness': 'claude', 'args': args[:-1], 'conv': conv, 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
            "print(json.dumps({'type': 'result', 'result': 'OK'}), flush=True)\n"
        )
    else:  # kimi
        body = (
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "prompt = args[args.index('--prompt') + 1]\n"
            "conv = args[args.index('--session') + 1]\n"
            f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'harness': 'kimi', 'args': args, 'conv': conv, 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
            "print(json.dumps({'role': 'assistant', 'content': [{'type': 'text', 'text': 'OK'}]}), flush=True)\n"
        )
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class CrossHarnessSkillsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.calls_log = self.root / "calls.jsonl"

        self.fake_agy = _write_fake_cli(self.root / "fake_agy.py", "agy", self.calls_log)
        self.fake_codex = _write_fake_cli(self.root / "fake_codex.py", "codex", self.calls_log)
        self.fake_claude = _write_fake_cli(self.root / "fake_claude.py", "claude", self.calls_log)
        self.fake_kimi = _write_fake_cli(self.root / "fake_kimi.py", "kimi", self.calls_log)

        # Global SSOT skills dir
        self.global_skills = self.root / "global_skills"
        (self.global_skills / "grill-me").mkdir(parents=True)
        (self.global_skills / "grill-me" / "SKILL.md").write_text(
            "---\nname: grill-me\ndescription: 全局交互访谈技能\n---\n\nAlways ask one question at a time via ffa-question.\n",
            encoding="utf-8",
        )
        (self.global_skills / "shared-tool" / "references").mkdir(parents=True)
        (self.global_skills / "shared-tool" / "SKILL.md").write_text(
            "---\nname: shared-tool\ndescription: 全局共享工具技能\n---\n\nFollow references/guide.md.\n",
            encoding="utf-8",
        )
        (self.global_skills / "shared-tool" / "references" / "guide.md").write_text(
            "Reference guide.\n",
            encoding="utf-8",
        )

        # Global rules dir
        self.global_rules = self.root / "global_rules"
        self.global_rules.mkdir(parents=True)
        (self.global_rules / "README.md").write_text(
            "---\ntrigger: always_on\n---\n\nShould be ignored.\n",
            encoding="utf-8",
        )
        (self.global_rules / "global-format.md").write_text(
            "---\ntrigger: always_on\ndescription: 全局格式规则\n---\n\n# 格式护栏\n\nGlobal markdown rule body.\n",
            encoding="utf-8",
        )
        (self.global_rules / "safety.md").write_text(
            "---\ntrigger: always_on\n---\n\nGlobal default safety (overridden by repo).\n",
            encoding="utf-8",
        )

        # Repo with .git, R1 rules, .agents/skills and .claude/skills
        self.repo = self.root / "repo"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / ".agents" / "rules").mkdir(parents=True)
        (self.repo / ".agents" / "rules" / "safety.md").write_text(
            "---\ntrigger: always_on\n---\n\nRepo R1 safety rule.\n",
            encoding="utf-8",
        )
        (self.repo / ".agents" / "skills" / "shared-tool").mkdir(parents=True)
        (self.repo / ".agents" / "skills" / "shared-tool" / "SKILL.md").write_text(
            "---\nname: shared-tool\ndescription: 仓库覆盖版共享工具\n---\n\nRepo override body.\n",
            encoding="utf-8",
        )
        (self.repo / ".claude" / "skills" / "cc-audit").mkdir(parents=True)
        (self.repo / ".claude" / "skills" / "cc-audit" / "SKILL.md").write_text(
            "---\nname: cc-audit\ndescription: Claude 风格工作区技能\n---\n\nRun strict audit.\n",
            encoding="utf-8",
        )

        self.sub_proj = self.repo / "projects" / "Demo"
        self.sub_proj.mkdir(parents=True)

        # Fake parent repo above isolated chat sandbox to prove sandbox isolation
        self.outer_repo = self.root / "outer"
        (self.outer_repo / ".git").mkdir(parents=True)
        (self.outer_repo / ".agents" / "skills" / "forbidden-outer").mkdir(parents=True)
        (self.outer_repo / ".agents" / "skills" / "forbidden-outer" / "SKILL.md").write_text(
            "---\nname: forbidden-outer\ndescription: 不应泄漏到普通对话\n---\n",
            encoding="utf-8",
        )
        (self.outer_repo / ".agents" / "rules").mkdir(parents=True)
        (self.outer_repo / ".agents" / "rules" / "forbidden-rule.md").write_text(
            "---\ntrigger: always_on\n---\n\nForbidden outer rule.\n",
            encoding="utf-8",
        )
        self.runs_dir = self.outer_repo / "runtime" / "runs"
        self.runs_dir.mkdir(parents=True)

        self.ra_admin = self.root / "ra_admin"
        self.ra_admin.mkdir()
        self.tf = self.ra_admin / "threads.json"
        self.tf.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "threads": [
                        {
                            "name": "Demo",
                            "thread_type": "project",
                            "group": "EXP",
                            "conversation_id": "conv-ra-demo",
                            "cwd": str(self.sub_proj),
                            "active_harness": "codex",
                            "ledger_file": str(self.ra_admin / "ledgers" / "EXP__Demo.jsonl"),
                            "bindings": {"codex": {"session_id": "01a2557c-cdfa-7482-b78d-dd21a5628b6e"}},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.hcfg = self.ra_admin / "harnesses.json"
        self.hcfg.write_text(
            json.dumps(
                {
                    "workspace_root": str(self.repo),
                    "threads_file": str(self.tf),
                    "ledgers_dir": str(self.ra_admin / "ledgers"),
                    "profiles": {
                        "agy": {"driver": "agy", "binary": str(self.fake_agy)},
                        "codex": {"driver": "codex", "binary": str(self.fake_codex), "codex_home": str(self.root / "cx")},
                        "claude": {"driver": "claude_code", "binary": str(self.fake_claude), "claude_home": str(self.root / "cc")},
                        "kimi": {"driver": "kimi", "binary": str(self.fake_kimi), "kimi_home": str(self.root / "km")},
                    },
                }
            ),
            encoding="utf-8",
        )

        self.cfg = FlowForgeConfig(
            agy_executable=str(self.fake_agy),
            agy_data_dir=self.root / "agy_data",
            protocol_log_dir=self.root / "logs",
            runs_dir=self.runs_dir,
            plans_dir=self.root / "plans",
            skills_dir=self.global_skills,
            rules_dir=self.global_rules,
            threads_file=self.tf,
            ra_harness_config=self.hcfg,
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

    def test_discovery_precedence_config_and_wrapper_stripping(self) -> None:
        cfg_file = self.root / "cfg.yaml"
        cfg_file.write_text(f"paths:\n  skills_dir: {self.global_skills}\n", encoding="utf-8")
        loaded = load_config(cfg_file)
        self.assertEqual(loaded.skills_dir, self.global_skills)

        # Workspace skills override global skills on collision and scan .agents + .claude
        found = discover_skills(self.sub_proj, global_skills_dir=self.global_skills, isolated_cwd=False)
        by_name = {s.name: s for s in found}
        self.assertIn("cc-audit", by_name)
        self.assertEqual(by_name["cc-audit"].scope, "workspace")
        self.assertEqual(by_name["shared-tool"].scope, "workspace")
        self.assertEqual(by_name["shared-tool"].description, "仓库覆盖版共享工具")
        self.assertEqual(by_name["grill-me"].scope, "global")

        # Global-only copy retains bundled resources list
        global_only = discover_skills(None, global_skills_dir=self.global_skills)
        gmap = {s.name: s for s in global_only}
        self.assertEqual(gmap["shared-tool"].resources, ("references/guide.md",))

        # Isolated workspace MUST NOT walk up to outer .git
        sandbox_ws = self.outer_repo / "runtime" / "chats" / "workspaces" / "chat-iso-1"
        sandbox_ws.mkdir(parents=True)
        iso_skills = discover_skills(sandbox_ws, global_skills_dir=self.global_skills, isolated_cwd=True)
        iso_names = {s.name for s in iso_skills}
        self.assertNotIn("forbidden-outer", iso_names)
        self.assertIn("grill-me", iso_names)

        # Stripping wrappers preserves clean prompt
        raw = (
            "<ffa-ui-protocol>\ncard\n</ffa-ui-protocol>\n\n"
            "<ffa-skills-index>\n- cc-audit\n</ffa-skills-index>\n\n"
            '<ffa-skill-activation name="grill-me" scope="global" path="/tmp/SKILL.md">\nbody\n</ffa-skill-activation>\n\n'
            "/grill-me 梳理需求"
        )
        self.assertEqual(strip_ffa_ui_protocol(raw), "/grill-me 梳理需求")
        self.assertEqual(extract_user_request_text(f"<USER_REQUEST>\n{raw}\n</USER_REQUEST>"), "/grill-me 梳理需求")

    def test_cross_harness_dual_activation_channels_and_executor_skip(self) -> None:
        # 1. Automated executor (enable_skills=False, enable_ui_questions=False) remains untouched
        run_harness_turn(
            "codex",
            "/grill-me automated",
            conversation_id="01a2557c-cdfa-7482-b78d-dd21a5628b6e",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_skills=False,
            enable_ui_questions=False,
        )

        # 2. Codex interactive explicit /grill-me -> combines R1 + remaining skill index in developer_instructions + full activation body in prompt
        run_harness_turn(
            "codex",
            "/grill-me 设计跨引擎技能",
            conversation_id="01a2557c-cdfa-7482-b78d-dd21a5628b6e",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_ui_questions=True,
            enable_skills=True,
        )

        # 3. Claude interactive regular prompt -> implicit index goes via --append-system-prompt
        run_harness_turn(
            "claude",
            "帮我看下架构",
            conversation_id="11111111-1111-4111-8111-111111111111",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_ui_questions=True,
            enable_skills=True,
        )

        # 4. AGY interactive explicit /cc-audit -> --disable-slash-commands + <ffa-skills-index> + <ffa-skill-activation>
        run_harness_turn(
            "agy",
            "/cc-audit 审计代码",
            conversation_id="conv-agy-demo",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_ui_questions=True,
            enable_skills=True,
        )

        # 5. Kimi isolated chat -> sees ONLY global skills, NEVER outer repo skills
        iso_cwd = self.outer_repo / "runtime" / "chats" / "workspaces" / "chat-km-1"
        iso_cwd.mkdir(parents=True, exist_ok=True)
        run_harness_turn(
            "kimi",
            "/grill-me 新对话",
            conversation_id="session_km_1",
            cwd=iso_cwd,
            config=self.cfg,
            thread_entry={"name": "chat-km-1", "registry": "chat", "custom_cwd": False, "cwd": str(iso_cwd)},
            enable_ui_questions=True,
            enable_skills=True,
        )

        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 5)

        # Call 0: executor untouched
        self.assertEqual(calls[0]["prompt"], "/grill-me automated")

        # Call 1: Codex explicit /grill-me
        c1_args = " ".join(calls[1]["args"])
        self.assertIn("developer_instructions=", c1_args)
        self.assertIn("Repo R1 safety rule.", c1_args)
        self.assertIn("cc-audit", c1_args)
        self.assertIn("`grill-me` [global]", c1_args)  # D7: stable skills index preserves Codex KV-Cache
        self.assertNotIn("<ffa-skills-index>", calls[1]["prompt"])
        self.assertIn('<ffa-skill-activation name="grill-me"', calls[1]["prompt"])
        self.assertIn("Always ask one question at a time via ffa-question.", calls[1]["prompt"])
        self.assertIn("设计跨引擎技能", calls[1]["prompt"])
        self.assertNotIn("\n/grill-me ", calls[1]["prompt"])  # Guardrail #6: native slash stripped

        # Call 2: Claude implicit index via --append-system-prompt
        self.assertIn("--append-system-prompt", calls[2]["args"])
        asp = calls[2]["args"][calls[2]["args"].index("--append-system-prompt") + 1]
        self.assertIn("cc-audit", asp)
        self.assertIn("grill-me", asp)
        self.assertNotIn("<ffa-skills-index>", calls[2]["prompt"])

        # Call 3: AGY explicit /cc-audit
        self.assertIn("--disable-slash-commands", calls[3]["args"])
        self.assertIn("<ffa-skills-index>", calls[3]["prompt"])
        self.assertIn('<ffa-skill-activation name="cc-audit"', calls[3]["prompt"])
        self.assertIn("Run strict audit.", calls[3]["prompt"])

        # Call 4: Kimi isolated chat
        self.assertNotIn("forbidden-outer", calls[4]["prompt"])
        self.assertIn('<ffa-skill-activation name="grill-me"', calls[4]["prompt"])

    async def test_web_skills_api_session_toggle_isolation_and_fork(self) -> None:
        # 1. Draft mode endpoint (/api/skills)
        r_draft = await self.client.get("/api/skills")
        self.assertEqual(r_draft.status, 200)
        draft_data = await r_draft.json()
        draft_names = {s["name"] for s in draft_data["items"]}
        self.assertEqual(draft_names, {"grill-me", "shared-tool"})
        self.assertTrue(any(c["command"] == "/grill-me" and c["category"] == "skill" for c in draft_data["slash_commands"]))

        # 2. Create isolated General Chat and verify no outer workspace leakage
        chat = create_chat_thread(self.cfg, title="Isolated Chat", harness="agy")
        cid = chat["name"]
        r_chat_skills = await self.client.get(f"/api/conversations/{cid}/skills")
        self.assertEqual(r_chat_skills.status, 200)
        cs = await r_chat_skills.json()
        self.assertEqual(cs["session_key"], f"thread:{cid}")
        self.assertNotIn("forbidden-outer", {s["name"] for s in cs["items"]})
        self.assertEqual(cs["enabled_count"], cs["total_count"])

        # 3. PATCH disable `grill-me` on this session
        r_patch = await self.client.patch(
            f"/api/conversations/{cid}/skills",
            json={"skill": "grill-me", "enabled": False},
        )
        self.assertEqual(r_patch.status, 200)
        patched = await r_patch.json()
        self.assertTrue(patched["ok"])
        g_item = [s for s in patched["items"] if s["name"] == "grill-me"][0]
        self.assertFalse(g_item["enabled"])
        self.assertFalse(any(c["command"] == "/grill-me" for c in patched["slash_commands"]))

        # 4. When disabled, run_harness_turn must NOT activate /grill-me nor inject it in index
        run_harness_turn(
            "agy",
            "/grill-me 已被禁用",
            conversation_id=cid,
            cwd=Path(chat["cwd"]),
            config=self.cfg,
            thread_entry=chat,
            enable_ui_questions=True,
            enable_skills=True,
        )
        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 1)
        self.assertNotIn("<ffa-skill-activation", calls[0]["prompt"])
        self.assertNotIn("--disable-slash-commands", calls[0]["args"])
        injected_prefix = calls[0]["prompt"].rsplit("/grill-me 已被禁用", 1)[0]
        self.assertIn("shared-tool", injected_prefix)
        self.assertNotIn("grill-me", injected_prefix)

        # 5. Preferences persist by thread:<name> even when queried by another harness session_id
        r_ra = await self.client.patch(
            "/api/conversations/01a2557c-cdfa-7482-b78d-dd21a5628b6e/skills",
            json={"disabled_skills": ["cc-audit"]},
        )
        self.assertEqual(r_ra.status, 200)
        r_ra_check = await self.client.get("/api/conversations/Demo/skills")
        self.assertEqual(r_ra_check.status, 200)
        ra_items = {s["name"]: s["enabled"] for s in (await r_ra_check.json())["items"]}
        self.assertFalse(ra_items["cc-audit"])
        self.assertTrue(ra_items["grill-me"])

        # 6. Forking a general chat copies its disabled skills
        ledger_path = Path(chat["ledger_file"])
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text(
            json.dumps({"seq": 1, "turn_id": "t1", "origin_harness": "agy", "ts": "2026-12-09T00:00:00Z", "user_text": "hi", "assistant_text": "ok"}) + "\n",
            encoding="utf-8",
        )
        forked = fork_chat_thread(self.cfg, cid, up_to_seq=1, cwd_mode="empty")
        r_fork_sk = await self.client.get(f"/api/conversations/{forked['name']}/skills")
        self.assertEqual(r_fork_sk.status, 200)
        fork_items = {s["name"]: s["enabled"] for s in (await r_fork_sk.json())["items"]}
        self.assertFalse(fork_items["grill-me"])
        self.assertTrue(fork_items["shared-tool"])

        # 7. Invalid PATCH returns 400
        r_bad = await self.client.patch(f"/api/conversations/{cid}/skills", json={"enabled": "yes"})
        self.assertEqual(r_bad.status, 400)

    async def test_explicit_invocation_chaining_and_dynamic_agy_commands(self) -> None:
        # Mark grill-me as explicit and add an explicit plan skill + Kimi disableModelInvocation skill
        (self.global_skills / "grill-me" / "SKILL.md").write_text(
            "---\nname: grill-me\ndescription: 全局访谈\ninvocation: explicit\n---\n\nGrill body.\n",
            encoding="utf-8",
        )
        (self.global_skills / "plan").mkdir(exist_ok=True)
        (self.global_skills / "plan" / "SKILL.md").write_text(
            "---\nname: plan\ndescription: 三阶段规划\ninvocation: explicit\n---\n\nPlan body.\n",
            encoding="utf-8",
        )
        (self.global_skills / "cmd-only").mkdir(exist_ok=True)
        (self.global_skills / "cmd-only" / "SKILL.md").write_text(
            "---\nname: cmd-only\ndescription: Kimi 风格仅显式\ndisableModelInvocation: true\n---\n\nCmd body.\n",
            encoding="utf-8",
        )

        # 1. Explicit skills must NOT appear in implicit skill index
        run_harness_turn(
            "claude",
            "普通提问",
            conversation_id="11111111-1111-4111-8111-111111111111",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_ui_questions=True,
            enable_skills=True,
        )
        # 2. Leading multi-skill chain /plan /grill-me activates BOTH in order
        run_harness_turn(
            "agy",
            "/plan /grill-me 设计缓存层",
            conversation_id="conv-chain-1",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_ui_questions=True,
            enable_skills=True,
        )
        # 3. Leading /plan followed by path /etc/hosts only activates plan
        found = discover_skills(self.sub_proj, global_skills_dir=self.global_skills)
        path_match = match_explicit_skills("/plan /etc/hosts", found)
        self.assertEqual([s.name for s in path_match], ["plan"])

        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 2)

        asp = calls[0]["args"][calls[0]["args"].index("--append-system-prompt") + 1]
        self.assertIn("cc-audit", asp)
        self.assertNotIn("grill-me", asp)
        self.assertNotIn("`plan`", asp)
        self.assertNotIn("cmd-only", asp)

        self.assertIn("--disable-slash-commands", calls[1]["args"])
        p_agy = calls[1]["prompt"]
        idx_plan = p_agy.index('<ffa-skill-activation name="plan"')
        idx_grill = p_agy.index('<ffa-skill-activation name="grill-me"')
        self.assertLess(idx_plan, idx_grill)
        self.assertIn("Plan body.", p_agy)
        self.assertIn("Grill body.", p_agy)
        self.assertTrue(p_agy.endswith("/plan /grill-me 设计缓存层"))

        # 4. Dynamic AGY command filtering: codex hides /schedule, agy shows /schedule
        r_codex_slash = await self.client.get("/api/conversations/Demo/slash-commands?harness=codex")
        codex_cmds = {c["command"] for c in (await r_codex_slash.json())["items"]}
        self.assertIn("/plan", codex_cmds)
        self.assertNotIn("/schedule", codex_cmds)

        r_agy_slash = await self.client.get("/api/conversations/Demo/slash-commands?harness=agy")
        agy_cmds = {c["command"] for c in (await r_agy_slash.json())["items"]}
        self.assertIn("/plan", agy_cmds)
        self.assertIn("/schedule", agy_cmds)

        # 5. All 8 real repo built-in skills exist & are explicit
        real_skills = discover_skills(None, global_skills_dir=DEFAULT_SKILLS_DIR)
        real_map = {s.name: s for s in real_skills}
        expected_eight = {"grill-me", "plan", "review", "simplify", "learn", "debug", "goal", "boost"}
        self.assertTrue(expected_eight.issubset(real_map.keys()))
        for name in expected_eight:
            self.assertEqual(real_map[name].invocation, "explicit")
            self.assertEqual(real_map[name].scope, "global")

    async def test_cross_harness_rules_discovery_isolation_and_channels(self) -> None:
        cfg_file = self.root / "cfg_rules.yaml"
        cfg_file.write_text(f"paths:\n  rules_dir: {self.global_rules}\n", encoding="utf-8")
        loaded = load_config(cfg_file)
        self.assertEqual(loaded.rules_dir, self.global_rules)

        # Discovery: README ignored, workspace safety.md overrides global safety.md
        rules_ws = discover_rules(self.sub_proj, global_rules_dir=self.global_rules, isolated_cwd=False)
        by_name = {r.name: r for r in rules_ws}
        self.assertNotIn("README.md", by_name)
        self.assertEqual(by_name["safety.md"].scope, "workspace")
        self.assertIn("Repo R1 safety rule.", by_name["safety.md"].body)
        self.assertEqual(by_name["global-format.md"].scope, "global")

        # Real repo seed global rules load cleanly
        real_rules = discover_rules(None, global_rules_dir=DEFAULT_RULES_DIR)
        self.assertTrue(any(r.name == "markdown-rendering-safety.md" and r.scope == "global" for r in real_rules))
        self.assertTrue(any(r.name == "confirmation-options-safety.md" and r.scope == "global" for r in real_rules))

        # Per-harness channels:
        # 1. Automated executor skips global rules
        run_harness_turn(
            "kimi",
            "exec turn",
            conversation_id="exec-r-1",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_skills=False,
            enable_ui_questions=False,
        )
        # 2. AGY interactive: injects ONLY global rules in <ffa-rules> (no duplicate Repo R1)
        run_harness_turn(
            "agy",
            "hi agy",
            conversation_id="conv-r-agy",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_ui_questions=True,
            enable_skills=True,
        )
        # 3. Codex interactive: combines workspace R1 + global rule in developer_instructions (no <ffa-rules> in prompt)
        run_harness_turn(
            "codex",
            "hi codex",
            conversation_id="01a2557c-cdfa-7482-b78d-dd21a5628b6e",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_ui_questions=True,
            enable_skills=True,
        )
        # 4. Claude interactive: combines BOTH workspace + global rule in --append-system-prompt
        run_harness_turn(
            "claude",
            "hi claude",
            conversation_id="22222222-2222-4222-8222-222222222222",
            cwd=self.sub_proj,
            config=self.cfg,
            thread_entry={"name": "Demo", "registry": "ra", "cwd": str(self.sub_proj)},
            enable_ui_questions=True,
            enable_skills=True,
        )
        # 5. Kimi isolated chat: ONLY global rules, NEVER forbidden-outer rule
        iso_cwd = self.outer_repo / "runtime" / "chats" / "workspaces" / "chat-rule-iso"
        iso_cwd.mkdir(parents=True, exist_ok=True)
        run_harness_turn(
            "kimi",
            "hi iso kimi",
            conversation_id="session_r_iso",
            cwd=iso_cwd,
            config=self.cfg,
            thread_entry={"name": "chat-rule-iso", "registry": "chat", "custom_cwd": False, "cwd": str(iso_cwd)},
            enable_ui_questions=True,
            enable_skills=True,
        )

        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 5)

        self.assertEqual(calls[0]["prompt"], "exec turn")

        # AGY: only global-format.md in <ffa-rules>, no duplicate workspace safety.md
        self.assertIn("<ffa-rules>", calls[1]["prompt"])
        self.assertIn("Global markdown rule body.", calls[1]["prompt"])
        self.assertNotIn("Repo R1 safety rule.", calls[1]["prompt"])

        # Codex: developer_instructions has BOTH workspace R1 + global rule; prompt has NO <ffa-rules>
        c2_args = " ".join(calls[2]["args"])
        self.assertIn("Repo R1 safety rule.", c2_args)
        self.assertIn("Global markdown rule body.", c2_args)
        self.assertNotIn("<ffa-rules>", calls[2]["prompt"])

        # Claude: --append-system-prompt has BOTH workspace R1 + global rule
        asp = calls[3]["args"][calls[3]["args"].index("--append-system-prompt") + 1]
        self.assertIn("Repo R1 safety rule.", asp)
        self.assertIn("Global markdown rule body.", asp)
        self.assertNotIn("<ffa-rules>", calls[3]["prompt"])

        # Kimi isolated: has global rules, never outer forbidden rule
        self.assertIn("<ffa-rules>", calls[4]["prompt"])
        self.assertIn("Global markdown rule body.", calls[4]["prompt"])
        self.assertNotIn("Forbidden outer rule.", calls[4]["prompt"])

        # Stripping <ffa-rules>
        wrapped = "<ffa-rules>\nGlobal markdown rule body.\n</ffa-rules>\n\n你好"
        self.assertEqual(strip_ffa_ui_protocol(wrapped), "你好")
        self.assertEqual(extract_user_request_text(f"<USER_REQUEST>\n{wrapped}\n</USER_REQUEST>"), "你好")

        # Web endpoints expose rules & meta.rules_dir
        meta = await (await self.client.get("/api/meta")).json()
        self.assertEqual(meta["rules_dir"], str(self.global_rules))

        r_sk = await (await self.client.get("/api/conversations/Demo/skills")).json()
        self.assertEqual(r_sk["rules_dir"], str(self.global_rules))
        self.assertGreaterEqual(r_sk["rules_count"], 2)
        self.assertTrue(any(r["name"] == "global-format.md" and r["scope"] == "global" for r in r_sk["rules"]))
