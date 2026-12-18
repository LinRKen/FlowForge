from __future__ import annotations

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from flowforge.config import FlowForgeConfig
from flowforge.interfaces.transcript import extract_user_request_text
from flowforge.runners import run_harness_turn
from flowforge.runners.ui_protocol import augment_prompt_for_ffa_ui, is_grill_me_prompt, strip_ffa_ui_protocol


def _write_fake_agy(path: Path, calls_log: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "prompt = args[args.index('-p') + 1]\n"
        "conv = args[args.index('--conversation') + 1] if '--conversation' in args else None\n"
        f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'harness': 'agy', 'args': args, 'conv': conv, 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
        "sid = conv or '11111111-2222-3333-4444-555555555555'\n"
        "print(json.dumps({'event': 'init', 'conversation_id': sid}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': sid, 'status': 'SUCCESS', 'response': 'OK'}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _write_fake_codex(path: Path, calls_log: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "prompt = args[-1]\n"
        "conv = args[-2]\n"
        f"with open({repr(str(calls_log))}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'harness': 'codex', 'args': args[:-2], 'conv': conv, 'prompt': prompt}, ensure_ascii=False) + '\\n')\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': conv}), flush=True)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'id': 'm1', 'text': 'OK'}}), flush=True)\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 5, 'output_tokens': 2}}), flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class UiQuestionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.calls_log = self.root / "calls.jsonl"
        self.fake_agy = _write_fake_agy(self.root / "fake_agy.py", self.calls_log)
        self.fake_codex = _write_fake_codex(self.root / "fake_codex.py", self.calls_log)

        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.ra_admin = self.root / "ra_admin"
        self.ra_admin.mkdir()
        self.tf = self.ra_admin / "threads.json"
        self.tf.write_text(json.dumps({"schema_version": 2, "threads": []}), encoding="utf-8")
        self.hcfg = self.ra_admin / "harnesses.json"
        self.hcfg.write_text(
            json.dumps(
                {
                    "workspace_root": str(self.ws),
                    "threads_file": str(self.tf),
                    "ledgers_dir": str(self.ra_admin / "ledgers"),
                    "profiles": {
                        "agy": {"driver": "agy", "binary": str(self.fake_agy)},
                        "codex": {"driver": "codex", "binary": str(self.fake_codex), "codex_home": str(self.root / "cx")},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.cfg = FlowForgeConfig(
            agy_executable=str(self.fake_agy),
            agy_data_dir=self.root / "agy_data",
            protocol_log_dir=self.root / "logs",
            runs_dir=self.root / "runs",
            plans_dir=self.root / "plans",
            threads_file=self.tf,
            ra_harness_config=self.hcfg,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_augment_prompt_and_transcript_strip(self) -> None:
        self.assertTrue(is_grill_me_prompt("/grill-me 梳理方案"))
        self.assertTrue(is_grill_me_prompt("  /GRILL-ME"))
        self.assertFalse(is_grill_me_prompt("普通提问 /grill-me"))

        grill_prompt, dis_grill = augment_prompt_for_ffa_ui("/grill-me 梳理需求", harness="codex")
        self.assertTrue(dis_grill)
        self.assertIn("<ffa-ui-protocol>", grill_prompt)
        self.assertIn("ffa-question", grill_prompt)
        self.assertIn("NEVER call the built-in `ask_question`", grill_prompt)
        self.assertTrue(grill_prompt.endswith("/grill-me 梳理需求"))
        self.assertEqual(strip_ffa_ui_protocol(grill_prompt), "/grill-me 梳理需求")

        reg_prompt, dis_reg = augment_prompt_for_ffa_ui("帮我看下报错", harness="agy")
        self.assertFalse(dis_reg)
        self.assertIn("<ffa-ui-protocol>", reg_prompt)
        self.assertIn("ffa-question", reg_prompt)
        self.assertTrue(reg_prompt.endswith("帮我看下报错"))

        wrapped_user_req = f"<USER_REQUEST>\n{grill_prompt}\n</USER_REQUEST>"
        self.assertEqual(extract_user_request_text(wrapped_user_req), "/grill-me 梳理需求")

    def test_run_harness_turn_ui_questions_flag(self) -> None:
        # 1. Automated/executor default (enable_ui_questions=False) leaves prompt untouched
        run_harness_turn(
            "agy",
            "/grill-me 自动化",
            conversation_id="conv-exec-1",
            cwd=self.ws,
            config=self.cfg,
        )
        # 2. Interactive workbench /grill-me on AGY disables slash commands & injects protocol
        run_harness_turn(
            "agy",
            "/grill-me 梳理 TPAMI",
            conversation_id="conv-ui-1",
            cwd=self.ws,
            config=self.cfg,
            enable_ui_questions=True,
        )
        # 3. Interactive workbench regular message on AGY does NOT pass --disable-slash-commands
        run_harness_turn(
            "agy",
            "普通提问",
            conversation_id="conv-ui-2",
            cwd=self.ws,
            config=self.cfg,
            enable_ui_questions=True,
        )
        # 4. Interactive workbench /grill-me on Codex injects <ffa-ui-protocol>
        run_harness_turn(
            "codex",
            "/grill-me Codex 访谈",
            conversation_id="01a2557c-cdfa-7482-b78d-dd21a5628b6e",
            cwd=self.ws,
            config=self.cfg,
            enable_ui_questions=True,
        )

        calls = [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 4)

        self.assertEqual(calls[0]["prompt"], "/grill-me 自动化")
        self.assertNotIn("--disable-slash-commands", calls[0]["args"])

        self.assertIn("--disable-slash-commands", calls[1]["args"])
        self.assertIn("<ffa-ui-protocol>", calls[1]["prompt"])
        self.assertIn("```ffa-question", calls[1]["prompt"])

        self.assertNotIn("--disable-slash-commands", calls[2]["args"])
        self.assertIn("<ffa-ui-protocol>", calls[2]["prompt"])

        self.assertEqual(calls[3]["harness"], "codex")
        c3_args = " ".join(calls[3]["args"])
        self.assertIn("<ffa-ui-protocol>", c3_args)
        self.assertIn("```ffa-question", c3_args)
