"""CLI entrypoint for `ffa-worktree` (B2/B3/B4/B5)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .vault import load_build_project
from .worktree import WorktreeManager


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ffa-worktree", description="FlowForge Build Git Worktree automation")
    p.add_argument("--project", required=True, help="Path to Build project vault dir or project.json")
    p.add_argument("--worktrees-root", default=None, help="Override worktrees root directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_c = sub.add_parser("create", help="Create a new isolated Git worktree")
    p_c.add_argument("--task", required=True, help="Short task slug")
    p_c.add_argument("--base", default="HEAD", help="Base Git ref")
    p_c.add_argument("--copy-draft", action="store_true", help="Copy dirty uncommitted diff into new worktree")
    p_c.add_argument("--parent-conv", default=None, help="Parent conversation ID")

    sub.add_parser("list", help="List worktrees for the Build project")

    p_m = sub.add_parser("merge", help="Verify and merge a worktree back into target branch")
    p_m.add_argument("wt_id")
    p_m.add_argument("--target", default=None)
    p_m.add_argument("--squash", action="store_true")
    p_m.add_argument("--no-verify", action="store_true")
    p_m.add_argument("--check", action="append", help="Approved check command to run (repeatable)")
    p_m.add_argument("-m", "--message", default=None)

    p_d = sub.add_parser("discard", help="Discard and remove a worktree")
    p_d.add_argument("wt_id")

    p_u = sub.add_parser("undo-merge", help="Reset target branch back to a pre-merge backup ref")
    p_u.add_argument("backup_ref")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    proj = load_build_project(Path(args.project))
    mgr = WorktreeManager(worktrees_root=Path(args.worktrees_root) if args.worktrees_root else None)

    if args.cmd == "create":
        res = mgr.create_worktree(
            proj,
            task_slug=args.task,
            base_ref=args.base,
            copy_dirty_draft=args.copy_draft,
            parent_conv_id=args.parent_conv,
        )
    elif args.cmd == "list":
        res = {"items": mgr.list_worktrees(proj.project_id)}
    elif args.cmd == "merge":
        res = mgr.merge_worktree(
            proj,
            args.wt_id,
            run_verify=not args.no_verify,
            selected_checks=args.check,
            target_branch=args.target,
            squash=args.squash,
            commit_message=args.message,
        )
    elif args.cmd == "discard":
        res = mgr.discard_worktree(proj, args.wt_id)
    elif args.cmd == "undo-merge":
        res = mgr.undo_merge(proj, args.backup_ref)
    else:
        raise ValueError(f"Unknown command: {args.cmd}")

    print(json.dumps(res, ensure_ascii=False))
    return 1 if res.get("ok") is False or (res.get("push") or {}).get("ok") is False else 0


if __name__ == "__main__":
    sys.exit(main())
