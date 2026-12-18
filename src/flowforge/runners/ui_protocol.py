"""Unified cross-harness interactive option card (`ffa-question`) & `/grill-me` protocol."""

from __future__ import annotations

import re

_GRILL_ME_RE = re.compile(r"^\s*/grill-me(?:\s|$)", re.IGNORECASE)
_UI_PROTOCOL_RE = re.compile(
    r"<(ffa-ui-protocol|ffa-skills-index|ffa-skill-activation|ffa-rules|ffa-team-message)(?:\s+[^>]*)?>.*?</\1>\s*",
    re.DOTALL,
)

_FFA_QUESTION_SCHEMA = """```ffa-question
{
  "questions": [
    {
      "question": "清晰的问题描述（不要手写编号）",
      "is_multi_select": false,
      "options": [
        "(Recommended) 推荐方案：简述原因",
        "备选方案 B"
      ]
    }
  ]
}
```"""


def is_grill_me_prompt(prompt: str) -> bool:
    """Return True when the user explicitly invoked `/grill-me`."""
    return bool(_GRILL_ME_RE.match(str(prompt or "")))


def strip_ffa_ui_protocol(text: str) -> str:
    """Remove any `<ffa-ui-protocol>`, `<ffa-skills-index>`, or `<ffa-skill-activation>` wrapper."""
    return _UI_PROTOCOL_RE.sub("", str(text or "")).strip()


def build_ffa_ui_header(
    prompt: str,
    *,
    harness: str,
    skip_grill_me_builtin: bool = False,
) -> tuple[str, bool]:
    """Build `<ffa-ui-protocol>` header block and whether to disable AGY slash commands."""
    clean_prompt = str(prompt or "")
    if not skip_grill_me_builtin and is_grill_me_prompt(clean_prompt):
        header = (
            "<ffa-ui-protocol>\n"
            f"The user invoked `/grill-me` inside the FlowForge Web UI (active harness: {harness}).\n"
            "Rules for this interactive requirements & design interview:\n"
            "1. Interview the user relentlessly one question at a time, walking down each branch of the design tree until you reach shared understanding.\n"
            "2. If a question can be answered directly by inspecting the codebase/files, check them yourself instead of asking.\n"
            "3. NEVER call the built-in `ask_question` tool — it is disabled in headless Web UI mode and immediately returns empty `A1: `.\n"
            "4. Present each question using ONE fenced ```ffa-question JSON block (no manual numbering, no 'Other' option — the UI adds both automatically), provide a '(Recommended)' first option when appropriate, and end your turn immediately after the block so the user can submit via the interactive card:\n"
            f"{_FFA_QUESTION_SCHEMA}\n"
            "</ffa-ui-protocol>"
        )
        return header, True

    header = (
        "<ffa-ui-protocol>\n"
        "Running inside FlowForge Web UI. Built-in `ask_question` is unavailable in headless mode and returns empty.\n"
        "Whenever you need the user to choose between options (e.g. Option A/B) or clarify/confirm decisions: "
        "do NOT call `ask_question`, do NOT write dangling plain-text choice lists without a card, and in War Rooms do NOT replace user choices with `watch -> user`; "
        "ALWAYS output a fenced ```ffa-question JSON block at the end of your reply and end your turn immediately to wait for card submission:\n"
        '```ffa-question\n{"questions":[{"question":"...","is_multi_select":false,"options":["(Recommended) ...","..."]}]}\n```\n'
        "(Omit manual numbering and 'Other'; UI adds them. Skip this block completely for normal answers that need no choice.)\n"
        "</ffa-ui-protocol>"
    )
    return header, False


def augment_prompt_for_ffa_ui(
    prompt: str,
    *,
    harness: str,
    skip_grill_me_builtin: bool = False,
) -> tuple[str, bool]:
    """Wrap an interactive workbench prompt with `<ffa-ui-protocol>` instructions.

    Returns `(effective_prompt, disable_agy_slash_commands)`.
    """
    clean_prompt = str(prompt or "")
    header, disable_slash = build_ffa_ui_header(
        clean_prompt,
        harness=harness,
        skip_grill_me_builtin=skip_grill_me_builtin,
    )
    return f"{header}\n\n{clean_prompt}", disable_slash
