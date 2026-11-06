"""Load and validate FlowForge's local YAML configuration."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from flowforge.defaults import (
    DEFAULT_APP_SERVER_SOCKET,
    DEFAULT_CODEX_EXECUTABLE,
    DEFAULT_HISTORY_DIR,
    DEFAULT_LOG_DIR,
    LOG_TIMEZONE,
    REPOSITORY_ROOT,
)


DEFAULT_CONFIG_PATH = REPOSITORY_ROOT / "config.yaml"


class ConfigError(ValueError):
    """The FlowForge YAML configuration is invalid or cannot be read."""


@dataclass(frozen=True)
class FlowForgeConfig:
    codex_executable: str = DEFAULT_CODEX_EXECUTABLE
    app_server_socket: Path = DEFAULT_APP_SERVER_SOCKET
    protocol_log_dir: Path = DEFAULT_LOG_DIR
    conversation_history_dir: Path = DEFAULT_HISTORY_DIR
    timezone: ZoneInfo = LOG_TIMEZONE


DEFAULT_CONFIG = FlowForgeConfig()


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ConfigError(f"{name} must be a YAML mapping")
    return value


def _check_keys(value: dict[str, Any], allowed: set[str], name: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ConfigError(f"unknown {name} setting(s): {', '.join(unknown)}")


def _path(value: Any, name: str, default: Path) -> Path:
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty path string")
    path = Path(value).expanduser()
    return path if path.is_absolute() else REPOSITORY_ROOT / path


def load_config(path: Path | str | None = None) -> FlowForgeConfig:
    """Load config.yaml, falling back to built-in defaults when it is absent.

    Relative paths are anchored at the FlowForge repository root, regardless
    of the process's current working directory.
    """
    config_path = Path(path).expanduser() if path is not None else DEFAULT_CONFIG_PATH
    if not config_path.is_absolute():
        config_path = config_path.resolve()
    try:
        with config_path.open("r", encoding="utf-8") as source:
            raw = yaml.safe_load(source)
    except FileNotFoundError:
        if path is not None:
            raise ConfigError(f"configuration file does not exist: {config_path}")
        return DEFAULT_CONFIG
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read configuration file {config_path}: {exc}") from exc

    if raw is None:
        raw = {}
    root = _mapping(raw, "configuration")
    _check_keys(root, {"codex", "app_server", "paths", "timezone"}, "top-level")

    codex = _mapping(root.get("codex", {}), "codex")
    _check_keys(codex, {"executable"}, "codex")
    executable = codex.get("executable", DEFAULT_CODEX_EXECUTABLE)
    if not isinstance(executable, str) or not executable.strip():
        raise ConfigError("codex.executable must be a non-empty string")

    app_server = _mapping(root.get("app_server", {}), "app_server")
    _check_keys(app_server, {"socket"}, "app_server")
    socket_path = _path(app_server.get("socket"), "app_server.socket", DEFAULT_APP_SERVER_SOCKET)

    paths = _mapping(root.get("paths", {}), "paths")
    _check_keys(paths, {"protocol_logs", "conversation_history"}, "paths")
    log_dir = _path(paths.get("protocol_logs"), "paths.protocol_logs", DEFAULT_LOG_DIR)
    history_dir = _path(
        paths.get("conversation_history"),
        "paths.conversation_history",
        DEFAULT_HISTORY_DIR,
    )

    timezone_name = root.get("timezone", LOG_TIMEZONE.key)
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise ConfigError("timezone must be a non-empty IANA timezone name")
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"unknown timezone: {timezone_name}") from exc

    return FlowForgeConfig(
        codex_executable=executable,
        app_server_socket=socket_path,
        protocol_log_dir=log_dir,
        conversation_history_dir=history_dir,
        timezone=timezone,
    )
