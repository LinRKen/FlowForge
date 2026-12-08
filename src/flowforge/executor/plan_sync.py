"""Bidirectional deterministic sync between remote-agy PLANS.md and FlowForge-agy 8-key JSON plans."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowforge.agy.ids import validate_conversation_id
from flowforge.agy.runner import AgyTurnResult, run_prompt
from flowforge.config import FlowForgeConfig
from flowforge.defaults import REPOSITORY_ROOT
from flowforge.executor.plan import ExecutionPlan, PlanError, PlanUnit, validate_plan_mapping

UNIT_HEADING_RE = re.compile(r"^####\s+Unit\s+(\d+)\s*:\s*(.+?)\s*$")
UNIT_FIELD_RE = re.compile(r"^-\s+\*\*([a-z_]+)\*\*\s*:\s*(.*)$")
PLAN_UNIT_FIELDS = ("scope", "source_branch", "target_branch", "command", "note", "prompt")
_ALLOWED_FIELD_SET = frozenset(PLAN_UNIT_FIELDS)

_COMMIT_PLACEHOLDER_RE = re.compile(r"^@commit_(feat|fix|test|merge)$")
_COLLAPSE_RENDER_SCRIPT_RE = re.compile(
    r"""^(?:python3|python)\s+['"]?(?:.+/)?template/scripts/render_template\.py['"]?\s+(?:\./template/prompt/)?(commit_(?:feat|fix|test|merge))(?:\.md)?\s*$"""
)


@dataclass(frozen=True)
class ParsedUnitBlock:
    id: int
    caption: str
    scope: str | None
    source_branch: str | None
    target_branch: str | None
    command: str | None
    note: str | None
    prompt: str | None


@dataclass(frozen=True)
class ParsedPhase:
    title: str
    status: str | None
    units_heading_line: int
    units_replace_start: int
    units_replace_end: int
    units: tuple[ParsedUnitBlock, ...]


@dataclass(frozen=True)
class CompiledPlan:
    phase_title: str
    phases: tuple[str, ...]
    plan: ExecutionPlan
    suggested_breakpoints: tuple[int, ...]
    sha256: str = ""


@dataclass(frozen=True)
class SyncResult:
    plans_md_path: Path
    phase_title: str
    unit_count: int
    changed: bool
    dry_run: bool
    diff: str
    updated_text: str
    sync_prompt: str
    review_prompt: str
    previous_sha256: str = ""
    new_sha256: str = ""


class PlansMdConflictError(Exception):
    """Raised when disk PLANS.md SHA-256 differs from the caller's expected base hash."""

    def __init__(
        self,
        message: str,
        *,
        plans_md_path: Path,
        expected_sha256: str,
        current_sha256: str,
        diff: str = "",
    ) -> None:
        super().__init__(message)
        self.plans_md_path = plans_md_path
        self.expected_sha256 = expected_sha256
        self.current_sha256 = current_sha256
        self.diff = diff


def compute_file_sha256(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _strip_outer_backticks(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s.startswith("`") and s.endswith("`"):
        return s[1:-1].strip()
    return s


def _format_scalar(value: str | None) -> str:
    if value is None:
        return "`null`"
    if "`" in value:
        return value
    return f"`{value}`"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def expand_command_to_script(command: str | None) -> str | None:
    """Expand semantic @commit_* placeholders into FlowForge render_template.py commands."""
    if command is None:
        return None
    cleaned = command.strip()
    if not cleaned:
        return None
    if cleaned.startswith("@"):
        m = _COMMIT_PLACEHOLDER_RE.fullmatch(cleaned)
        if not m:
            raise PlanError(
                f"未知的语义占位词 {cleaned!r}（仅支持 @commit_feat / @commit_fix / @commit_test / @commit_merge）。"
            )
        render_script = REPOSITORY_ROOT / "template" / "scripts" / "render_template.py"
        return f"python3 {render_script} commit_{m.group(1)}"
    return command


def collapse_script_to_command(script: str | None) -> str | None:
    """Collapse FlowForge render_template.py commit_* calls back to @commit_* placeholders."""
    if script is None:
        return None
    cleaned = script.strip()
    if not cleaned:
        return None
    m = _COLLAPSE_RENDER_SCRIPT_RE.fullmatch(cleaned)
    if m:
        return f"@{m.group(1)}"
    return script


def _parse_unit_block(u_head: str, u_lines: list[str], phase_title: str) -> ParsedUnitBlock:
    hm = UNIT_HEADING_RE.fullmatch(u_head.strip())
    if not hm:
        raise PlanError(f"阶段 {phase_title!r} 中单元标题格式非法：{u_head!r}（期望 `#### Unit <整数id>: <标题>`）。")
    uid = int(hm.group(1))
    caption = hm.group(2).strip()
    if uid <= 0:
        raise PlanError(f"单元编号必须为正整数：Unit {uid}")
    if not caption:
        raise PlanError(f"Unit {uid} 缺少标题。")

    fields: dict[str, str] = {}
    in_prompt_quote = False
    prompt_quote_lines: list[str] = []

    for line in u_lines:
        fm = UNIT_FIELD_RE.match(line)
        if fm:
            if in_prompt_quote:
                fields["prompt"] = "\n".join(prompt_quote_lines)
                in_prompt_quote = False
            key = fm.group(1)
            val = fm.group(2).strip()
            if key in fields:
                raise PlanError(f"Unit {uid} 存在重复字段：{key}")
            if key not in _ALLOWED_FIELD_SET:
                raise PlanError(f"Unit {uid} 存在未允许字段：{key}")
            if key == "prompt" and val == "":
                in_prompt_quote = True
                prompt_quote_lines = []
            else:
                fields[key] = _strip_outer_backticks(val)
        elif in_prompt_quote:
            stripped = line.strip()
            if stripped.startswith(">"):
                after = stripped[1:]
                prompt_quote_lines.append(after[1:] if after.startswith(" ") else after)
            elif stripped == "":
                continue
            else:
                raise PlanError(f"Unit {uid} 的多行 prompt 必须使用 `  > ` 引用块。")

    if in_prompt_quote:
        fields["prompt"] = "\n".join(prompt_quote_lines)

    missing = [k for k in PLAN_UNIT_FIELDS if k not in fields]
    if missing:
        raise PlanError(f"Unit {uid} 缺少字段：{', '.join(missing)}")

    norm: dict[str, str | None] = {}
    for k, v in fields.items():
        if not v:
            raise PlanError(f"Unit {uid} 的字段 {k} 不能为空（不适用请写 `null`）。")
        norm[k] = None if v == "null" else v

    if (norm["prompt"] is None) == (norm["command"] is None):
        raise PlanError(f"Unit {uid} 的 prompt 与 command 必须严格二选一（另一项写 `null`）。")

    return ParsedUnitBlock(
        id=uid,
        caption=caption,
        scope=norm["scope"],
        source_branch=norm["source_branch"],
        target_branch=norm["target_branch"],
        command=norm["command"],
        note=norm["note"],
        prompt=norm["prompt"],
    )


def parse_plans_markdown(text: str) -> list[ParsedPhase]:
    """Parse PLANS.md into phases and their strict 8-element execution units."""
    lines = text.splitlines()
    phase_spans: list[tuple[str, int, int]] = []
    cur_title: str | None = None
    cur_start = 0

    for idx, line in enumerate(lines):
        if line.startswith("## "):
            if cur_title is not None:
                phase_spans.append((cur_title, cur_start, idx))
            cur_title = line[3:].strip()
            cur_start = idx
    if cur_title is not None:
        phase_spans.append((cur_title, cur_start, len(lines)))

    if not phase_spans:
        raise PlanError("PLANS.md 中至少需要一个 `## <阶段标题>`。")

    parsed_phases: list[ParsedPhase] = []
    for title, p_start, p_end in phase_spans:
        status: str | None = None
        units_heading_line: int | None = None
        units_section_end = p_end

        for i in range(p_start + 1, p_end):
            s = lines[i].strip()
            if status is None and s.startswith("- **状态**"):
                parts = re.split(r"[：:]", s, maxsplit=1)
                if len(parts) == 2:
                    status = _strip_outer_backticks(parts[1])
            if units_heading_line is None and s == "### 执行单元":
                units_heading_line = i
                continue
            if units_heading_line is not None and (lines[i].startswith("### ") or lines[i].startswith("## ")):
                units_section_end = i
                break

        if units_heading_line is None:
            raise PlanError(f"阶段 {title!r} 中缺少 `### 执行单元` 小节。")

        # Skip optional blank lines and leading blockquote guidance (`> ...`) after `### 执行单元`
        pos = units_heading_line + 1
        while pos < units_section_end:
            s = lines[pos].strip()
            if s == "" or s.startswith(">"):
                pos += 1
            else:
                break
        replace_start = pos

        # Collect Unit blocks from replace_start to units_section_end
        unit_spans: list[tuple[str, int, int]] = []
        u_head: str | None = None
        u_start = replace_start
        for i in range(replace_start, units_section_end):
            line = lines[i]
            if line.startswith("#### "):
                if u_head is not None:
                    unit_spans.append((u_head, u_start, i))
                u_head = line.strip()
                u_start = i
        if u_head is not None:
            unit_spans.append((u_head, u_start, units_section_end))

        if not unit_spans:
            raise PlanError(f"阶段 {title!r} 的 `### 执行单元` 下未找到任何 `#### Unit <id>: <caption>`。")

        seen_ids: set[int] = set()
        units: list[ParsedUnitBlock] = []
        for head_text, us, ue in unit_spans:
            unit_block = _parse_unit_block(head_text, lines[us + 1 : ue], title)
            if unit_block.id in seen_ids:
                raise PlanError(f"阶段 {title!r} 中存在重复的单元编号：Unit {unit_block.id}")
            seen_ids.add(unit_block.id)
            units.append(unit_block)

        parsed_phases.append(
            ParsedPhase(
                title=title,
                status=status,
                units_heading_line=units_heading_line,
                units_replace_start=replace_start,
                units_replace_end=units_section_end,
                units=tuple(units),
            )
        )

    return parsed_phases


def _select_phase(phases: list[ParsedPhase], phase: str | None) -> ParsedPhase:
    titles = [p.title for p in phases]
    if phase is not None and phase.strip():
        target = phase.strip()
        for p in phases:
            if p.title == target:
                return p
        # Fallback: match without outer backticks or leading `阶段：` prefix
        cleaned_target = _strip_outer_backticks(re.sub(r"^阶段[：:]\s*", "", target))
        matches = [
            p
            for p in phases
            if _strip_outer_backticks(re.sub(r"^阶段[：:]\s*", "", p.title)) == cleaned_target
        ]
        if len(matches) == 1:
            return matches[0]
        raise PlanError(f"未找到指定阶段 {phase!r}；可选阶段：{', '.join(titles)}")

    if len(phases) == 1:
        return phases[0]

    active = [p for p in phases if p.status and "进行中" in p.status]
    if len(active) == 1:
        return active[0]
    raise PlanError(f"PLANS.md 包含多个阶段，请显式指定 --phase；可选阶段：{', '.join(titles)}")


def compile_plans_md(plans_md_path: Path | str, *, phase: str | None = None) -> CompiledPlan:
    """Compile one phase of PLANS.md into a validated FlowForge-agy ExecutionPlan."""
    path = Path(plans_md_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"找不到 PLANS.md 文件：{path}")
    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8")
    phases = parse_plans_markdown(text)
    selected = _select_phase(phases, phase)

    raw_units: list[dict[str, Any]] = []
    for u in selected.units:
        raw_units.append(
            {
                "id": u.id,
                "scope": u.scope,
                "source_branch": u.source_branch,
                "target_branch": u.target_branch,
                "caption": u.caption,
                "prompt": u.prompt,
                "script": expand_command_to_script(u.command),
                "note": u.note,
            }
        )

    plan = validate_plan_mapping({"units": raw_units})
    suggested_breakpoints = tuple(u.id for u in plan.units if u.note and "人工确认" in u.note)
    return CompiledPlan(
        phase_title=selected.title,
        phases=tuple(p.title for p in phases),
        plan=plan,
        suggested_breakpoints=suggested_breakpoints,
        sha256=sha256,
    )


def inspect_plans_md_status(plans_md_path: Path | str, *, phase: str | None = None) -> dict[str, Any]:
    """Inspect disk PLANS.md availability, SHA-256, and compile readiness without throwing on empty/error plans."""
    path = Path(plans_md_path).expanduser()
    if not path.is_file():
        return {
            "exists": False,
            "state": "missing",
            "sha256": None,
            "mtime_ns": None,
            "phase": None,
            "phases": [],
            "unit_count": 0,
            "suggested_breakpoints": [],
            "error": f"找不到 PLANS.md 文件：{path}",
        }

    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    mtime_ns = path.stat().st_mtime_ns
    text = raw_bytes.decode("utf-8")
    phase_titles = [line[3:].strip() for line in text.splitlines() if line.startswith("## ")]
    if not phase_titles:
        return {
            "exists": True,
            "state": "empty",
            "sha256": sha256,
            "mtime_ns": mtime_ns,
            "phase": None,
            "phases": [],
            "unit_count": 0,
            "suggested_breakpoints": [],
            "error": None,
        }

    try:
        compiled = compile_plans_md(path, phase=phase)
        return {
            "exists": True,
            "state": "ready",
            "sha256": compiled.sha256,
            "mtime_ns": mtime_ns,
            "phase": compiled.phase_title,
            "phases": list(compiled.phases),
            "unit_count": len(compiled.plan.units),
            "suggested_breakpoints": list(compiled.suggested_breakpoints),
            "error": None,
        }
    except PlanError as exc:
        return {
            "exists": True,
            "state": "error",
            "sha256": sha256,
            "mtime_ns": mtime_ns,
            "phase": None,
            "phases": phase_titles,
            "unit_count": 0,
            "suggested_breakpoints": [],
            "error": str(exc),
        }


def render_units_markdown(plan: ExecutionPlan) -> list[str]:
    """Render validated PlanUnits back into strict remote-agy PLANS.md unit blocks."""
    out: list[str] = []
    for idx, u in enumerate(plan.units):
        if idx > 0:
            out.append("")
        out.append(f"#### Unit {u.id}: {u.caption}")
        out.append(f"- **scope**: {_format_scalar(u.scope)}")
        out.append(f"- **source_branch**: {_format_scalar(u.source_branch)}")
        out.append(f"- **target_branch**: {_format_scalar(u.target_branch)}")
        out.append(f"- **command**: {_format_scalar(collapse_script_to_command(u.script))}")
        out.append(f"- **note**: {_format_scalar(u.note)}")
        if u.prompt is None:
            out.append("- **prompt**: `null`")
        else:
            out.append("- **prompt**:")
            for pline in u.prompt.splitlines():
                out.append("  >" if pline == "" else f"  > {pline}")
    return out


def _build_sync_prompt(plans_md_path: Path, phase_title: str, diff: str) -> str:
    base = (
        f"我已更新本项目计划文件 {plans_md_path} 中阶段「{phase_title}」的 `### 执行单元` 区块。"
        "请按 `plan-authoring` 规范重新读取该最新 `PLANS.md`，确认你已了解最新单元顺序、边界与要求，"
        "并仅汇报你的理解确认；未经我明确指令，暂不修改文件或执行任何单元。"
    )
    if diff.strip():
        return f"{base}\n\n变更差异（unified diff）：\n```diff\n{diff.rstrip()}\n```"
    return base


def _build_review_prompt(plans_md_path: Path, phase_title: str, diff: str, plan: ExecutionPlan) -> str:
    summary_lines = [
        f"- Unit {u.id}: {u.caption} "
        f"[{'prompt' if u.prompt is not None else f'command={collapse_script_to_command(u.script)}'}]"
        for u in plan.units
    ]
    diff_block = (
        f"拟同步变更差异（unified diff）：\n```diff\n{diff.rstrip()}\n```"
        if diff.strip()
        else "（当前执行单元与 PLANS.md 完全一致，无文本差异。）"
    )
    return (
        f"我在编排工具里调整了阶段「{phase_title}」的执行计划（对应本地计划文件：{plans_md_path}）。\n"
        "请结合当前代码、分支与 `STATE.md`，仅做只读评审：\n"
        "1. 检查单元顺序、前置依赖、分支名（source_branch / target_branch）与脚本/命令是否存在遗漏或风险；\n"
        "2. 检查高成本实验、commit、merge、push 前是否都已合理标注人工确认节点；\n"
        "3. **先不要修改 `PLANS.md` 或任何其他文件**，也不要执行任何单元，直接给出你的评审意见和修改建议。\n\n"
        "当前计划单元概览：\n" + "\n".join(summary_lines) + f"\n\n{diff_block}"
    )


def _render_sync_text(
    path: Path,
    original_text: str,
    plan: ExecutionPlan,
    *,
    phase: str | None,
) -> tuple[ParsedPhase, str, str]:
    had_trailing_nl = original_text.endswith("\n")
    lines = original_text.splitlines()
    phases = parse_plans_markdown(original_text)
    selected = _select_phase(phases, phase)

    rendered_units = render_units_markdown(plan)
    prefix = lines[: selected.units_replace_start]
    suffix = lines[selected.units_replace_end :]

    new_lines: list[str] = list(prefix)
    if new_lines and new_lines[-1].strip() != "":
        new_lines.append("")
    new_lines.extend(rendered_units)
    if suffix:
        if new_lines and new_lines[-1].strip() != "" and suffix[0].strip() != "":
            new_lines.append("")
        new_lines.extend(suffix)

    updated_text = "\n".join(new_lines) + ("\n" if had_trailing_nl or not new_lines else "\n")
    diff = "".join(
        difflib.unified_diff(
            original_text.splitlines(keepends=True),
            updated_text.splitlines(keepends=True),
            fromfile=f"a/{path.name}",
            tofile=f"b/{path.name}",
        )
    )
    return selected, updated_text, diff


def sync_plan_to_plans_md(
    plans_md_path: Path | str,
    raw_plan: Any,
    *,
    phase: str | None = None,
    dry_run: bool = False,
    expected_sha256: str | None = None,
    force: bool = False,
) -> SyncResult:
    """Sync a validated 8-key JSON plan back into the target phase's ### 执行单元 block."""
    plan = validate_plan_mapping(raw_plan)
    path = Path(plans_md_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"找不到 PLANS.md 文件：{path}")

    original_bytes = path.read_bytes()
    original_sha256 = hashlib.sha256(original_bytes).hexdigest()
    original_text = original_bytes.decode("utf-8")

    if not dry_run and expected_sha256 is not None and not force and original_sha256 != expected_sha256:
        conflict_diff = ""
        try:
            _, _, conflict_diff = _render_sync_text(path, original_text, plan, phase=phase)
        except PlanError:
            conflict_diff = ""
        raise PlansMdConflictError(
            "磁盘上的 PLANS.md 已被外部修改（SHA-256 不一致），已暂停自动回写以防止覆盖。",
            plans_md_path=path,
            expected_sha256=expected_sha256,
            current_sha256=original_sha256,
            diff=conflict_diff,
        )

    selected, updated_text, diff = _render_sync_text(path, original_text, plan, phase=phase)
    changed = updated_text != original_text

    if not dry_run and changed:
        _atomic_write_text(path, updated_text)
        new_sha256 = compute_file_sha256(path)
    else:
        new_sha256 = original_sha256

    return SyncResult(
        plans_md_path=path,
        phase_title=selected.title,
        unit_count=len(plan.units),
        changed=changed,
        dry_run=dry_run,
        diff=diff,
        updated_text=updated_text,
        sync_prompt=_build_sync_prompt(path, selected.title, diff),
        review_prompt=_build_review_prompt(path, selected.title, diff, plan),
        previous_sha256=original_sha256,
        new_sha256=new_sha256,
    )


def send_prompt_with_config(
    config: FlowForgeConfig,
    *,
    conversation_id: str,
    cwd: Path,
    prompt: str,
) -> AgyTurnResult:
    """Send a single headless prompt turn using resolved FlowForgeConfig defaults."""
    conv_id = validate_conversation_id(conversation_id)
    return run_prompt(
        prompt,
        conversation_id=conv_id,
        cwd=cwd,
        agy_executable=config.agy_executable,
        log_dir=config.protocol_log_dir,
        timezone=config.timezone,
        mode=config.agy_mode,
        model=config.agy_model,
        dangerously_skip_permissions=config.dangerously_skip_permissions,
        print_timeout=config.print_timeout,
        warn_after=config.agy_warn_after,
    )
