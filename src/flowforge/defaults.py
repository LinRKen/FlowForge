"""Built-in defaults used when no local YAML settings are provided."""

from pathlib import Path
from zoneinfo import ZoneInfo


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOG_DIR = REPOSITORY_ROOT / "logs"
DEFAULT_RUNS_DIR = REPOSITORY_ROOT / "runtime" / "runs"
DEFAULT_PLANS_DIR = REPOSITORY_ROOT / "runtime" / "plans"
DEFAULT_SKILLS_DIR = REPOSITORY_ROOT / "skills"
DEFAULT_RULES_DIR = REPOSITORY_ROOT / "rules"
DEFAULT_AGY_DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"
DEFAULT_AGY_EXECUTABLE = "agy"
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8765
LOG_TIMEZONE = ZoneInfo("Asia/Shanghai")
