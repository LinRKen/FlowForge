"""Load and strictly validate FlowForge-agy 8-key JSON plans."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

UNIT_KEYS = (
    "id",
    "scope",
    "source_branch",
    "target_branch",
    "caption",
    "prompt",
    "script",
    "note",
)
_UNIT_KEY_SET = frozenset(UNIT_KEYS)


class PlanError(ValueError):
    """The JSON plan file does not conform to the FlowForge-agy schema."""


@dataclass(frozen=True)
class PlanUnit:
    id: int
    scope: str | None
    source_branch: str | None
    target_branch: str | None
    caption: str
    prompt: str | None
    script: str | None
    note: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "scope": self.scope,
            "source_branch": self.source_branch,
            "target_branch": self.target_branch,
            "caption": self.caption,
            "prompt": self.prompt,
            "script": self.script,
            "note": self.note,
        }


@dataclass(frozen=True)
class ExecutionPlan:
    units: tuple[PlanUnit, ...]
    raw: dict[str, Any]

    def index_of_id(self, unit_id: int) -> int:
        for idx, unit in enumerate(self.units):
            if unit.id == unit_id:
                return idx
        raise PlanError(f"计划中不存在 id={unit_id} 的单元。")

    def unit_by_id(self, unit_id: int) -> PlanUnit:
        return self.units[self.index_of_id(unit_id)]


def _optional_str(value: Any, field: str, unit_desc: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"{unit_desc}.{field} 必须为非空字符串或 null")
    return value


def _required_str(value: Any, field: str, unit_desc: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"{unit_desc}.{field} 必须为非空字符串")
    return value


def validate_plan_mapping(raw: Any) -> ExecutionPlan:
    """Validate an already-parsed JSON object as an ExecutionPlan."""
    if not isinstance(raw, dict):
        raise PlanError("计划文件顶层必须是 JSON 对象。")
    if set(raw.keys()) != {"units"}:
        extra = sorted(set(raw.keys()) - {"units"})
        if "units" not in raw:
            raise PlanError("计划文件顶层缺少 units 数组。")
        raise PlanError(f"计划文件顶层不允许额外字段：{', '.join(extra)}")

    units_raw = raw["units"]
    if not isinstance(units_raw, list) or not units_raw:
        raise PlanError("units 必须为非空数组。")

    seen_ids: set[int] = set()
    units: list[PlanUnit] = []
    for pos, item in enumerate(units_raw):
        unit_desc = f"units[{pos}]"
        if not isinstance(item, dict):
            raise PlanError(f"{unit_desc} 必须是 JSON 对象。")

        keys = set(item.keys())
        if keys != _UNIT_KEY_SET:
            missing = [k for k in UNIT_KEYS if k not in keys]
            extra = sorted(keys - _UNIT_KEY_SET)
            parts = []
            if missing:
                parts.append(f"缺少字段 {', '.join(missing)}")
            if extra:
                parts.append(f"存在未允许字段 {', '.join(extra)}")
            raise PlanError(f"{unit_desc} 必须严格包含约定 8 个键（{'; '.join(parts)}）。")

        uid = item["id"]
        if not isinstance(uid, int) or isinstance(uid, bool):
            raise PlanError(f"{unit_desc}.id 必须是整数（不能为布尔值或字符串）。")
        if uid in seen_ids:
            raise PlanError(f"计划中存在重复的单元编号 id={uid}。")
        seen_ids.add(uid)

        scope = _optional_str(item["scope"], "scope", unit_desc)
        source_branch = _optional_str(item["source_branch"], "source_branch", unit_desc)
        target_branch = _optional_str(item["target_branch"], "target_branch", unit_desc)
        caption = _required_str(item["caption"], "caption", unit_desc)
        prompt = _optional_str(item["prompt"], "prompt", unit_desc)
        script = _optional_str(item["script"], "script", unit_desc)
        note = _optional_str(item["note"], "note", unit_desc)

        if (prompt is None) == (script is None):
            raise PlanError(f"{unit_desc} 的 prompt 与 script 必须严格二选一（另一项填 null）。")

        units.append(
            PlanUnit(
                id=uid,
                scope=scope,
                source_branch=source_branch,
                target_branch=target_branch,
                caption=caption,
                prompt=prompt,
                script=script,
                note=note,
            )
        )

    return ExecutionPlan(units=tuple(units), raw=raw)


def load_plan(path: Path | str) -> ExecutionPlan:
    """Read and validate a JSON plan file."""
    plan_path = Path(path).expanduser()
    try:
        raw_text = plan_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PlanError(f"无法读取计划文件 {plan_path}: {exc}") from exc
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise PlanError(f"计划文件 {plan_path} 不是合法 JSON: {exc.msg}") from exc
    return validate_plan_mapping(raw)
