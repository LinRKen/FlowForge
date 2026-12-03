"""Read raw FFa event logs and dual-source attributed conversation turns."""

__all__ = [
    "ConversationTurn",
    "EventRecord",
    "InterfaceError",
    "TranscriptStep",
    "TurnInput",
    "TurnOutput",
    "build_turns",
    "extract_user_request_text",
    "follow_records",
    "iter_records",
    "load_conversation_turns",
    "load_transcript_steps",
    "transcript_path_for",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(name)
    if name in {
        "ConversationTurn",
        "TurnInput",
        "TurnOutput",
        "build_turns",
        "load_conversation_turns",
    }:
        from flowforge.interfaces import turns

        return getattr(turns, name)
    if name in {"TranscriptStep", "extract_user_request_text", "load_transcript_steps", "transcript_path_for"}:
        from flowforge.interfaces import transcript

        return getattr(transcript, name)
    from flowforge.interfaces import logs

    return getattr(logs, name)
