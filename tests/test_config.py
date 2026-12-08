from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import flowforge.config as config_mod
from flowforge.config import ConfigError, DEFAULT_CONFIG, load_config, parse_duration_seconds
from flowforge.defaults import (
    DEFAULT_AGY_DATA_DIR,
    DEFAULT_AGY_EXECUTABLE,
    DEFAULT_LOG_DIR,
    DEFAULT_PLANS_DIR,
    DEFAULT_RUNS_DIR,
    DEFAULT_WEB_HOST,
    DEFAULT_WEB_PORT,
    REPOSITORY_ROOT,
)


class ConfigTests(unittest.TestCase):
    def test_missing_default_file_uses_existing_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(config_mod, "DEFAULT_CONFIG_PATH", Path(tmpdir) / "missing.yaml"):
                config = load_config()
        self.assertEqual(config.agy_executable, DEFAULT_AGY_EXECUTABLE)
        self.assertEqual(config.agy_data_dir, DEFAULT_AGY_DATA_DIR)
        self.assertIsNone(config.agy_mode)
        self.assertIsNone(config.agy_model)
        self.assertFalse(config.dangerously_skip_permissions)
        self.assertIsNone(config.print_timeout)
        self.assertIsNone(config.agy_warn_after)
        self.assertEqual(config.protocol_log_dir, DEFAULT_LOG_DIR)
        self.assertEqual(config.runs_dir, DEFAULT_RUNS_DIR)
        self.assertEqual(config.plans_dir, DEFAULT_PLANS_DIR)
        self.assertEqual(config.web_host, DEFAULT_WEB_HOST)
        self.assertEqual(config.web_port, DEFAULT_WEB_PORT)
        self.assertEqual(config.timezone, ZoneInfo("Asia/Shanghai"))
        self.assertEqual(config, DEFAULT_CONFIG)

    def test_explicit_missing_config_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "missing.yaml"
            with self.assertRaises(ConfigError):
                load_config(missing)

    def test_relative_paths_are_rooted_at_repository_and_tilde_is_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.yaml"
            cfg_path.write_text(
                """
agy:
  executable: /opt/bin/agy
  data_dir: "~/.gemini/custom-agy"
  mode: auto
  model: gemini-4-hydrogen-low
  dangerously_skip_permissions: true
  print_timeout: null
  warn_after: "15m"
paths:
  protocol_logs: custom_logs
  runs: custom_runs
  plans: custom_plans
web:
  host: 127.0.0.1
  port: 9001
timezone: UTC
""",
                encoding="utf-8",
            )
            config = load_config(cfg_path)
            self.assertEqual(config.agy_executable, "/opt/bin/agy")
            self.assertEqual(config.agy_data_dir, Path.home() / ".gemini" / "custom-agy")
            self.assertEqual(config.agy_mode, "auto")
            self.assertEqual(config.agy_model, "gemini-4-hydrogen-low")
            self.assertTrue(config.dangerously_skip_permissions)
            self.assertIsNone(config.print_timeout)
            self.assertEqual(config.agy_warn_after, "15m")
            self.assertEqual(config.protocol_log_dir, REPOSITORY_ROOT / "custom_logs")
            self.assertEqual(config.runs_dir, REPOSITORY_ROOT / "custom_runs")
            self.assertEqual(config.plans_dir, REPOSITORY_ROOT / "custom_plans")
            self.assertEqual(config.web_host, "127.0.0.1")
            self.assertEqual(config.web_port, 9001)
            self.assertEqual(config.timezone, ZoneInfo("UTC"))

    def test_absolute_paths_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_path = root / "config.yaml"
            cfg_path.write_text(
                f"""
paths:
  protocol_logs: "{root / 'logs'}"
  runs: "{root / 'runs'}"
""",
                encoding="utf-8",
            )
            config = load_config(cfg_path)
            self.assertEqual(config.protocol_log_dir, root / "logs")
            self.assertEqual(config.runs_dir, root / "runs")

    def test_rejects_invalid_yaml_unknown_keys_and_invalid_values(self) -> None:
        bad_configs = [
            "unknown_top: 1",
            "agy:\n  unknown_key: 1",
            "agy:\n  mode: default",
            "agy:\n  dangerously_skip_permissions: 'yes'",
            "agy:\n  executable: ''",
            "paths:\n  protocol_logs: ''",
            "timezone: Not/A_Real_Zone",
            "agy: [not, a, mapping]",
            "invalid: yaml: [",
            "web:\n  port: 0",
            "web:\n  port: 70000",
            "web:\n  port: true",
            "web:\n  host: ''",
            "agy:\n  warn_after: 'invalid-time'",
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx, content in enumerate(bad_configs):
                p = Path(tmpdir) / f"bad_{idx}.yaml"
                p.write_text(content, encoding="utf-8")
                with self.subTest(idx=idx, content=content):
                    with self.assertRaises(ConfigError):
                        load_config(p)

    def test_parse_duration_seconds(self) -> None:
        self.assertIsNone(parse_duration_seconds(None))
        self.assertIsNone(parse_duration_seconds(""))
        self.assertIsNone(parse_duration_seconds("0s"))
        self.assertEqual(parse_duration_seconds("15m"), 900.0)
        self.assertEqual(parse_duration_seconds("1h30m"), 5400.0)
        self.assertAlmostEqual(parse_duration_seconds("0.2s") or 0.0, 0.2)
        with self.assertRaises(ConfigError):
            parse_duration_seconds("abc")
