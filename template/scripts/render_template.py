#!/usr/bin/env python3
"""Expand prompt, command, and message references without executing commands."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path


TEMPLATE_KINDS = {"prompt", "command", "message"}
REFERENCE = re.compile(r"\{\{([^{}]*)\}\}")


def resolve_template(value: str, template_root: Path, default_kind: str) -> Path:
    """Resolve bare names within their category and explicit paths from cwd."""
    candidate = Path(value).expanduser()
    if not candidate.is_absolute() and "/" not in value:
        candidate = template_root / default_kind / candidate
    if candidate.suffix == "":
        candidate = candidate.with_suffix(".md")
    return candidate.resolve()


def resolve_reference(value: str, template_root: Path) -> Path:
    kind, separator, name = value.partition("/")
    if kind not in TEMPLATE_KINDS or not separator or not name:
        raise ValueError(f"无效的模板引用：{{{{{value}}}}}")

    relative_path = Path(name)
    if relative_path.is_absolute():
        raise ValueError(f"模板引用必须使用相对路径：{{{{{value}}}}}")
    if relative_path.suffix == "":
        relative_path = relative_path.with_suffix(".md")

    category_root = template_root.resolve() / kind
    target = (category_root / relative_path).resolve()
    if not target.is_relative_to(category_root):
        raise ValueError(f"模板引用超出 template/{kind} 目录：{{{{{value}}}}}")
    return target


def render(
    template_path: Path,
    template_root: Path,
    stack: tuple[Path, ...] = (),
) -> str:
    template_path = template_path.resolve()
    if template_path in stack:
        chain = " -> ".join(str(path) for path in (*stack, template_path))
        raise ValueError(f"模板存在循环引用：{chain}")
    if not template_path.is_file():
        raise FileNotFoundError(f"找不到模板文件：{template_path}")

    content = template_path.read_text(encoding="utf-8")
    remaining = REFERENCE.sub("", content)
    if "{{" in remaining or "}}" in remaining:
        raise ValueError(f"模板引用的双花括号不完整：{template_path}")

    def expand(match: re.Match[str]) -> str:
        target = resolve_reference(match.group(1), template_root)
        included = render(target, template_root, (*stack, template_path))
        # A standalone reference shares its final newline with the included file.
        standalone = match.start() == 0 or content[match.start() - 1] == "\n"
        if standalone and content[match.end():].startswith("\n") and included.endswith("\n"):
            included = included[:-1]
        return included

    return REFERENCE.sub(expand, content)


def main(default_kind: str = "prompt") -> int:
    parser = argparse.ArgumentParser(
        description=(
            "逐层展开 {{prompt/名称}}、{{command/名称}} 和 {{message/名称}}，"
            "输出拼接后的文本。"
        )
    )
    parser.add_argument(
        "template",
        help=f"模板名（默认在 template/{default_kind}/ 查找）或文件路径",
    )
    args = parser.parse_args()

    try:
        template_root = Path(__file__).resolve().parent.parent
        template_path = resolve_template(args.template, template_root, default_kind)
        output = render(template_path, template_root)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    sys.stdout.write(output)
    if not output.endswith("\n"):
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
