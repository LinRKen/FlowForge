from __future__ import annotations

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from flowforge.scripts.prompt import main as prompt_main


class PromptScriptTests(unittest.TestCase):
    def test_cli_sends_prompt_and_emits_json_with_config_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "conv = args[args.index('--conversation') + 1]\n"
                "mode = args[args.index('--mode') + 1] if '--mode' in args else None\n"
                "print(json.dumps({'event': 'init', 'conversation_id': conv}), flush=True)\n"
                "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 0, 'step_type': 'user_input', 'state': 'DONE'}}), flush=True)\n"
                "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': f'mode={mode}'}}), flush=True)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)

            cfg = root / "config.yaml"
            cfg.write_text(
                f"""
agy:
  executable: "{fake_agy}"
  mode: auto
paths:
  protocol_logs: "{root / 'logs'}"
""",
                encoding="utf-8",
            )

            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = prompt_main(
                    [
                        "--config",
                        str(cfg),
                        "--conversation",
                        "conv-cli-1",
                        "--cwd",
                        str(root),
                        "--message",
                        "hello",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["outcome"], "completed")
            self.assertEqual(payload["response_text"], "mode=auto")
