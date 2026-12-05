"""Minimal sequential plan executor, breakpoints, and run-state management for FFa."""

from flowforge.executor.engine import (
    ExecutorError,
    RunConflictError,
    abort_run,
    build_inspection_report,
    format_inspection_text,
    pause_run,
    resume_run,
    start_run,
    update_run_plan,
)
from flowforge.executor.plan import ExecutionPlan, PlanError, PlanUnit, load_plan
from flowforge.executor.reality import capture_reality
from flowforge.executor.state import RunStore, list_runs

__all__ = [
    "ExecutionPlan",
    "ExecutorError",
    "PlanError",
    "PlanUnit",
    "RunConflictError",
    "RunStore",
    "abort_run",
    "build_inspection_report",
    "capture_reality",
    "format_inspection_text",
    "list_runs",
    "load_plan",
    "pause_run",
    "resume_run",
    "start_run",
    "update_run_plan",
]
