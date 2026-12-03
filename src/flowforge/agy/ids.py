"""Validation helpers for Antigravity CLI conversation identifiers."""

from __future__ import annotations

import re

_CONVERSATION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def validate_conversation_id(conversation_id: str) -> str:
    """Reject IDs that could escape the per-conversation log or brain directories."""
    if (
        not isinstance(conversation_id, str)
        or conversation_id in {".", ".."}
        or _CONVERSATION_ID_PATTERN.fullmatch(conversation_id) is None
    ):
        raise ValueError("conversation ID must be a safe single filename component")
    return conversation_id
