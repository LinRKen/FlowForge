"""Built-in plan directory, arbitrary path plan I/O, and commit template helpers."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flowforge.defaults import LOG_TIMEZONE, REPOSITORY_ROOT
from flowforge.executor.plan import PlanError, validate_plan_mapping
from flowforge.executor.state import atomic_write_json

_PLAN_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_PROMPT_TEMPLATES_DIR = REPOSITORY_ROOT / "template" / "prompt"
_RENDER_SCRIPT = REPOSITORY_ROOT / "template" / "scripts" / "render_template.py"


def normalize_plan_name(name: str) -> str:
    """Validate and normalize a built-in plan filename (ensuring .json suffix)."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("计划名称不能为空。")
    cleaned = name.strip()
    if not cleaned.endswith(".json"):
        cleaned = f"{cleaned}.json"
    if cleaned in {".", ".."} or _PLAN_NAME_RE.fullmatch(cleaned) is None:
        raise ValueError("计划名称只能包含字母、数字、点、下划线和连字符，且不能包含路径分隔符。")
    return cleaned


def resolve_absolute_plan_path(raw_path: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("计划文件路径不能为空。")
    path = Path(raw_path.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError("外部计划文件必须使用 WSL2 绝对路径。")
    return path


def list_builtin_plans(plans_dir: Path, *, timezone: ZoneInfo = LOG_TIMEZONE) -> list[dict[str, Any]]:
    resolved = Path(plans_dir).expanduser()
    if not resolved.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in sorted(resolved.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file() or entry.suffix.lower() != ".json":
            continue
        stat = entry.stat()
        updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone).isoformat(timespec="seconds")
        valid = True
        unit_count = 0
        error: str | None = None
        try:
            raw = json.loads(entry.read_text(encoding="utf-8"))
            plan = validate_plan_mapping(raw)
            unit_count = len(plan.units)
        except Exception as exc:
            valid = False
            error = str(exc)
        items.append(
            {
                "name": entry.name,
                "path": str(entry),
                "unit_count": unit_count,
                "valid": valid,
                "error": error,
                "updated_at": updated_at,
            }
        )
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return items


def load_plan_file(
    plans_dir: Path,
    *,
    name: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    if bool(name) == bool(path):
        raise ValueError("请指定内置计划 name 或外部绝对路径 path（二选一）。")
    if name:
        norm_name = normalize_plan_name(name)
        target = Path(plans_dir).expanduser() / norm_name
        source_kind = "builtin"
    else:
        assert path is not None
        target = resolve_absolute_plan_path(path)
        norm_name = target.name
        source_kind = "path"

    if not target.is_file():
        raise FileNotFoundError(f"找不到计划文件：{target}")
    try:
        raw_text = target.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PlanError(f"无法解析计划文件 {target}: {exc}") from exc

    valid = True
    error: str | None = None
    try:
        validate_plan_mapping(raw)
    except PlanError as exc:
        valid = False
        error = str(exc)

    return {
        "source_kind": source_kind,
        "name": norm_name,
        "path": str(target),
        "raw": raw,
        "valid": valid,
        "error": error,
    }


def save_plan_file(
    plans_dir: Path,
    *,
    raw_plan: Any,
    name: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    if bool(name) == bool(path):
        raise ValueError("保存计划时请指定内置名称 name 或外部绝对路径 path（二选一）。")
    plan = validate_plan_mapping(raw_plan)
    if name:
        norm_name = normalize_plan_name(name)
        target = Path(plans_dir).expanduser() / norm_name
        source_kind = "builtin"
    else:
        assert path is not None
        target = resolve_absolute_plan_path(path)
        norm_name = target.name
        source_kind = "path"

    atomic_write_json(target, plan.raw)
    return {
        "source_kind": source_kind,
        "name": norm_name,
        "path": str(target),
        "unit_count": len(plan.units),
        "valid": True,
    }


def delete_builtin_plan(plans_dir: Path, name: str) -> None:
    norm_name = normalize_plan_name(name)
    target = Path(plans_dir).expanduser() / norm_name
    if not target.is_file():
        raise FileNotFoundError(f"找不到内置计划：{norm_name}")
    target.unlink()


def list_prompt_templates() -> list[dict[str, str]]:
    if not _PROMPT_TEMPLATES_DIR.is_dir():
        return []
    items: list[dict[str, str]] = []
    for entry in sorted(_PROMPT_TEMPLATES_DIR.glob("*.md")):
        items.append({"name": entry.stem, "path": str(entry)})
    return items


def render_prompt_template(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("模板名称不能为空。")
    cleaned = name.strip()
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError("无效的模板名称。")
    proc = subprocess.run(
        [sys.executable, str(_RENDER_SCRIPT), cleaned],
        cwd=str(REPOSITORY_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(proc.stderr.strip() or f"渲染模板失败：{cleaned}")
    return proc.stdout
