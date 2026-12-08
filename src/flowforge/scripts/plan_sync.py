#!/usr/bin/env python3
"""CLI for bidirectional sync between remote-agy PLANS.md and FlowForge-agy JSON plans."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from flowforge.agy.ids import validate_conversation_id
from flowforge.config import ConfigError, load_config
from flowforge.executor.plan import PlanError
from flowforge.executor.plan_sync import (
    compile_plans_md,
    send_prompt_with_config,
    sync_plan_to_plans_md,
)
from flowforge.executor.state import atomic_write_json
from flowforge.web.plans import save_plan_file


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="FlowForge-agy 与 PLANS.md 双向编译与同步工具。"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # compile
    p_comp = sub.add_parser("compile", help="将 PLANS.md 编译为 8 键 plan.json")
    p_comp.add_argument("plans_md", type=Path, help="源 PLANS.md 文件路径")
    p_comp.add_argument("--phase", default=None, help="目标阶段标题（多阶段时指定）")
    p_comp.add_argument("--config", type=Path, default=None, help="FlowForge-agy config.yaml 路径")
    out_grp = p_comp.add_mutually_exclusive_group(required=True)
    out_grp.add_argument("--name", help="保存为内置计划（写入 runtime/plans/<name>.json）")
    out_grp.add_argument("--out", type=Path, help="输出到指定 JSON 文件路径")
    out_grp.add_argument("--stdout", action="store_true", help="直接输出 JSON 到标准输出")

    # sync-back
    p_sync = sub.add_parser("sync-back", help="将修改后的 plan.json 回写至 PLANS.md")
    p_sync.add_argument("plan_json", type=Path, help="源 plan.json 文件路径")
    p_sync.add_argument("--to", dest="plans_md", type=Path, required=True, help="目标 PLANS.md 路径")
    p_sync.add_argument("--phase", default=None, help="目标阶段标题（多阶段时指定）")
    p_sync.add_argument("--dry-run", action="store_true", help="仅预览 diff，不写入 PLANS.md")
    p_sync.add_argument("--notify-conversation", default=None, help="同步后通知的 agy conversation_id")
    p_sync.add_argument("--cwd", type=Path, default=None, help="通知 agy 时的项目工作目录")
    p_sync.add_argument("--config", type=Path, default=None, help="FlowForge-agy config.yaml 路径")

    # review
    p_rev = sub.add_parser("review", help="基于当前 plan.json 与 PLANS.md 差异生成或发送评审请求")
    p_rev.add_argument("plan_json", type=Path, help="源 plan.json 文件路径")
    p_rev.add_argument("--plans-md", type=Path, required=True, help="对照的 PLANS.md 路径")
    p_rev.add_argument("--phase", default=None, help="目标阶段标题（多阶段时指定）")
    p_rev.add_argument("--conversation", default=None, help="接收评审请求的 agy conversation_id")
    p_rev.add_argument("--cwd", type=Path, default=None, help="项目工作目录（发送评审请求时使用）")
    p_rev.add_argument("--dry-run", action="store_true", help="仅打印评审 prompt 预览，不发送")
    p_rev.add_argument("--config", type=Path, default=None, help="FlowForge-agy config.yaml 路径")

    return parser


def _resolve_cwd(cwd: Path | None, plans_md: Path) -> Path:
    target = (cwd or plans_md.expanduser().resolve().parent).expanduser()
    if not target.is_dir():
        raise ValueError(f"工作目录不存在：{target}")
    return target


def _cmd_compile(args: argparse.Namespace) -> int:
    compiled = compile_plans_md(args.plans_md, phase=args.phase)
    if args.stdout:
        print(json.dumps(compiled.plan.raw, ensure_ascii=False, indent=2))
        return 0

    if args.name:
        cfg = load_config(args.config)
        saved = save_plan_file(cfg.plans_dir, raw_plan=compiled.plan.raw, name=args.name)
        out_path = saved["path"]
    else:
        out_p = args.out.expanduser()
        atomic_write_json(out_p, compiled.plan.raw)
        out_path = str(out_p)

    bps = ", ".join(str(x) for x in compiled.suggested_breakpoints) or "无"
    print(
        f"编译完成：{out_path}\n"
        f"阶段：{compiled.phase_title} | 单元数：{len(compiled.plan.units)} | 建议断点：{bps}"
    )
    return 0


def _cmd_sync_back(args: argparse.Namespace) -> int:
    raw_plan = json.loads(args.plan_json.expanduser().read_text(encoding="utf-8"))
    res = sync_plan_to_plans_md(args.plans_md, raw_plan, phase=args.phase, dry_run=args.dry_run)

    if args.dry_run:
        print(f"[DRY-RUN] 目标：{res.plans_md_path} | 阶段：{res.phase_title} | 有变更：{res.changed}")
        if res.diff:
            print(res.diff.rstrip())
        return 0

    print(f"回写完成：{res.plans_md_path} | 阶段：{res.phase_title} | 有变更：{res.changed}")
    if res.diff:
        print(res.diff.rstrip())

    if args.notify_conversation:
        cfg = load_config(args.config)
        conv_id = validate_conversation_id(args.notify_conversation)
        cwd = _resolve_cwd(args.cwd, res.plans_md_path)
        turn = send_prompt_with_config(cfg, conversation_id=conv_id, cwd=cwd, prompt=res.sync_prompt)
        if turn.outcome != "completed":
            print(f"通知会话失败（outcome={turn.outcome}）：{turn.error or turn.stderr_text}", file=sys.stderr)
            return 1
        print(f"\n[项目线程确认回复]\n{turn.response_text}")
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    raw_plan = json.loads(args.plan_json.expanduser().read_text(encoding="utf-8"))
    res = sync_plan_to_plans_md(args.plans_md, raw_plan, phase=args.phase, dry_run=True)

    if args.dry_run or not args.conversation:
        print(res.review_prompt)
        return 0

    cfg = load_config(args.config)
    conv_id = validate_conversation_id(args.conversation)
    cwd = _resolve_cwd(args.cwd, res.plans_md_path)
    turn = send_prompt_with_config(cfg, conversation_id=conv_id, cwd=cwd, prompt=res.review_prompt)
    if turn.outcome != "completed":
        print(f"发送评审请求失败（outcome={turn.outcome}）：{turn.error or turn.stderr_text}", file=sys.stderr)
        return 1
    print(turn.response_text)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "compile":
            return _cmd_compile(args)
        if args.command == "sync-back":
            return _cmd_sync_back(args)
        if args.command == "review":
            return _cmd_review(args)
    except (FileNotFoundError, json.JSONDecodeError, PlanError, ConfigError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
