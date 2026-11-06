"""Built-in defaults used when no local YAML settings are provided."""

from pathlib import Path
from zoneinfo import ZoneInfo


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOG_DIR = REPOSITORY_ROOT / "logs"
DEFAULT_HISTORY_DIR = REPOSITORY_ROOT / "runtime" / "history"
DEFAULT_APP_SERVER_SOCKET = (
    Path.home() / ".codex" / "app-server-control" / "app-server-control.sock"
)
DEFAULT_CODEX_EXECUTABLE = "codex"
LOG_TIMEZONE = ZoneInfo("Asia/Shanghai")
