"""Artifact-centric War Room Teamwork orchestration package."""

from __future__ import annotations

from flowforge.teamwork.blackboard import (
    blackboard_path,
    load_group_blackboard,
    maybe_refresh_group_blackboard,
    refresh_group_blackboard,
    resolve_workspace_root,
)
from flowforge.teamwork.protocol import (
    build_member_team_message_prompt,
    format_spec_summary_for_archive,
    parse_ffa_dispatches,
    parse_ffa_questions,
    strip_ffa_dispatch_blocks,
)
from flowforge.teamwork.router import TeamworkCoordinator, TeamworkError, TeamworkConflictError
from flowforge.teamwork.store import TeamworkStore

__all__ = [
    "TeamworkConflictError",
    "TeamworkCoordinator",
    "TeamworkError",
    "TeamworkStore",
    "blackboard_path",
    "build_member_team_message_prompt",
    "format_spec_summary_for_archive",
    "load_group_blackboard",
    "maybe_refresh_group_blackboard",
    "parse_ffa_dispatches",
    "parse_ffa_questions",
    "refresh_group_blackboard",
    "resolve_workspace_root",
    "strip_ffa_dispatch_blocks",
]
