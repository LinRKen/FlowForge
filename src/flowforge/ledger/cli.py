"""CLI and hot-switch orchestrator for remote-agy-admin multi-harness threads."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from .adapters import build_adapter
from .adapters.base import HarnessAdapter
from .config import HarnessConfig, load_config
from .ledger import CanonicalLedger, compact_delta_turns, thread_flock
from .models import (
    CanonicalTurn,
    HarnessBinding,
    ThreadEntry,
    load_threads_registry,
    now_sh_iso,
    save_threads_registry,
)
from .rules_injector import collect_always_on_rules


def _adapter_for(cfg: HarnessConfig, harness_name: str) -> HarnessAdapter:
    return build_adapter(harness_name, cfg.get_profile(harness_name))


def _find_thread(entries: list[ThreadEntry], name: str) -> ThreadEntry:
    for e in entries:
        if e.name == name:
            return e
    raise KeyError(f"Thread {name!r} not found in threads.json")


def _pull_binding(
    adapter: HarnessAdapter,
    binding: HarnessBinding,
    cwd: str,
    ledger: CanonicalLedger,
    harness_name: str,
) -> list[CanonicalTurn]:
    raw_turns = adapter.read_delta(binding, cwd)
    return ledger.append_turns(harness_name, raw_turns)


def _push_binding(
    adapter: HarnessAdapter,
    entry: ThreadEntry,
    harness_name: str,
    ledger: CanonicalLedger,
    cfg: HarnessConfig,
    *,
    eager: bool,
    skip_seqs: set[int] | None = None,
) -> None:
    all_turns = ledger.read_turns()
    binding = entry.bindings.get(harness_name)
    skip_seqs = skip_seqs or set()

    if binding is None:
        delta = compact_delta_turns(all_turns)
        entry.bindings[harness_name] = adapter.create_cold_session(
            entry.name,
            entry.cwd,
            delta,
            eager=eager,
            workspace_root=cfg.workspace_root,
        )
        return

    ok, lock_msg = adapter.check_lock(binding)
    if not ok:
        raise RuntimeError(lock_msg)

    delta_raw = [t for t in all_turns if t.seq > binding.synced_up_to_seq and t.seq not in skip_seqs]
    if not delta_raw:
        binding.synced_up_to_seq = ledger.latest_seq()
        return

    delta = compact_delta_turns(delta_raw)
    adapter.write_delta(
        binding,
        delta,
        entry.cwd,
        eager=eager,
        workspace_root=cfg.workspace_root,
    )


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def cmd_init(cfg: HarnessConfig, args: argparse.Namespace) -> int:
    _, entries = load_threads_registry(cfg.threads_file, cfg.ledgers_dir, cfg.default_harness)
    existing = next((e for e in entries if e.name == args.project), None)
    harness = args.harness or cfg.default_harness
    cfg.get_profile(harness)

    if existing is None:
        group = args.group
        if not args.cwd:
            if group and args.thread_type == "lead":
                cwd = str((cfg.workspace_root / "projects" / group / "_lead").as_posix())
            elif group:
                cwd = str((cfg.workspace_root / "projects" / group / args.project).as_posix())
            else:
                cwd = str(cfg.workspace_root.as_posix())
        else:
            cwd = args.cwd
        default_name = f"{group}__{args.project}.jsonl" if group else f"{args.project}.jsonl"
        ledger_path = str((cfg.ledgers_dir / default_name).as_posix())
        bindings: dict[str, HarnessBinding | None] = {}
        if args.session_id:
            bindings[harness] = HarnessBinding(session_id=args.session_id)
        else:
            adapter = _adapter_for(cfg, harness)
            bindings[harness] = adapter.create_cold_session(
                args.project, cwd, [], eager=True, workspace_root=cfg.workspace_root
            )
        plans_md = str((Path(cwd) / "PLANS.md").as_posix()) if (group and args.thread_type == "project") else None
        entry = ThreadEntry(
            name=args.project,
            thread_type=args.thread_type,
            group=group,
            conversation_id=bindings[harness].session_id if bindings.get(harness) else None,
            cwd=cwd,
            plans_md=plans_md,
            plans_js=None,
            created_at=now_sh_iso(),
            active_harness=harness,
            ledger_file=ledger_path,
            bindings=bindings,
        )
        entries.append(entry)
    else:
        entry = existing
        if args.session_id:
            entry.bindings[harness] = HarnessBinding(session_id=args.session_id)
            entry.active_harness = harness

    with thread_flock(cfg.ledgers_dir / ".locks", entry.name):
        ledger = CanonicalLedger(Path(entry.ledger_file))
        b = entry.bindings.get(entry.active_harness)
        if b is not None:
            _pull_binding(_adapter_for(cfg, entry.active_harness), b, entry.cwd, ledger, entry.active_harness)
            b.synced_up_to_seq = ledger.latest_seq()
        save_threads_registry(cfg.threads_file, entries)
        latest = ledger.latest_seq()

    if args.as_json:
        _emit_json({"ok": True, "action": "init", "thread": entry.to_dict(), "ledger_seq": latest})
    else:
        print(
            f"Initialized thread {entry.name!r}: active_harness={entry.active_harness}, "
            f"session_id={entry.conversation_id}, ledger_seq={latest}"
        )
    return 0


def cmd_sync(cfg: HarnessConfig, args: argparse.Namespace) -> int:
    _, entries = load_threads_registry(cfg.threads_file, cfg.ledgers_dir, cfg.default_harness)
    entry = _find_thread(entries, args.project)
    src_harness = args.from_harness or entry.active_harness

    with thread_flock(cfg.ledgers_dir / ".locks", entry.name):
        ledger = CanonicalLedger(Path(entry.ledger_file))
        skip_map: dict[str, set[int]] = {}

        src_b = entry.bindings.get(src_harness)
        if src_b is not None:
            appended = _pull_binding(_adapter_for(cfg, src_harness), src_b, entry.cwd, ledger, src_harness)
            skip_map[src_harness] = {t.seq for t in appended}
            src_b.synced_up_to_seq = ledger.latest_seq()

        targets: list[str] = []
        if args.all:
            targets = [k for k, v in entry.bindings.items() if v is not None and k != src_harness]
        elif args.to_harness:
            targets = [args.to_harness]

        for tgt in targets:
            tb = entry.bindings.get(tgt)
            if tb is not None and tgt != src_harness:
                tgt_appended = _pull_binding(_adapter_for(cfg, tgt), tb, entry.cwd, ledger, tgt)
                skip_map.setdefault(tgt, set()).update(t.seq for t in tgt_appended)
            _push_binding(
                _adapter_for(cfg, tgt),
                entry,
                tgt,
                ledger,
                cfg,
                eager=args.eager,
                skip_seqs=skip_map.get(tgt),
            )

        save_threads_registry(cfg.threads_file, entries)
        latest = ledger.latest_seq()

    if args.as_json:
        _emit_json(
            {
                "ok": True,
                "action": "sync",
                "project": entry.name,
                "from_harness": src_harness,
                "targets": targets,
                "ledger_seq": latest,
                "thread": entry.to_dict(),
            }
        )
    else:
        print(f"Synced {entry.name!r}: ledger_seq={latest}, targets={targets or ['(pull-only)']}")
    return 0


def cmd_switch(cfg: HarnessConfig, args: argparse.Namespace) -> int:
    target = args.target
    cfg.get_profile(target)
    _, entries = load_threads_registry(cfg.threads_file, cfg.ledgers_dir, cfg.default_harness)
    entry = _find_thread(entries, args.project)
    old_harness = entry.active_harness

    with thread_flock(cfg.ledgers_dir / ".locks", entry.name):
        ledger = CanonicalLedger(Path(entry.ledger_file))
        skip_seqs: set[int] = set()

        old_b = entry.bindings.get(old_harness)
        if old_b is not None:
            _pull_binding(_adapter_for(cfg, old_harness), old_b, entry.cwd, ledger, old_harness)
            old_b.synced_up_to_seq = ledger.latest_seq()

        tgt_b = entry.bindings.get(target)
        if tgt_b is not None and target != old_harness:
            tgt_appended = _pull_binding(_adapter_for(cfg, target), tgt_b, entry.cwd, ledger, target)
            skip_seqs = {t.seq for t in tgt_appended}

        _push_binding(
            _adapter_for(cfg, target),
            entry,
            target,
            ledger,
            cfg,
            eager=args.eager,
            skip_seqs=skip_seqs,
        )

        entry.active_harness = target
        entry.sync_mirrored_conversation_id()
        save_threads_registry(cfg.threads_file, entries)
        latest = ledger.latest_seq()

    new_b = entry.bindings[target]
    assert new_b is not None
    if args.as_json:
        _emit_json(
            {
                "ok": True,
                "action": "switch",
                "project": entry.name,
                "old_harness": old_harness,
                "active_harness": target,
                "session_id": new_b.session_id,
                "ledger_seq": latest,
                "synced_up_to_seq": new_b.synced_up_to_seq,
                "pending_delta_from_seq": new_b.pending_delta_from_seq,
                "thread": entry.to_dict(),
            }
        )
    else:
        print(
            f"Switched {entry.name!r}: {old_harness} -> {target} | "
            f"session_id={new_b.session_id} | ledger_seq={latest} | synced_up_to={new_b.synced_up_to_seq}"
        )
    return 0


def cmd_status(cfg: HarnessConfig, args: argparse.Namespace) -> int:
    _, entries = load_threads_registry(cfg.threads_file, cfg.ledgers_dir, cfg.default_harness)
    if args.as_json:
        items = []
        for e in entries:
            latest = CanonicalLedger(Path(e.ledger_file)).latest_seq()
            items.append({"thread": e.to_dict(), "ledger_seq": latest})
        _emit_json({"ok": True, "action": "status", "items": items})
        return 0
    if not entries:
        print("(no threads registered)")
        return 0
    for e in entries:
        ledger = CanonicalLedger(Path(e.ledger_file))
        latest = ledger.latest_seq()
        b_summary = []
        for h, b in sorted(e.bindings.items()):
            if b is None:
                continue
            pend = f" pending_from={b.pending_delta_from_seq}" if b.pending_delta_from_seq else ""
            b_summary.append(f"{h}:{b.synced_up_to_seq}/{latest}{pend}({b.session_id[:8]})")
        print(f"- {e.name} | active={e.active_harness} | seq={latest} | bindings=[{', '.join(b_summary)}]")
    return 0


def cmd_open(cfg: HarnessConfig, args: argparse.Namespace) -> int:
    _, entries = load_threads_registry(cfg.threads_file, cfg.ledgers_dir, cfg.default_harness)
    entry = _find_thread(entries, args.project)
    target = args.harness or entry.active_harness
    cfg.get_profile(target)

    if args.dry_run:
        # Read-only: NEVER mutate threads.json during --dry-run!
        binding = entry.bindings.get(target)
        adapter = _adapter_for(cfg, target)
        tui_cmd_str = None
        if binding is not None:
            cmd, extra_env = adapter.build_tui_cmd(binding, entry.cwd, cfg.workspace_root)
            env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(extra_env.items()))
            tui_cmd_str = f"cd {shlex.quote(entry.cwd)} && {env_prefix} {shlex.join(cmd)}".strip()
        wrapper = Path(__file__).resolve().parents[1] / "ra-thread"
        cfg_flag = f"--config {shlex.quote(str(args.config))} " if args.config else ""
        open_cmd = f"{shlex.quote(str(wrapper))} {cfg_flag}open {shlex.quote(entry.name)} {shlex.quote(target)}".strip()
        if args.as_json:
            _emit_json(
                {
                    "ok": True,
                    "action": "open_dry_run",
                    "project": entry.name,
                    "target_harness": target,
                    "cwd": entry.cwd,
                    "open_command": open_cmd,
                    "native_tui_command": tui_cmd_str,
                }
            )
        else:
            print(tui_cmd_str or open_cmd)
        return 0

    ns = argparse.Namespace(project=entry.name, target=target, eager=True, as_json=False)
    cmd_switch(cfg, ns)

    _, entries = load_threads_registry(cfg.threads_file, cfg.ledgers_dir, cfg.default_harness)
    entry = _find_thread(entries, args.project)
    binding = entry.bindings[target]
    assert binding is not None
    adapter = _adapter_for(cfg, target)
    cmd, extra_env = adapter.build_tui_cmd(binding, entry.cwd, cfg.workspace_root)

    os.chdir(entry.cwd)
    merged_env = os.environ.copy()
    merged_env["PATH"] = f"{os.path.expanduser('~/.local/bin')}:/usr/local/bin:{merged_env.get('PATH', '')}"
    merged_env.update(extra_env)
    os.execvpe(cmd[0], cmd, merged_env)
    return 0


def cmd_rewind(cfg: HarnessConfig, args: argparse.Namespace) -> int:
    to_seq = int(args.to_seq)
    if to_seq < 0:
        raise ValueError(f"--to-seq must be >= 0, got {to_seq}")

    _, entries = load_threads_registry(cfg.threads_file, cfg.ledgers_dir, cfg.default_harness)
    entry = _find_thread(entries, args.project)
    active = entry.active_harness

    with thread_flock(cfg.ledgers_dir / ".locks", entry.name):
        ledger = CanonicalLedger(Path(entry.ledger_file))
        active_b = entry.bindings.get(active)
        if active_b is not None:
            _pull_binding(_adapter_for(cfg, active), active_b, entry.cwd, ledger, active)
            active_b.synced_up_to_seq = ledger.latest_seq()

        latest_before = ledger.latest_seq()
        if to_seq > latest_before:
            raise ValueError(f"--to-seq ({to_seq}) exceeds latest ledger seq ({latest_before})")

        kept, dropped, backup_path = ledger.truncate_to_seq(to_seq)

        invalidated: list[str] = []
        for h_name in list(entry.bindings.keys()):
            b = entry.bindings.get(h_name)
            if b is None:
                entry.bindings.pop(h_name, None)
                continue
            if b.synced_up_to_seq > to_seq or (dropped and h_name == active):
                entry.bindings.pop(h_name, None)
                invalidated.append(h_name)
            elif b.pending_delta_from_seq is not None and int(b.pending_delta_from_seq) > to_seq:
                b.pending_delta_from_seq = None

        if entry.bindings.get(active) is None:
            if active == "agy" and not args.eager:
                # Lazy rebuild: leave bindings['agy'] absent so next user prompt allocates a fresh UUID
                pass
            else:
                adapter = _adapter_for(cfg, active)
                delta = compact_delta_turns(kept)
                entry.bindings[active] = adapter.create_cold_session(
                    entry.name,
                    entry.cwd,
                    delta,
                    eager=args.eager,
                    workspace_root=cfg.workspace_root,
                )

        entry.sync_mirrored_conversation_id()
        save_threads_registry(cfg.threads_file, entries)

    session_pending = active == "agy" and entry.bindings.get("agy") is None
    if args.as_json:
        _emit_json(
            {
                "ok": True,
                "action": "rewind",
                "project": entry.name,
                "to_seq": to_seq,
                "kept_count": len(kept),
                "dropped_count": len(dropped),
                "dropped_turns": [t.to_dict() for t in dropped],
                "backup_file": backup_path,
                "invalidated_harnesses": invalidated,
                "active_harness": active,
                "session_id": entry.conversation_id,
                "session_pending": session_pending,
                "thread": entry.to_dict(),
            }
        )
    else:
        print(
            f"Rewound {entry.name!r} to seq={to_seq}: kept={len(kept)}, dropped={len(dropped)}, "
            f"active={active}, session_pending={session_pending}"
        )
    return 0


def cmd_doctor(cfg: HarnessConfig, args: argparse.Namespace) -> int:
    r1_rules = collect_always_on_rules(cfg.workspace_root)
    profiles_out = {}
    for name in sorted(cfg.profiles):
        adapter = _adapter_for(cfg, name)
        ok, msg = adapter.check_env(cfg.workspace_root)
        profiles_out[name] = {"driver": cfg.profiles[name].get("driver"), "ok": ok, "message": msg}
    if args.as_json:
        _emit_json(
            {
                "ok": True,
                "action": "doctor",
                "workspace_root": str(cfg.workspace_root),
                "threads_file": str(cfg.threads_file),
                "ledgers_dir": str(cfg.ledgers_dir),
                "r1_always_on": [name for name, _ in r1_rules],
                "profiles": profiles_out,
            }
        )
        return 0
    print(f"workspace_root: {cfg.workspace_root}")
    print(f"threads_file:   {cfg.threads_file}")
    print(f"ledgers_dir:    {cfg.ledgers_dir}")
    print(f"R1 always_on:   {[name for name, _ in r1_rules]}")
    for name, info in profiles_out.items():
        tag = "OK" if info["ok"] else "WARN"
        print(f"  [{tag}] {name} ({info['driver']}): {info['message']}")
    return 0


def cmd_append_summary(cfg: HarnessConfig, args: argparse.Namespace) -> int:
    summary_text = (
        Path(args.summary_file).read_text(encoding="utf-8").strip()
        if getattr(args, "summary_file", None)
        else str(getattr(args, "summary", "") or "").strip()
    )
    if not summary_text:
        raise ValueError("Either --summary or --summary-file must be provided and non-empty")
    title = str(getattr(args, "title", "") or "").strip() or "作战群归档摘要"
    origin = str(getattr(args, "origin_harness", "") or "").strip() or "teamwork-archive"
    tool_summary = str(getattr(args, "tool_summary", "") or "").strip()

    _, entries = load_threads_registry(cfg.threads_file, cfg.ledgers_dir, cfg.default_harness)
    entry = _find_thread(entries, args.project)
    active = entry.active_harness

    with thread_flock(cfg.ledgers_dir / ".locks", entry.name):
        ledger = CanonicalLedger(Path(entry.ledger_file))
        active_b = entry.bindings.get(active)
        if active_b is not None:
            _pull_binding(_adapter_for(cfg, active), active_b, entry.cwd, ledger, active)
            active_b.synced_up_to_seq = ledger.latest_seq()

        appended = ledger.append_turns(
            origin,
            [
                {
                    "user_text": f"[作战群归档摘要] {title}",
                    "assistant_text": summary_text,
                    "tool_summary": tool_summary,
                }
            ],
        )
        if not getattr(args, "no_push", False) and active_b is not None:
            _push_binding(
                _adapter_for(cfg, active),
                entry,
                active,
                ledger,
                cfg,
                eager=bool(getattr(args, "eager", False)),
            )
        save_threads_registry(cfg.threads_file, entries)
        latest = ledger.latest_seq()

    if args.as_json:
        _emit_json(
            {
                "ok": True,
                "action": "append_summary",
                "project": entry.name,
                "active_harness": active,
                "appended_count": len(appended),
                "appended_seq": appended[-1].seq if appended else None,
                "ledger_seq": latest,
                "thread": entry.to_dict(),
            }
        )
    else:
        print(f"Appended summary to {entry.name!r}: ledger_seq={latest} (+{len(appended)})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ra-thread", description="remote-agy-admin multi-harness thread manager")
    p.add_argument("--config", help="Path to harnesses.json (default: auto-detect or RA_HARNESS_CONFIG)")
    p.add_argument("--json", dest="as_json", action="store_true", help="Emit single-line JSON output")
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Register or upgrade a project thread to v2")
    p_init.add_argument("project")
    p_init.add_argument("--harness", default=None)
    p_init.add_argument("--session-id", default=None)
    p_init.add_argument("--group", default=None)
    p_init.add_argument("--cwd", default=None)
    p_init.add_argument("--thread-type", default="project")

    sub.add_parser("status", help="Show thread bindings and sync watermarks")

    p_sync = sub.add_parser("sync", help="Pull native history into Canonical Ledger and optionally push")
    p_sync.add_argument("project")
    p_sync.add_argument("--from", dest="from_harness", default=None)
    p_sync.add_argument("--to", dest="to_harness", default=None)
    p_sync.add_argument("--all", action="store_true")
    p_sync.add_argument("--eager", action="store_true")

    p_sw = sub.add_parser("switch", help="Hot-switch active_harness for a project thread")
    p_sw.add_argument("project")
    p_sw.add_argument("target")
    p_sw.add_argument("--eager", action="store_true", help="Force immediate official sync turn when switching to agy")

    p_open = sub.add_parser("open", help="Sync/switch and launch native interactive TUI")
    p_open.add_argument("project")
    p_open.add_argument("harness", nargs="?", default=None)
    p_open.add_argument("--dry-run", action="store_true")

    p_rew = sub.add_parser("rewind", help="Rewind Canonical Ledger to seq and rebuild/invalidate bindings")
    p_rew.add_argument("project")
    p_rew.add_argument("--to-seq", type=int, required=True)
    p_rew.add_argument("--eager", action="store_true", help="Force immediate rebuild when active_harness is agy")

    p_sum = sub.add_parser("append-summary", help="Append a War Room squash-merge summary turn into main ledger")
    p_sum.add_argument("project")
    p_sum.add_argument("--title", default="")
    p_sum.add_argument("--summary", default="")
    p_sum.add_argument("--summary-file", default="")
    p_sum.add_argument("--origin-harness", default="teamwork-archive")
    p_sum.add_argument("--tool-summary", default="")
    p_sum.add_argument("--eager", action="store_true")
    p_sum.add_argument("--no-push", action="store_true")

    sub.add_parser("doctor", help="Check CLI binaries, R1 rules, and Codex trust settings")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    dispatch = {
        "init": cmd_init,
        "status": cmd_status,
        "sync": cmd_sync,
        "switch": cmd_switch,
        "open": cmd_open,
        "rewind": cmd_rewind,
        "append-summary": cmd_append_summary,
        "doctor": cmd_doctor,
    }
    return dispatch[args.command](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
