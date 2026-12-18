"""R1 injector: extracts trigger=always_on rules from enclosing .agents/rules/ without polluting AGENTS.md."""

from __future__ import annotations

import json
from pathlib import Path


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, str] = {}
    for ln in lines[1:end_idx]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            meta[k.strip()] = v.strip().strip("\"'")
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def resolve_rules_root(cwd: str | Path | None, fallback_root: Path) -> Path:
    """Walk upward from cwd to locate the nearest repo root owning .agents/rules/."""
    if cwd is not None:
        cur = Path(cwd).expanduser().resolve()
        if cur.is_file():
            cur = cur.parent
        for candidate in (cur, *cur.parents):
            if (candidate / ".agents" / "rules").is_dir():
                return candidate
            if (candidate / ".git").exists():
                break
    return fallback_root


def collect_always_on_rules(
    workspace_root: Path,
    *,
    cwd: str | Path | None = None,
) -> list[tuple[str, str]]:
    root = resolve_rules_root(cwd, workspace_root)
    rules_dir = root / ".agents" / "rules"
    if not rules_dir.is_dir():
        return []
    found: list[tuple[str, str]] = []
    for rf in sorted(rules_dir.glob("*.md")):
        raw = rf.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw)
        if meta.get("trigger") == "always_on" and body.strip():
            found.append((rf.name, body.strip()))
    return found


def build_r1_instructions(
    workspace_root: Path,
    *,
    cwd: str | Path | None = None,
) -> str:
    rules = collect_always_on_rules(workspace_root, cwd=cwd)
    if not rules:
        return ""
    blocks = [f"<!-- always_on rule: {name} -->\n{body}" for name, body in rules]
    return "\n\n".join(blocks)


def codex_r1_args(
    workspace_root: Path,
    *,
    cwd: str | Path | None = None,
) -> list[str]:
    text = build_r1_instructions(workspace_root, cwd=cwd)
    if not text:
        return []
    return ["-c", f"developer_instructions={json.dumps(text, ensure_ascii=False)}"]
