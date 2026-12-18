"""Cross-harness always-on rules (`.agents/rules/*.md` and `FlowForge-agy/rules/*.md`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from flowforge.skills import collect_skill_ancestors, parse_skill_markdown


@dataclass(frozen=True)
class RuleRecord:
    """One discovered cross-harness always-on rule markdown file."""

    name: str
    title: str
    description: str
    trigger: str
    scope: str  # "workspace" or "global"
    source_path: Path
    body: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "trigger": self.trigger,
            "scope": self.scope,
            "source_path": str(self.source_path),
        }


def _is_always_on_trigger(meta: dict[str, str]) -> bool:
    norm = str(meta.get("trigger") or "").strip().lower().replace("-", "_")
    return norm == "always_on"


def _extract_title_and_desc(stem: str, meta: dict[str, str], body: str) -> tuple[str, str]:
    title = ""
    fallback_desc = ""
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#") and not title:
            title = s.lstrip("#").strip()
            continue
        if not fallback_desc and not s.startswith("#"):
            cleaned = re.sub(r"\s+", " ", s).strip()
            if len(cleaned) > 120:
                cleaned = cleaned[:117].rstrip() + "..."
            fallback_desc = cleaned
        if title and fallback_desc:
            break
    final_title = title or meta.get("title") or stem
    raw_desc = str(meta.get("description") or "").strip()
    final_desc = re.sub(r"\s+", " ", raw_desc).strip() if raw_desc else (fallback_desc or final_title)
    return final_title, final_desc


def _scan_rules_dir(rules_dir: Path, *, scope: str) -> list[RuleRecord]:
    if not rules_dir.is_dir():
        return []
    found: list[RuleRecord] = []
    try:
        files = sorted(rules_dir.glob("*.md"), key=lambda p: p.name.lower())
    except OSError:
        return []
    for rf in files:
        if not rf.is_file() or rf.name.startswith(".") or rf.name.lower() == "readme.md":
            continue
        try:
            text = rf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta, body = parse_skill_markdown(text)
        if not _is_always_on_trigger(meta) or not body.strip():
            continue
        title, desc = _extract_title_and_desc(rf.stem, meta, body)
        found.append(
            RuleRecord(
                name=rf.name,
                title=title,
                description=desc,
                trigger="always_on",
                scope=scope,
                source_path=rf.resolve(),
                body=body.strip(),
            )
        )
    return found


def discover_rules(
    cwd: Path | None,
    *,
    global_rules_dir: Path | None = None,
    isolated_cwd: bool = False,
    include_workspace: bool = True,
    include_global: bool = True,
) -> list[RuleRecord]:
    """Discover workspace (`.agents/rules`) and global (`rules/`) always-on rules.

    Closest ancestor containing `.agents/rules` wins for workspace scope; workspace
    filenames override global filenames on collision.
    """
    ws_rules: list[RuleRecord] = []
    if cwd is not None:
        for ancestor in collect_skill_ancestors(cwd, isolated_cwd=isolated_cwd):
            cand_dir = ancestor / ".agents" / "rules"
            if cand_dir.is_dir():
                ws_rules = _scan_rules_dir(cand_dir, scope="workspace")
                break

    seen_names = {r.name.lower() for r in ws_rules}
    global_rules: list[RuleRecord] = []
    if include_global and global_rules_dir is not None:
        for rec in _scan_rules_dir(Path(global_rules_dir).expanduser(), scope="global"):
            if rec.name.lower() in seen_names:
                continue
            seen_names.add(rec.name.lower())
            global_rules.append(rec)

    ws_out = sorted(ws_rules, key=lambda r: r.name.lower()) if include_workspace else []
    global_out = sorted(global_rules, key=lambda r: r.name.lower())
    return [*ws_out, *global_out]


def format_rules_text(rules: Sequence[RuleRecord]) -> str:
    """Format discovered rules as concise always-on instruction comments."""
    blocks = [
        f"<!-- rule [{r.scope}]: {r.name} -->\n{r.body.strip()}"
        for r in rules
        if isinstance(r, RuleRecord) and r.body.strip()
    ]
    return "\n\n".join(blocks)


def wrap_rules_block(rules_text: str) -> str:
    """Wrap formatted rules inside `<ffa-rules>...</ffa-rules>` for prompt injection."""
    cleaned = str(rules_text or "").strip()
    if not cleaned:
        return ""
    return f"<ffa-rules>\n{cleaned}\n</ffa-rules>"
