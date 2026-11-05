from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
THREAD_ID = "00000000-0000-4000-8000-000000000001"


class PromptScriptIntegrationTests(unittest.TestCase):
    def test_new_module_entry_point_uses_existing_prompt_delivery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="flowforge-script-") as temporary:
            work = Path(temporary)
            history = work / "history"
            codex = work / "codex-test"
            codex.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "print(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            codex.chmod(0o755)
            prompt = "中文 prompt\n$HOME; $(echo literal)"
            environment = os.environ.copy()
            environment["PYTHONPATH"] = str(ROOT / "src")

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "flowforge.scripts.prompt",
                    "--thread",
                    THREAD_ID,
                    "--message",
                    prompt,
                    "--codex",
                    str(codex),
                    "--history-dir",
                    str(history),
                ],
                cwd=work,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(result.stdout),
                ["queue", "--thread", THREAD_ID, "--message", prompt],
            )
            records = [
                json.loads(line)
                for path in history.rglob("*.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([record["type"] for record in records], ["input", "delivery"])
            self.assertEqual(records[0]["message"], prompt)
            self.assertEqual(records[1]["returncode"], 0)


if __name__ == "__main__":
    unittest.main()
