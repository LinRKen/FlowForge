from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flowforge.config import DEFAULT_CONFIG, DEFAULT_CONFIG_PATH, ConfigError, load_config
from flowforge.defaults import REPOSITORY_ROOT


class ConfigTests(unittest.TestCase):
    def load_text(self, text: str):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "config.yaml"
        path.write_text(text, encoding="utf-8")
        return load_config(path)

    def test_missing_default_file_uses_existing_defaults(self) -> None:
        missing = DEFAULT_CONFIG_PATH.with_name("missing-config-for-test.yaml")
        with patch("flowforge.config.DEFAULT_CONFIG_PATH", missing):
            self.assertEqual(load_config(), DEFAULT_CONFIG)

    def test_relative_paths_are_rooted_at_repository_and_tilde_is_expanded(self) -> None:
        config = self.load_text(
            "\n".join([
                "app_server:",
                '  socket: "~/.codex/test.sock"',
                "paths:",
                "  protocol_logs: local-logs",
                "  conversation_history: local-history",
                "timezone: UTC",
            ])
        )
        self.assertEqual(config.app_server_socket, Path.home() / ".codex/test.sock")
        self.assertEqual(config.protocol_log_dir, REPOSITORY_ROOT / "local-logs")
        self.assertEqual(config.conversation_history_dir, REPOSITORY_ROOT / "local-history")
        self.assertEqual(config.timezone.key, "UTC")

    def test_absolute_paths_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = self.load_text(
                "\n".join([
                    "paths:",
                    f"  protocol_logs: {root / 'logs'}",
                    f"  conversation_history: {root / 'history'}",
                ])
            )
        self.assertEqual(config.protocol_log_dir, root / "logs")
        self.assertEqual(config.conversation_history_dir, root / "history")

    def test_rejects_invalid_yaml_unknown_keys_and_invalid_values(self) -> None:
        cases = (
            (["codex: ["], "cannot read configuration"),
            (["unexpected: true"], "unknown top-level"),
            (["codex:", "  executable: ''"], "codex.executable"),
            (["timezone: Mars/Olympus"], "unknown timezone"),
            (["paths:", "  protocol_logs: 42"], "paths.protocol_logs"),
        )
        for lines, message in cases:
            with self.subTest(lines=lines), self.assertRaisesRegex(ConfigError, message):
                self.load_text("\n".join(lines))

    def test_explicit_missing_config_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ConfigError, "does not exist"):
                load_config(Path(temporary) / "missing.yaml")


if __name__ == "__main__":
    unittest.main()
