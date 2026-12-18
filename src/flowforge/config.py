"""Load and validate FlowForge-agy's local YAML configuration."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from flowforge.defaults import (
    DEFAULT_AGY_DATA_DIR,
    DEFAULT_AGY_EXECUTABLE,
    DEFAULT_LOG_DIR,
    DEFAULT_PLANS_DIR,
    DEFAULT_RULES_DIR,
    DEFAULT_RUNS_DIR,
    DEFAULT_SKILLS_DIR,
    DEFAULT_WEB_HOST,
    DEFAULT_WEB_PORT,
    LOG_TIMEZONE,
    REPOSITORY_ROOT,
)


DEFAULT_CONFIG_PATH = REPOSITORY_ROOT / "config.yaml"
ALLOWED_AGY_MODES = frozenset({"accept-edits", "auto", "plan"})
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([hms])")
_DURATION_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0}


class ConfigError(ValueError):
    """The FlowForge-agy YAML configuration is invalid or cannot be read."""


def parse_duration_seconds(spec: str | None) -> float | None:
    """Parse duration strings such as '15m', '900s', '1h30m', '0.5s' into seconds."""
    if spec is None:
        return None
    if not isinstance(spec, str):
        raise ConfigError("duration must be a string or null")
    cleaned = spec.strip()
    if not cleaned:
        return None
    total = 0.0
    pos = 0
    for match in _DURATION_TOKEN_RE.finditer(cleaned):
        if match.start() != pos:
            raise ConfigError(f"invalid duration format: {spec!r}")
        total += float(match.group(1)) * _DURATION_UNIT_SECONDS[match.group(2)]
        pos = match.end()
    if pos != len(cleaned) or pos == 0:
        raise ConfigError(f"invalid duration format: {spec!r}")
    return total if total > 0 else None


@dataclass(frozen=True)
class FlowForgeConfig:
    agy_executable: str = DEFAULT_AGY_EXECUTABLE
    agy_data_dir: Path = DEFAULT_AGY_DATA_DIR
    agy_mode: str | None = None
    agy_model: str | None = None
    dangerously_skip_permissions: bool = False
    print_timeout: str | None = None
    agy_warn_after: str | None = None
    protocol_log_dir: Path = DEFAULT_LOG_DIR
    runs_dir: Path = DEFAULT_RUNS_DIR
    plans_dir: Path = DEFAULT_PLANS_DIR
    skills_dir: Path = DEFAULT_SKILLS_DIR
    rules_dir: Path = DEFAULT_RULES_DIR
    threads_file: Path | None = None
    ra_harness_config: Path | None = None
    ra_thread_bin: Path | None = None
    web_host: str = DEFAULT_WEB_HOST
    web_port: int = DEFAULT_WEB_PORT
    timezone: ZoneInfo = LOG_TIMEZONE
    plugins: tuple[Path, ...] = ()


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


def _optional_path(value: Any, name: str) -> Path | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be null or a non-empty path string")
    path = Path(value).expanduser()
    return path if path.is_absolute() else REPOSITORY_ROOT / path


def _optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be null or a non-empty string")
    return value.strip()


def load_config(path: Path | str | None = None) -> FlowForgeConfig:
    """Load config.yaml, falling back to built-in defaults when it is absent.

    Relative paths are anchored at the FlowForge-agy repository root, regardless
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
    _check_keys(root, {"agy", "paths", "ra", "web", "timezone", "plugins"}, "top-level")

    agy = _mapping(root.get("agy", {}), "agy")
    _check_keys(
        agy,
        {
            "executable",
            "data_dir",
            "mode",
            "model",
            "dangerously_skip_permissions",
            "print_timeout",
            "warn_after",
        },
        "agy",
    )
    executable = agy.get("executable", DEFAULT_AGY_EXECUTABLE)
    if not isinstance(executable, str) or not executable.strip():
        raise ConfigError("agy.executable must be a non-empty string")
    agy_data_dir = _path(agy.get("data_dir"), "agy.data_dir", DEFAULT_AGY_DATA_DIR)

    agy_mode = _optional_str(agy.get("mode"), "agy.mode")
    if agy_mode is not None and agy_mode not in ALLOWED_AGY_MODES:
        allowed_list = ", ".join(sorted(ALLOWED_AGY_MODES))
        raise ConfigError(f"agy.mode must be one of {allowed_list} or null")

    agy_model = _optional_str(agy.get("model"), "agy.model")

    skip_perms = agy.get("dangerously_skip_permissions", False)
    if not isinstance(skip_perms, bool):
        raise ConfigError("agy.dangerously_skip_permissions must be a boolean")

    print_timeout = _optional_str(agy.get("print_timeout"), "agy.print_timeout")
    warn_after = _optional_str(agy.get("warn_after"), "agy.warn_after")
    if warn_after is not None:
        parse_duration_seconds(warn_after)

    paths = _mapping(root.get("paths", {}), "paths")
    _check_keys(paths, {"protocol_logs", "runs", "plans", "threads_file", "skills_dir", "rules_dir"}, "paths")
    log_dir = _path(paths.get("protocol_logs"), "paths.protocol_logs", DEFAULT_LOG_DIR)
    runs_dir = _path(paths.get("runs"), "paths.runs", DEFAULT_RUNS_DIR)
    plans_dir = _path(paths.get("plans"), "paths.plans", DEFAULT_PLANS_DIR)
    skills_dir = _path(paths.get("skills_dir"), "paths.skills_dir", DEFAULT_SKILLS_DIR)
    rules_dir = _path(paths.get("rules_dir"), "paths.rules_dir", DEFAULT_RULES_DIR)
    threads_file = _optional_path(paths.get("threads_file"), "paths.threads_file")

    ra_cfg = _mapping(root.get("ra", {}), "ra")
    _check_keys(ra_cfg, {"harness_config", "thread_bin"}, "ra")
    ra_harness_config = _optional_path(ra_cfg.get("harness_config"), "ra.harness_config")
    ra_thread_bin = _optional_path(ra_cfg.get("thread_bin"), "ra.thread_bin")

    web_cfg = _mapping(root.get("web", {}), "web")
    _check_keys(web_cfg, {"host", "port"}, "web")
    web_host = web_cfg.get("host", DEFAULT_WEB_HOST)
    if not isinstance(web_host, str) or not web_host.strip():
        raise ConfigError("web.host must be a non-empty string")
    web_port = web_cfg.get("port", DEFAULT_WEB_PORT)
    if not isinstance(web_port, int) or isinstance(web_port, bool) or not (1 <= web_port <= 65535):
        raise ConfigError("web.port must be an integer between 1 and 65535")

    timezone_name = root.get("timezone", LOG_TIMEZONE.key)
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise ConfigError("timezone must be a non-empty IANA timezone name")
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"unknown timezone: {timezone_name!r}") from exc

    raw_plugins = root.get("plugins", [])
    if raw_plugins is None:
        raw_plugins = []
    if not isinstance(raw_plugins, list):
        raise ConfigError("plugins must be a list of directory paths")
    plugin_paths: list[Path] = []
    for idx, item in enumerate(raw_plugins):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"plugins[{idx}] must be a non-empty path string")
        p = Path(item.strip()).expanduser()
        plugin_paths.append(p if p.is_absolute() else (REPOSITORY_ROOT / p).resolve())

    return FlowForgeConfig(
        agy_executable=executable.strip(),
        agy_data_dir=agy_data_dir,
        agy_mode=agy_mode,
        agy_model=agy_model,
        dangerously_skip_permissions=skip_perms,
        print_timeout=print_timeout,
        agy_warn_after=warn_after,
        protocol_log_dir=log_dir,
        runs_dir=runs_dir,
        plans_dir=plans_dir,
        skills_dir=skills_dir,
        rules_dir=rules_dir,
        threads_file=threads_file,
        ra_harness_config=ra_harness_config,
        ra_thread_bin=ra_thread_bin,
        web_host=web_host.strip(),
        web_port=web_port,
        timezone=timezone,
        plugins=tuple(plugin_paths),
    )
