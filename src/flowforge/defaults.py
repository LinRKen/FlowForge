"""Built-in defaults used when no local YAML settings are provided."""

from pathlib import Path
from zoneinfo import ZoneInfo


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOG_DIR = REPOSITORY_ROOT / "logs"
DEFAULT_RUNS_DIR = REPOSITORY_ROOT / "runtime" / "runs"
DEFAULT_AGY_DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"
DEFAULT_AGY_EXECUTABLE = "agy"
LOG_TIMEZONE = ZoneInfo("Asia/Shanghai")
