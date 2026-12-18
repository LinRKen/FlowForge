"""Cross-harness Agent Skills (`SKILL.md`) discovery, per-session prefs, and prompt activation."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from flowforge.config import FlowForgeConfig

EXPLICIT_SKILL_RE = re.compile(r"^\s*/([A-Za-z0-9][A-Za-z0-9_.-]*)(?=\s|$)")
_SKILL_SUBDIRS = (".agents", ".agent", ".claude")
_RESOURCE_SUBDIRS = ("references", "scripts", "assets")
_MAX_RESOURCE_PATHS = 30
_MAX_ACTIVATION_CHARS = 65536
_PREFS_IO_LOCK = threading.Lock()


@dataclass(frozen=True)
class SkillRecord:
    """One discovered cross-harness skill (`SKILL.md`)."""

    name: str
    command: str
    description: str
    scope: str  # "workspace" or "global"
    skill_dir: Path
    skill_md: Path
    resources: tuple[str, ...] = ()
    invocation: str = "auto"  # "auto" or "explicit"

    def as_dict(self, *, enabled: bool = True) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": self.command,
            "description": self.description,
            "scope": self.scope,
            "skill_dir": str(self.skill_dir),
            "source_path": str(self.skill_md),
            "resources": list(self.resources),
            "invocation": self.invocation,
            "enabled": bool(enabled),
        }


def parse_skill_markdown(text: str) -> tuple[dict[str, str], str]:
    """Parse YAML frontmatter and body markdown from a `SKILL.md` file cleanly."""
    src = str(text or "")
    lines = src.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, src.strip()

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, src.strip()

    data: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        nonlocal current_key, buf
        if current_key is not None:
            data[current_key] = " ".join(part.strip() for part in buf if part.strip()).strip()
        current_key = None
        buf = []

    for line in lines[1:end_idx]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace() and ":" in line:
            _flush()
            key, val = line.split(":", 1)
            k = key.strip()
            v = val.strip()
            if v in (">-", ">", "|", "|-"):
                current_key = k
                buf = []
            else:
                if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
                    v = v[1:-1]
                data[k] = v.strip()
        elif current_key is not None:
            buf.append(line)
    _flush()

    body = "\n".join(lines[end_idx + 1 :]).strip()
    return data, body


def collect_skill_ancestors(cwd: Path, *, isolated_cwd: bool = False) -> list[Path]:
    """Collect directories walking up from `cwd` to `.git` (or `[cwd]` when isolated)."""
    resolved = cwd.expanduser().resolve()
    if not resolved.exists():
        return []
    if resolved.is_file():
        resolved = resolved.parent
    if isolated_cwd:
        return [resolved]

    candidates = [resolved, *resolved.parents]
    chain: list[Path] = []
    for folder in candidates:
        chain.append(folder)
        if (folder / ".git").exists():
            return chain
    return [resolved]


def is_isolated_chat_workspace(
    config: FlowForgeConfig,
    cwd: Path | None,
    thread_entry: dict[str, Any] | None = None,
) -> bool:
    """Return True when `cwd` is an auto-allocated isolated General Chat sandbox."""
    if isinstance(thread_entry, dict):
        is_chat = thread_entry.get("registry") == "chat" or thread_entry.get("thread_type") == "chat"
        if is_chat:
            return not bool(thread_entry.get("custom_cwd", False))
    if cwd is not None:
        try:
            chat_ws_root = (config.runs_dir.expanduser().resolve().parent / "chats" / "workspaces").resolve()
            resolved_cwd = cwd.expanduser().resolve()
            if resolved_cwd == chat_ws_root or resolved_cwd.is_relative_to(chat_ws_root):
                return True
        except OSError:
            pass
    return False


def _collect_skill_resources(skill_dir: Path) -> tuple[str, ...]:
    """Collect sorted relative resource paths under `references/`, `scripts/`, `assets/`."""
    found: list[str] = []
    for sub in _RESOURCE_SUBDIRS:
        sub_dir = skill_dir / sub
        if not sub_dir.is_dir():
            continue
        for p in sorted(sub_dir.rglob("*")):
            if p.is_file() and not p.name.startswith("."):
                found.append(p.relative_to(skill_dir).as_posix())
                if len(found) >= _MAX_RESOURCE_PATHS:
                    return tuple(found)
    return tuple(found)


def _scan_skills_root(
    skills_dir: Path,
    *,
    scope: str,
    seen_lower: set[str],
    out: list[SkillRecord],
) -> None:
    if not skills_dir.is_dir():
        return
    try:
        entries = sorted(skills_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        try:
            fm, _ = parse_skill_markdown(skill_md.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        skill_name = (fm.get("name") or entry.name).strip()
        if not skill_name:
            continue
        key = skill_name.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        default_desc = f"激活{'工作区' if scope == 'workspace' else '全局'}技能 {skill_name}"
        desc = re.sub(r"\s+", " ", fm.get("description") or "").strip() or default_desc
        raw_inv = (fm.get("invocation") or "").strip().lower()
        raw_disable = (
            fm.get("disableModelInvocation") or fm.get("disable_model_invocation") or ""
        ).strip().lower()
        invocation = "explicit" if (raw_inv == "explicit" or raw_disable in ("true", "1", "yes")) else "auto"
        out.append(
            SkillRecord(
                name=skill_name,
                command=f"/{skill_name}",
                description=desc,
                scope=scope,
                skill_dir=entry.resolve(),
                skill_md=skill_md.resolve(),
                resources=_collect_skill_resources(entry.resolve()),
                invocation=invocation,
            )
        )


def discover_skills(
    cwd: Path | None,
    *,
    global_skills_dir: Path | None = None,
    isolated_cwd: bool = False,
) -> list[SkillRecord]:
    """Discover workspace and global `SKILL.md` definitions with closest-wins dedup."""
    seen_lower: set[str] = set()
    workspace_skills: list[SkillRecord] = []
    global_skills: list[SkillRecord] = []

    if cwd is not None:
        for ancestor in collect_skill_ancestors(cwd, isolated_cwd=isolated_cwd):
            for folder_name in _SKILL_SUBDIRS:
                _scan_skills_root(
                    ancestor / folder_name / "skills",
                    scope="workspace",
                    seen_lower=seen_lower,
                    out=workspace_skills,
                )

    if global_skills_dir is not None:
        resolved_global = Path(global_skills_dir).expanduser()
        _scan_skills_root(
            resolved_global,
            scope="global",
            seen_lower=seen_lower,
            out=global_skills,
        )

    workspace_skills.sort(key=lambda s: s.name.lower())
    global_skills.sort(key=lambda s: s.name.lower())
    return [*workspace_skills, *global_skills]


def skill_prefs_file_for_config(config: FlowForgeConfig) -> Path:
    """Return path to per-session disabled skills JSON store under `runtime/`."""
    return (config.runs_dir.expanduser().resolve().parent / "skill_prefs.json").resolve()


def session_key_for_thread(
    conversation_id: str,
    thread_entry: dict[str, Any] | None = None,
) -> str:
    """Compute a harness-switch-stable session key for per-session skill toggles."""
    if isinstance(thread_entry, dict):
        name = thread_entry.get("name")
        if isinstance(name, str) and name.strip():
            return f"thread:{name.strip()}"
    return f"conv:{str(conversation_id or '').strip()}"


def _read_prefs_map(prefs_file: Path) -> dict[str, list[str]]:
    if not prefs_file.is_file():
        return {}
    try:
        raw = json.loads(prefs_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        out: dict[str, list[str]] = {}
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, list):
                cleaned = sorted({str(x).strip().lower() for x in v if isinstance(x, str) and x.strip()})
                if cleaned:
                    out[k] = cleaned
        return out
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def get_disabled_skills(config: FlowForgeConfig, session_key: str) -> set[str]:
    """Return lowercase skill names disabled for `session_key`."""
    if not session_key:
        return set()
    prefs_file = skill_prefs_file_for_config(config)
    with _PREFS_IO_LOCK:
        return set(_read_prefs_map(prefs_file).get(session_key, ()))


def set_disabled_skills(
    config: FlowForgeConfig,
    session_key: str,
    disabled: Iterable[str],
) -> list[str]:
    """Persist the complete list of disabled skills for `session_key` atomically."""
    cleaned = sorted({str(x).strip().lower() for x in disabled if isinstance(x, str) and x.strip()})
    prefs_file = skill_prefs_file_for_config(config)
    with _PREFS_IO_LOCK:
        data = _read_prefs_map(prefs_file)
        if cleaned:
            data[session_key] = cleaned
        else:
            data.pop(session_key, None)
        _atomic_write_json(prefs_file, data)
    return cleaned


def toggle_session_skill(
    config: FlowForgeConfig,
    session_key: str,
    skill_name: str,
    enabled: bool,
) -> list[str]:
    """Enable or disable a single skill for `session_key` and return updated disabled list."""
    target = str(skill_name or "").strip().lower()
    if not target:
        raise ValueError("skill 名称不能为空。")
    prefs_file = skill_prefs_file_for_config(config)
    with _PREFS_IO_LOCK:
        data = _read_prefs_map(prefs_file)
        cur = set(data.get(session_key, ()))
        if enabled:
            cur.discard(target)
        else:
            cur.add(target)
        cleaned = sorted(cur)
        if cleaned:
            data[session_key] = cleaned
        else:
            data.pop(session_key, None)
        _atomic_write_json(prefs_file, data)
    return cleaned


def copy_session_skill_prefs(config: FlowForgeConfig, src_key: str, dst_key: str) -> None:
    """Copy disabled skill preferences from `src_key` to `dst_key` (e.g. on chat fork)."""
    if not src_key or not dst_key or src_key == dst_key:
        return
    prefs_file = skill_prefs_file_for_config(config)
    with _PREFS_IO_LOCK:
        data = _read_prefs_map(prefs_file)
        src_vals = data.get(src_key)
        if not src_vals:
            return
        data[dst_key] = list(src_vals)
        _atomic_write_json(prefs_file, data)


def match_explicit_skills(
    prompt: str,
    enabled_skills: Sequence[SkillRecord],
    *,
    max_skills: int = 4,
) -> list[SkillRecord]:
    """Match up to `max_skills` leading `/skill-name` invocations in order (case-insensitive)."""
    by_lower = {s.name.lower(): s for s in enabled_skills}
    matched: list[SkillRecord] = []
    seen_lower: set[str] = set()
    rest = str(prompt or "")

    while len(matched) < max_skills:
        m = EXPLICIT_SKILL_RE.match(rest)
        if m is None:
            break
        token = m.group(1).strip().lower()
        skill = by_lower.get(token)
        if skill is None:
            break
        if token not in seen_lower:
            seen_lower.add(token)
            matched.append(skill)
        rest = rest[m.end() :]

    return matched


def match_explicit_skill(prompt: str, enabled_skills: Sequence[SkillRecord]) -> SkillRecord | None:
    """Match a leading `/skill-name` invocation case-insensitively against `enabled_skills`."""
    matched = match_explicit_skills(prompt, enabled_skills, max_skills=1)
    return matched[0] if matched else None


def build_skill_activation_block(skill: SkillRecord, *, max_chars: int = _MAX_ACTIVATION_CHARS) -> str:
    """Render an explicit `<ffa-skill-activation>` XML block containing full `SKILL.md` body."""
    try:
        raw_text = skill.skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raw_text = ""
    _fm, body = parse_skill_markdown(raw_text)
    if not body:
        body = skill.description
    if max_chars > 0 and len(body) > max_chars:
        body = body[:max_chars].rstrip() + f"\n\n[... truncated at {max_chars} chars; read {skill.skill_md} for full text ...]"

    lines = [
        f'<ffa-skill-activation name="{skill.name}" scope="{skill.scope}" path="{skill.skill_md}">',
        f"The user explicitly invoked cross-harness skill `/{skill.name}` (root directory: `{skill.skill_dir}`).",
        f"Follow the skill instructions below carefully. If bundled files are referenced, read them from `{skill.skill_dir}` using your file-reading tool.",
    ]
    if skill.resources:
        lines.append(f"Bundled resource files under `{skill.skill_dir}`: {', '.join(skill.resources)}")
    lines.append("")
    lines.append(body)
    lines.append("</ffa-skill-activation>")
    return "\n".join(lines)


def build_skills_index_text(
    enabled_skills: Sequence[SkillRecord],
    *,
    exclude_names: set[str] | frozenset[str] = frozenset(),
) -> str:
    """Build a lightweight progressive-disclosure index of auto-discoverable enabled skills."""
    excluded = {x.lower() for x in exclude_names}
    remaining = [
        s
        for s in enabled_skills
        if s.invocation != "explicit" and s.name.lower() not in excluded
    ]
    if not remaining:
        return ""
    lines = [
        "Available cross-harness skills (progressive disclosure: if a task clearly matches a skill below, read its `SKILL.md` with your file-reading tool before proceeding):"
    ]
    for s in remaining:
        desc = re.sub(r"\s+", " ", s.description).strip()
        lines.append(f"- `{s.name}` [{s.scope}]: {desc} (file: `{s.skill_md}`)")
    return "\n".join(lines)


def wrap_skills_index_block(index_text: str) -> str:
    """Wrap an implicit skill index in `<ffa-skills-index>...</ffa-skills-index>`."""
    cleaned = str(index_text or "").strip()
    if not cleaned:
        return ""
    return f"<ffa-skills-index>\n{cleaned}\n</ffa-skills-index>"
