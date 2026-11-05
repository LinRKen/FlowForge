"""Read and filter records produced by FlowForge listeners."""

__all__ = [
    "ConversationTurn",
    "InterfaceError",
    "ProtocolRecord",
    "TurnInput",
    "TurnOutput",
    "follow_records",
    "iter_records",
    "iter_turns",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(name)
    if name in {"ConversationTurn", "TurnInput", "TurnOutput", "iter_turns"}:
        from flowforge.interfaces import turns

        return getattr(turns, name)
    from flowforge.interfaces import logs

    return getattr(logs, name)
