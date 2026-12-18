"""Read-only parser for Antigravity CLI native transcript.jsonl files."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowforge.agy.ids import validate_conversation_id
from flowforge.config import load_config
from flowforge.interfaces.logs import InterfaceError

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\r?\n(.*?)\r?\n</USER_REQUEST>", re.DOTALL)
_UI_PROTOCOL_WRAPPER_RE = re.compile(
    r"<(ffa-ui-protocol|synced-history-delta|ffa-skills-index|ffa-skill-activation|ffa-rules)(?:\s+[^>]*)?>.*?</\1>\s*",
    re.DOTALL,
)


def extract_user_request_text(raw_content: str) -> str:
    """Extract the clean prompt from Antigravity's <USER_REQUEST> wrapper when present."""
    match = _USER_REQUEST_RE.search(raw_content)
    text = match.group(1) if match is not None else raw_content
    return _UI_PROTOCOL_WRAPPER_RE.sub("", text)


def transcript_path_for(conversation_id: str, *, agy_data_dir: Path | None = None) -> Path:
    conversation_id = validate_conversation_id(conversation_id)
    data_dir = Path(
        agy_data_dir if agy_data_dir is not None else load_config().agy_data_dir
    ).expanduser()
    return data_dir / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


@dataclass(frozen=True)
class TranscriptStep:
    """One raw step entry read from agy's transcript.jsonl."""

    step_index: int | None
    source: str | None
    step_type: str | None
    status: str | None
    created_at: str | None
    content: str | None
    model: str | None
    tool_calls: tuple[dict[str, Any], ...]
    error: str | None
    raw: dict[str, Any]

    @classmethod
    def from_mapping(cls, value: Any, *, source: Path, line_number: int) -> TranscriptStep:
        if not isinstance(value, dict):
            raise InterfaceError(f"{source}:{line_number}: transcript line must be a JSON object")
        raw_idx = value.get("step_index")
        step_index = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else None
        raw_source = value.get("source")
        step_source = raw_source if isinstance(raw_source, str) else None
        raw_type = value.get("type")
        step_type = raw_type if isinstance(raw_type, str) else None
        raw_status = value.get("status")
        status = raw_status if isinstance(raw_status, str) else None
        raw_created = value.get("created_at")
        created_at = raw_created if isinstance(raw_created, str) else None
        raw_content = value.get("content")
        content = raw_content if isinstance(raw_content, str) else None
        raw_model = value.get("model")
        model = raw_model if isinstance(raw_model, str) else None
        raw_calls = value.get("tool_calls")
        tool_calls = (
            tuple(item for item in raw_calls if isinstance(item, dict))
            if isinstance(raw_calls, list)
            else ()
        )
        raw_err = value.get("error")
        error = raw_err if isinstance(raw_err, str) else None
        return cls(
            step_index=step_index,
            source=step_source,
            step_type=step_type,
            status=status,
            created_at=created_at,
            content=content,
            model=model,
            tool_calls=tool_calls,
            error=error,
            raw=value,
        )


def load_transcript_steps(
    conversation_id: str,
    *,
    agy_data_dir: Path | None = None,
) -> list[TranscriptStep]:
    """Load all transcript steps for a conversation in file order."""
    path = transcript_path_for(conversation_id, agy_data_dir=agy_data_dir)
    if not path.is_file():
        raise InterfaceError(f"transcript file does not exist: {path}")
    steps: list[TranscriptStep] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise InterfaceError(f"cannot read transcript file {path}: {exc}") from exc
    for line_number, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise InterfaceError(f"{path}:{line_number}: invalid JSON: {exc.msg}") from exc
        steps.append(TranscriptStep.from_mapping(obj, source=path, line_number=line_number))
    return steps
