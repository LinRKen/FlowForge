"""Command-line interface for FlowForge-agy plan executor."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from flowforge.config import ALLOWED_AGY_MODES, ConfigError, FlowForgeConfig, load_config
from flowforge.executor.engine import (
    ExecutorError,
    abort_run,
    build_inspection_report,
    format_inspection_text,
    pause_run,
    resume_run,
    start_run,
)
from flowforge.executor.plan import PlanError
from flowforge.executor.state import RunStore, list_runs


def _parse_pause_after(raw: str | None) -> list[int]:
    if not raw:
        return []
    ids: list[int] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        try:
            ids.append(int(s))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"无效的单元编号：{s!r}") from exc
    return ids


def _parse_exit_codes(raw: str | None) -> list[int]:
    if not raw:
        return []
    codes: list[int] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        try:
            codes.append(int(s))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"无效的退出码：{s!r}") from exc
    return codes


def _add_agy_override_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--harness", default=None, help="目标 Harness（默认沿用线程当前激活 Harness 或 agy）。")
    parser.add_argument("--effort", default=None, help="推理强度覆写（如 Codex 支持 low/medium/high/xhigh）。")
    parser.add_argument("--agy", dest="agy_executable", default=None, help="覆盖配置中的 agy 可执行文件。")
    parser.add_argument(
        "--mode",
        choices=sorted(ALLOWED_AGY_MODES),
        default=None,
        help="覆盖配置中的 agy 执行模式（accept-edits / auto / plan）。",
    )
    parser.add_argument("--model", default=None, help="覆盖配置中的模型 slug。")
    parser.add_argument(
        "--dangerously-skip-permissions",
        action="store_true",
        default=None,
        help="跳过所有工具权限确认（覆盖配置）。",
    )
    parser.add_argument("--timeout", dest="print_timeout", default=None, help="覆盖配置中的 --print-timeout。")


def _apply_agy_overrides(config: FlowForgeConfig, args: argparse.Namespace) -> FlowForgeConfig:
    return replace(
        config,
        agy_executable=args.agy_executable or config.agy_executable,
        agy_mode=args.mode if args.mode is not None else config.agy_mode,
        agy_model=args.model if args.model is not None else config.agy_model,
        dangerously_skip_permissions=(
            True
            if args.dangerously_skip_permissions
            else config.dangerously_skip_permissions
        ),
        print_timeout=(
            args.print_timeout if args.print_timeout is not None else config.print_timeout
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m flowforge.executor",
        description="FlowForge-agy 计划执行器与断点控制台。",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_start = sub.add_parser("start", help="启动一个新的计划执行 run。")
    p_start.add_argument("--plan", type=Path, required=True)
    p_start.add_argument("--project", type=Path, required=True)
    p_start.add_argument("--conversation", "--thread", dest="conversation", required=True)
    p_start.add_argument("--pause-after", default="", help="逗号分隔的 unit id 断点列表。")
    p_start.add_argument("--run-id", default=None)
    p_start.add_argument("--issue-exit-codes", default="", help="脚本回报代码问题的非零退出码（逗号分隔）。")
    p_start.add_argument("--config", type=Path, default=None)
    _add_agy_override_args(p_start)
    p_start.add_argument("--json", action="store_true", dest="emit_json")

    p_list = sub.add_parser("list", help="列出本地 run 账本。")
    p_list.add_argument("--project", type=Path, default=None)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--config", type=Path, default=None)
    p_list.add_argument("--json", action="store_true", dest="emit_json")

    p_status = sub.add_parser("status", help="查看指定 run 当前状态。")
    p_status.add_argument("--run", dest="run_id", required=True)
    p_status.add_argument("--config", type=Path, default=None)
    p_status.add_argument("--json", action="store_true", dest="emit_json")

    p_inspect = sub.add_parser("inspect", help="生成断点或异常检查材料。")
    p_inspect.add_argument("--run", dest="run_id", required=True)
    p_inspect.add_argument("--unit", type=int, default=None)
    p_inspect.add_argument("--config", type=Path, default=None)
    p_inspect.add_argument("--json", action="store_true", dest="emit_json")

    p_pause = sub.add_parser("pause", help="请求软暂停：当前单元完成后停在断点。")
    p_pause.add_argument("--run", dest="run_id", required=True)
    p_pause.add_argument("--reason", default=None)
    p_pause.add_argument("--config", type=Path, default=None)
    p_pause.add_argument("--json", action="store_true", dest="emit_json")

    p_resume = sub.add_parser("resume", help="显式放行并继续执行。")
    p_resume.add_argument("--run", dest="run_id", required=True)
    action_group = p_resume.add_mutually_exclusive_group(required=True)
    action_group.add_argument("--next", action="store_true")
    action_group.add_argument("--rerun", action="store_true")
    action_group.add_argument("--goto", type=int, default=None)
    p_resume.add_argument("--confirm-state", action="store_true")
    p_resume.add_argument("--pause-after", default=None)
    p_resume.add_argument("--issue-exit-codes", default="")
    p_resume.add_argument("--config", type=Path, default=None)
    _add_agy_override_args(p_resume)
    p_resume.add_argument("--json", action="store_true", dest="emit_json")

    p_abort = sub.add_parser("abort", help="显式中止该 run。")
    p_abort.add_argument("--run", dest="run_id", required=True)
    p_abort.add_argument("--config", type=Path, default=None)
    p_abort.add_argument("--json", action="store_true", dest="emit_json")

    return parser


def _emit(payload: Any, emit_json: bool) -> None:
    if emit_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        cmd = args.subcommand

        if cmd == "start":
            effective_cfg = _apply_agy_overrides(config, args)
            state = start_run(
                plan_path=args.plan,
                project_root=args.project,
                conversation_id=args.conversation,
                pause_after=_parse_pause_after(args.pause_after),
                run_id=args.run_id,
                harness=args.harness,
                effort=args.effort,
                config=effective_cfg,
                issue_exit_codes=_parse_exit_codes(args.issue_exit_codes),
            )
            _emit(state, args.emit_json)
            return 0 if state["status"] in {"completed", "paused"} else 1

        if cmd == "list":
            runs = list_runs(config.runs_dir, project_root=args.project, status=args.status)
            _emit(runs, args.emit_json)
            return 0

        if cmd == "status":
            store = RunStore(config.runs_dir, args.run_id)
            if not store.exists():
                raise ExecutorError(f"找不到 run：{args.run_id}")
            _emit(store.read_state(), args.emit_json)
            return 0

        if cmd == "inspect":
            report = build_inspection_report(args.run_id, unit_id=args.unit, config=config)
            if args.emit_json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(format_inspection_text(report))
            return 0

        if cmd == "pause":
            flag_path = pause_run(args.run_id, config=config, reason=args.reason)
            _emit({"run_id": args.run_id, "pause_flag": str(flag_path)}, args.emit_json)
            return 0

        if cmd == "resume":
            effective_cfg = _apply_agy_overrides(config, args)
            action = "next" if args.next else ("rerun" if args.rerun else "goto")
            pause_list = (
                _parse_pause_after(args.pause_after) if args.pause_after is not None else None
            )
            state = resume_run(
                args.run_id,
                action=action,
                goto_unit_id=args.goto,
                confirm_state=args.confirm_state,
                pause_after=pause_list,
                harness=args.harness,
                effort=args.effort,
                config=effective_cfg,
                issue_exit_codes=_parse_exit_codes(args.issue_exit_codes),
            )
            _emit(state, args.emit_json)
            return 0 if state["status"] in {"completed", "paused"} else 1

        if cmd == "abort":
            state = abort_run(args.run_id, config=config)
            _emit(state, args.emit_json)
            return 0

    except (ConfigError, ExecutorError, PlanError, OSError, ValueError, FileExistsError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0
