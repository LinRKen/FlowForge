"""Core shared exceptions for FlowForge runtime and Build subsystems."""

from __future__ import annotations


class FlowForgeError(RuntimeError):
    """Base runtime error for FlowForge."""


class ExecutorError(FlowForgeError):
    """Raised on invalid runtime/execution inputs or environment errors."""


class RunConflictError(FlowForgeError):
    """Raised when a conversation or thread slot is already actively running."""
