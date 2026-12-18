"""Read-only helpers to list local agy conversations and available models."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from typing import Any

from flowforge.agy.runner import resolve_agy_executable
from flowforge.config import FlowForgeConfig

_CONV_LINE_RE = re.compile(
    r"^([A-Za-z0-9._-]+)\s+(\S+\s+\S+)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(\S+)\s*(.*)$"
)
_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_MODELS_CACHE_TTL_SEC = 300.0


def clear_models_cache() -> None:
    """Clear in-memory `agy models` cache."""
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE.clear()


def list_conversations(config: FlowForgeConfig, *, timeout: float = 10.0) -> dict[str, Any]:
    """Run `agy conversations list` and parse rows into structured dicts."""
    try:
        exe = resolve_agy_executable(config.agy_executable)
        proc = subprocess.run(
            [exe, "conversations", "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"items": [], "error": str(exc)}

    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        return {"items": [], "error": err}

    items: list[dict[str, str]] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("Saved conversations:") or line.startswith("ID "):
            continue
        match = _CONV_LINE_RE.match(line)
        if match is None:
            continue
        items.append(
            {
                "id": match.group(1),
                "size": match.group(2),
                "modified": match.group(3),
                "status": match.group(4),
                "title": match.group(5).strip(),
            }
        )
    return {"items": items, "error": None}


def list_models(
    config: FlowForgeConfig,
    *,
    timeout: float = 10.0,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Run `agy models` and return available model slugs and labels (with 5m TTL cache)."""
    try:
        exe = resolve_agy_executable(config.agy_executable)
    except (OSError, ValueError) as exc:
        return {"items": [], "error": str(exc)}

    cache_key = str(exe)
    if not force_refresh:
        with _MODELS_CACHE_LOCK:
            cached = _MODELS_CACHE.get(cache_key)
            if cached is not None:
                ts, payload = cached
                if time.monotonic() - ts < _MODELS_CACHE_TTL_SEC:
                    return {
                        "items": [dict(x) for x in payload.get("items", [])],
                        "error": payload.get("error"),
                    }

    try:
        proc = subprocess.run(
            [exe, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"items": [], "error": str(exc)}

    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        return {"items": [], "error": err}

    items: list[dict[str, str]] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("Fetching "):
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2:
            items.append({"slug": parts[0].strip(), "label": parts[1].strip()})
        else:
            tokens = line.split(None, 1)
            if tokens:
                items.append({"slug": tokens[0], "label": tokens[1] if len(tokens) > 1 else tokens[0]})
    result = {"items": items, "error": None}
    if items:
        with _MODELS_CACHE_LOCK:
            _MODELS_CACHE[cache_key] = (
                time.monotonic(),
                {"items": [dict(x) for x in items], "error": None},
            )
    return result
