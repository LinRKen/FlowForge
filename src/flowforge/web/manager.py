"""Unified conversation execution coordinator, SQLite-backed SSE hub, message queue (B7), and two-stage interrupt (D4)."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from flowforge.agy.ids import validate_conversation_id
from flowforge.config import ALLOWED_AGY_MODES, FlowForgeConfig
from flowforge.errors import ExecutorError, RunConflictError
from flowforge.events_db import RuntimeStateDB
from flowforge.ra_bridge import (
    append_turn_outcome_to_ledger,
    is_ra_enabled,
    sync_thread as ra_sync_thread,
)
from flowforge.runners import run_harness_turn
from flowforge.teamwork.blackboard import maybe_refresh_group_blackboard
from flowforge.web.chats import (
    bind_initial_agy_session,
    ensure_chat_harness_config,
    resolve_any_thread_entry,
    touch_chat_updated_at,
)
from flowforge.web.checkpoints import (
    capture_turn_before,
    clear_pre_rewind_backup,
    finalize_turn_checkpoint,
)
from flowforge.web.threads import rebind_ra_agy_session
from flowforge.web.traces import (
    TurnTraceCollector,
    append_raw_trace_archive,
    append_trace_record,
    traces_dir_for_config,
)


def _list_linux_descendant_pids(root_pid: int) -> list[int]:
    """Best-effort recursive scan of /proc/<pid>/task/*/children for Linux orphan cleanup."""
    seen: set[int] = set()
    queue: deque[int] = deque([root_pid])
    descendants: list[int] = []
    while queue:
        pid = queue.popleft()
        task_dir = Path(f"/proc/{pid}/task")
        if not task_dir.is_dir():
            continue
        try:
            for task in task_dir.iterdir():
                ch_file = task / "children"
                if not ch_file.is_file():
                    continue
                try:
                    raw = ch_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                for tok in raw.split():
                    if tok.isdigit():
                        cpid = int(tok)
                        if cpid != root_pid and cpid not in seen:
                            seen.add(cpid)
                            descendants.append(cpid)
                            queue.append(cpid)
        except OSError:
            continue
    return descendants


def _signal_process_tree(proc: subprocess.Popen[str], sig: int) -> bool:
    """Deliver signal to the process group (and Linux descendants if needed)."""
    if proc.poll() is not None:
        return False
    sent = False
    try:
        pgid = os.getpgid(proc.pid)
        if pgid > 0:
            os.killpg(pgid, sig)
            sent = True
    except OSError:
        pass
    if not sent:
        try:
            proc.send_signal(sig)
            sent = True
        except OSError:
            pass
    if sig in (signal.SIGTERM, signal.SIGKILL):
        for cpid in _list_linux_descendant_pids(proc.pid):
            try:
                os.kill(cpid, sig)
            except OSError:
                pass
    return sent


class RunManager:
    """Manage live chat/Build turns, SQLite monotonic SSE events, FIFO message queues, and safe interrupts."""

    def __init__(
        self,
        config: FlowForgeConfig,
        *,
        max_history: int = 800,
        interrupt_grace_seconds: float = 4.5,
        interrupt_term_seconds: float = 2.0,
    ) -> None:
        self.config = config
        self._max_history = max_history
        self._interrupt_grace_seconds = max(0.2, float(interrupt_grace_seconds))
        self._interrupt_term_seconds = max(0.2, float(interrupt_term_seconds))
        self._lock = threading.RLock()

        db_path = config.runs_dir.expanduser().resolve().parent / "events.sqlite3"
        self.state_db = RuntimeStateDB(db_path)

        # Per-conversation unified runtime state, mutex, and SSE broadcast channels
        self._conv_active: dict[str, dict[str, Any]] = {}
        self._conv_threads: dict[str, threading.Thread] = {}
        self._conv_procs: dict[str, subprocess.Popen[str]] = {}
        self._conv_collectors: dict[str, TurnTraceCollector] = {}
        self._conv_history: dict[str, deque[dict[str, Any]]] = {}
        self._conv_subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]]] = {}
        self._external_active_threads: dict[str, dict[str, Any]] = {}
        self._closing_build_threads: set[str] = set()
        self._on_chat_idle_cb: Callable[[str], None] | None = None

    def set_on_chat_idle(self, cb: Callable[[str], None] | None) -> None:
        self._on_chat_idle_cb = cb

    def is_conversation_active(self, conversation_id: str) -> bool:
        conv_id = validate_conversation_id(conversation_id)
        with self._lock:
            th = self._conv_threads.get(conv_id)
            if th is not None and th.is_alive():
                return True
            return conv_id in self._conv_active

    def is_thread_active(self, thread_entry: dict[str, Any] | None) -> bool:
        """Check whether a logical thread or any of its bound sessions is currently active."""
        if not thread_entry:
            return False
        tname = thread_entry.get("name")
        with self._lock:
            if isinstance(tname, str) and (tname in self._external_active_threads or tname in self._closing_build_threads):
                return True
            for slot in self._conv_active.values():
                if isinstance(tname, str) and tname and slot.get("thread_name") == tname:
                    return True
        sids: set[str] = set()
        if isinstance(thread_entry.get("conversation_id"), str) and thread_entry["conversation_id"]:
            sids.add(thread_entry["conversation_id"])
        bindings = thread_entry.get("bindings") or {}
        if isinstance(bindings, dict):
            for b in bindings.values():
                if isinstance(b, dict) and isinstance(b.get("session_id"), str) and b["session_id"]:
                    sids.add(b["session_id"])
        for sid in sids:
            try:
                if self.is_conversation_active(sid):
                    return True
            except ValueError:
                continue
        return False

    @contextmanager
    def reserve_build_task(self, entry: dict[str, Any]):
        name = entry["name"]
        with self._lock:
            if self.is_thread_active(entry):
                raise RunConflictError("任务正在对话或验收，请等待完成后重试。")
            if self.state_db.list_queue(entry["conversation_id"]):
                raise RunConflictError("任务仍有排队消息，请等消息完成或清空队列后重试。")
            self._closing_build_threads.add(name)
        try:
            yield
        finally:
            with self._lock:
                self._closing_build_threads.discard(name)

    def _build_turn_options(self, cfg, entry, harness):
        from flowforge.web.build_threads import build_turn_options

        if entry["name"] in self._closing_build_threads:
            raise RunConflictError("正在验收此任务，请稍后再发送消息。")
        if harness != entry["active_harness"]:
            raise ExecutorError("请先在项目线程中切换执行引擎。")
        return build_turn_options(cfg, entry, harness)

    def try_acquire_external_thread_slot(
        self,
        thread_name: str,
        *,
        kind: str,
        run_id: str,
        harness: str,
        cwd: str,
        prompt: str,
    ) -> bool:
        """Reserve an exclusive logical thread slot for a War Room / Build group branch turn."""
        cleaned = str(thread_name or "").strip()
        if not cleaned:
            return False
        with self._lock:
            if cleaned in self._external_active_threads:
                return False
            for slot in self._conv_active.values():
                if slot.get("thread_name") == cleaned:
                    return False
            entry = resolve_any_thread_entry(self.config, cleaned)
            if entry is not None and (entry.get("build") or self.is_thread_active(entry)):
                return False
            self._external_active_threads[cleaned] = {
                "kind": kind,
                "run_id": run_id,
                "thread_name": cleaned,
                "harness": harness,
                "cwd": cwd,
                "prompt": prompt,
                "started_at": datetime.now(self.config.timezone).isoformat(timespec="seconds"),
            }
            return True

    def release_external_thread_slot(self, thread_name: str, *, run_id: str | None = None) -> None:
        cleaned = str(thread_name or "").strip()
        if not cleaned:
            return
        with self._lock:
            cur = self._external_active_threads.get(cleaned)
            if cur is None:
                return
            if run_id is not None and cur.get("run_id") != run_id:
                return
            self._external_active_threads.pop(cleaned, None)

    def get_conversation_status(self, conversation_id: str) -> dict[str, Any]:
        conv_id = validate_conversation_id(conversation_id)
        with self._lock:
            slot = self._conv_active.get(conv_id)
            if slot is None:
                return {
                    "active": False,
                    "conversation_id": conv_id,
                    "queue_length": len(self.state_db.list_queue(conv_id)),
                }
            proc = self._conv_procs.get(conv_id)
            pid = proc.pid if (proc is not None and proc.poll() is None) else slot.get("pid")
            return {
                "active": True,
                **slot,
                "pid": pid,
                "queue_length": len(self.state_db.list_queue(conv_id)),
            }

    def list_active_conversations(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            conv_ids = list(self._conv_active.keys())
        return {cid: self.get_conversation_status(cid) for cid in conv_ids}

    def list_active_turn_summaries(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        with self._lock:
            items = list(self._conv_active.items())
            procs = dict(self._conv_procs)
        for cid, slot in items:
            proc = procs.get(cid)
            pid = proc.pid if (proc is not None and proc.poll() is None) else slot.get("pid")
            tname = slot.get("thread_name")
            out.append(
                {
                    "scope": slot.get("source") or "chat",
                    "harness": str(slot.get("harness") or "agy"),
                    "conversation_id": cid,
                    "thread_name": tname,
                    "label": str(tname or cid),
                    "pid": pid,
                }
            )
        return out

    def active_task_count(self) -> int:
        with self._lock:
            live_ids: set[int] = set()
            for th in self._conv_threads.values():
                if th.is_alive():
                    live_ids.add(id(th))
            return max(len(live_ids), len(self._conv_active)) + len(self._external_active_threads)

    def _effective_config(self, overrides: dict[str, Any] | None = None) -> FlowForgeConfig:
        if not overrides:
            return self.config
        mode = overrides.get("mode", self.config.agy_mode)
        if mode == "":
            mode = None
        if mode is not None and mode not in ALLOWED_AGY_MODES:
            allowed = ", ".join(sorted(ALLOWED_AGY_MODES))
            raise ExecutorError(f"mode 必须是 {allowed} 或 null")
        model = overrides.get("model", self.config.agy_model)
        if isinstance(model, str) and not model.strip():
            model = None
        timeout = overrides.get("print_timeout", self.config.print_timeout)
        if isinstance(timeout, str) and not timeout.strip():
            timeout = None
        warn_after = overrides.get("warn_after", self.config.agy_warn_after)
        if isinstance(warn_after, str) and not warn_after.strip():
            warn_after = None
        skip_perms = overrides.get(
            "dangerously_skip_permissions",
            self.config.dangerously_skip_permissions,
        )
        if not isinstance(skip_perms, bool):
            raise ExecutorError("dangerously_skip_permissions 必须是布尔值")
        return replace(
            self.config,
            agy_mode=mode,
            agy_model=model,
            dangerously_skip_permissions=skip_perms,
            print_timeout=timeout,
            agy_warn_after=warn_after,
        )

    def _publish_conv(self, conv_id: str, event: dict[str, Any]) -> dict[str, Any]:
        base = {
            **event,
            "conversation_id": conv_id,
            "emitted_at": datetime.now(self.config.timezone).isoformat(timespec="milliseconds"),
        }
        try:
            stamped = self.state_db.append_event(f"conv:{conv_id}", base)
        except Exception:
            stamped = base
        with self._lock:
            buf = self._conv_history.setdefault(conv_id, deque(maxlen=self._max_history))
            buf.append(stamped)
            subs = list(self._conv_subscribers.get(conv_id, ()))
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, stamped)
            except RuntimeError:
                pass
        return stamped

    def subscribe_conversation(
        self,
        conv_id: str,
        loop: asyncio.AbstractEventLoop,
        *,
        from_seq: int | None = None,
    ) -> tuple[list[dict[str, Any]], asyncio.Queue[dict[str, Any] | None]]:
        cid = validate_conversation_id(conv_id)
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        with self._lock:
            if from_seq is not None and from_seq > 0:
                history = self.state_db.replay_events(f"conv:{cid}", from_seq_exclusive=from_seq)
            else:
                history = list(self._conv_history.get(cid, ()))
                if not history:
                    history = self.state_db.replay_events(f"conv:{cid}", from_seq_exclusive=0, limit=200)
            self._conv_subscribers.setdefault(cid, set()).add((loop, queue))
        return history, queue

    def unsubscribe_conversation(
        self,
        conv_id: str,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        cid = validate_conversation_id(conv_id)
        with self._lock:
            subs = self._conv_subscribers.get(cid)
            if subs is not None:
                subs.discard((loop, queue))
                if not subs:
                    self._conv_subscribers.pop(cid, None)

    def _set_conv_process(self, conv_id: str, proc: subprocess.Popen[str] | None) -> None:
        with self._lock:
            if proc is None:
                self._conv_procs.pop(conv_id, None)
                if conv_id in self._conv_active:
                    self._conv_active[conv_id]["pid"] = None
            else:
                self._conv_procs[conv_id] = proc
                if conv_id in self._conv_active:
                    self._conv_active[conv_id]["pid"] = proc.pid

    # ------------------------------------------------------------------
    # B7 Per-Conversation FIFO Message Queue
    # ------------------------------------------------------------------
    def enqueue_chat_message(
        self,
        conv_id: str,
        *,
        prompt: str,
        cwd: Path | str,
        thread_entry: dict[str, Any] | None = None,
        harness: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        images: list[str] | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = validate_conversation_id(conv_id)
        tname = str(thread_entry.get("name") or "") if isinstance(thread_entry, dict) else ""
        with self._lock:
            if thread_entry and thread_entry.get("build"):
                options = self._build_turn_options(self.config, thread_entry, harness or thread_entry["active_harness"])
                cwd = options["cwd"]
            item = self.state_db.enqueue_message(
                cid, prompt=prompt, thread_name=tname, cwd=str(Path(cwd).expanduser().resolve()),
                harness=harness, model=model, effort=effort, mode=mode, images=images, overrides=overrides,
            )
        self._publish_conv(cid, {"type": "queue_updated", "items": self.state_db.list_queue(cid)})
        return item

    def list_queued_messages(self, conv_id: str) -> list[dict[str, Any]]:
        cid = validate_conversation_id(conv_id)
        return self.state_db.list_queue(cid)

    def update_queued_message(self, conv_id: str, item_id: str, *, prompt: str) -> dict[str, Any] | None:
        cid = validate_conversation_id(conv_id)
        updated = self.state_db.update_queued_message(cid, item_id, prompt=prompt)
        if updated is not None:
            self._publish_conv(cid, {"type": "queue_updated", "items": self.state_db.list_queue(cid)})
        return updated

    def delete_queued_message(self, conv_id: str, item_id: str) -> bool:
        cid = validate_conversation_id(conv_id)
        ok = self.state_db.delete_queued_message(cid, item_id)
        if ok:
            self._publish_conv(cid, {"type": "queue_updated", "items": self.state_db.list_queue(cid)})
        return ok

    def clear_queued_messages(self, conv_id: str) -> int:
        cid = validate_conversation_id(conv_id)
        count = self.state_db.clear_queue(cid)
        if count > 0:
            self._publish_conv(cid, {"type": "queue_updated", "items": []})
        return count

    def _maybe_dispatch_next_queued(self, conv_id: str, *, thread_name: str, fallback_cwd: Path) -> None:
        """Auto-dispatch the next FIFO queued message when a turn finishes cleanly."""
        nxt = self.state_db.pop_next_queued(conv_id)
        if nxt is None:
            return
        self._publish_conv(conv_id, {"type": "queue_updated", "items": self.state_db.list_queue(conv_id)})
        fresh_entry = resolve_any_thread_entry(self.config, thread_name or conv_id)
        target_cid = str((fresh_entry or {}).get("conversation_id") or conv_id)
        target_cwd = Path(nxt.get("cwd") or (fresh_entry or {}).get("cwd") or fallback_cwd)
        overrides = dict(nxt.get("overrides") or {})
        if nxt.get("model"):
            overrides["model"] = nxt["model"]
        if nxt.get("mode"):
            overrides["mode"] = nxt["mode"]
        try:
            self.send_chat_async(
                conversation_id=target_cid,
                cwd=target_cwd,
                prompt=str(nxt["prompt"]),
                overrides=overrides,
                harness=nxt.get("harness"),
                effort=nxt.get("effort"),
                images=nxt.get("images") or None,
                thread_entry=fresh_entry,
            )
        except Exception as exc:
            self._publish_conv(
                conv_id,
                {"type": "queue_dispatch_error", "item_id": nxt.get("id"), "error": str(exc)},
            )

    def send_chat_async(
        self,
        *,
        conversation_id: str,
        cwd: Path,
        prompt: str,
        overrides: dict[str, Any] | None = None,
        harness: str | None = None,
        effort: str | None = None,
        images: list[str] | None = None,
        thread_entry: dict[str, Any] | None = None,
        extra_instructions: str | None = None,
        add_dirs: list[str] | None = None,
        no_server: bool = False,
        command_wrapper: Callable[[list[str]], list[str]] | None = None,
    ) -> str:
        """Execute a single interactive workbench prompt on conversation_id and broadcast SSE events."""
        eff_cfg = self._effective_config(overrides)
        conv_id = validate_conversation_id(conversation_id)
        if not isinstance(prompt, str) or not prompt.strip():
            raise ExecutorError("prompt 不能为空。")
        resolved_cwd = Path(cwd).expanduser().resolve()

        eff_harness = str(
            harness
            or (thread_entry.get("active_harness") if isinstance(thread_entry, dict) else None)
            or "agy"
        ).strip()
        thread_name = str(thread_entry.get("name") or "") if isinstance(thread_entry, dict) else ""
        is_chat = isinstance(thread_entry, dict) and (
            thread_entry.get("registry") == "chat" or thread_entry.get("thread_type") == "chat"
        )
        is_build = bool(thread_entry and thread_entry.get("registry") == "build")
        uses_chat_ledger = is_chat or is_build
        chat_hcfg = ensure_chat_harness_config(eff_cfg) if uses_chat_ledger else None

        stamp = datetime.now(eff_cfg.timezone).strftime("%Y%m%d-%H%M%S")
        started_at_iso = datetime.now(eff_cfg.timezone).isoformat(timespec="seconds")
        turn_id = f"chat-{stamp}-{uuid4().hex[:6]}"
        ready = threading.Event()
        errors: list[BaseException] = []
        collector = TurnTraceCollector(
            trace_id=turn_id,
            conversation_id=conv_id,
            harness=eff_harness,
            prompt=prompt,
            thread_name=thread_name or None,
            started_at=started_at_iso,
        )

        def _on_event(ev: dict[str, Any]) -> None:
            collector.ingest_event(ev)
            self._publish_conv(
                conv_id,
                {
                    "type": "stream_event",
                    "turn_id": turn_id,
                    "source": "workbench",
                    "harness": eff_harness,
                    "payload": ev,
                },
            )

        def _worker() -> None:
            pre_snap: dict[str, Any] | None = None
            if is_chat and thread_name:
                try:
                    clear_pre_rewind_backup(eff_cfg, thread_name)
                    pre_snap = capture_turn_before(eff_cfg, thread_name, resolved_cwd)
                except Exception:
                    pre_snap = None
            self._publish_conv(
                conv_id,
                {
                    "type": "chat_start",
                    "turn_id": turn_id,
                    "source": "workbench",
                    "harness": eff_harness,
                    "thread_name": thread_name or None,
                    "prompt": prompt,
                    "cwd": str(resolved_cwd),
                },
            )
            ready.set()
            turn_outcome = "failed"
            try:
                res = run_harness_turn(
                    eff_harness,
                    prompt,
                    conversation_id=conv_id,
                    cwd=resolved_cwd,
                    config=eff_cfg,
                    thread_entry=thread_entry,
                    mode=eff_cfg.agy_mode,
                    model=eff_cfg.agy_model,
                    effort=effort,
                    images=images,
                    dangerously_skip_permissions=eff_cfg.dangerously_skip_permissions,
                    enable_ui_questions=True,
                    enable_skills=True,
                    print_timeout=eff_cfg.print_timeout,
                    warn_after=eff_cfg.agy_warn_after,
                    extra_instructions=extra_instructions,
                    add_dirs=add_dirs,
                    no_server=no_server,
                    command_wrapper=command_wrapper,
                    state_db=self.state_db,
                    turn_meta={
                        "scope": "build" if is_build else "chat" if is_chat else "ra",
                        "chat_id": thread_name or conv_id,
                        "conv_id": conv_id,
                        "thread_name": thread_name or None,
                        "cwd": str(resolved_cwd),
                        "mode": eff_cfg.agy_mode,
                        "model": eff_cfg.agy_model,
                        "effort": effort,
                        "images": list(images or []),
                    },
                    on_event=_on_event,
                    on_process=lambda proc: self._set_conv_process(conv_id, proc),
                )
                turn_outcome = res.outcome
                final_conv_id = res.conversation_id or conv_id
                collector.conversation_id = final_conv_id
                traces_dir = traces_dir_for_config(eff_cfg)
                try:
                    rec = collector.build_record(
                        response_text=res.response_text,
                        completed_at=res.completed_at,
                        duration_seconds=res.duration_seconds,
                        outcome=res.outcome,
                    )
                    if rec is not None:
                        append_trace_record(traces_dir, rec)
                    if collector.raw_events:
                        append_raw_trace_archive(traces_dir, turn_id, collector.raw_events)
                except Exception:
                    pass
                if thread_name and eff_harness == "agy" and res.conversation_id and res.conversation_id != conv_id:
                    try:
                        if uses_chat_ledger:
                            bind_initial_agy_session(eff_cfg, thread_name, res.conversation_id)
                        else:
                            rebind_ra_agy_session(eff_cfg, thread_name, res.conversation_id)
                    except Exception:
                        pass

                sync_info: dict[str, Any] | None = None
                can_sync = bool(
                    thread_name
                    and res.outcome == "completed"
                    and (not uses_chat_ledger or (chat_hcfg is not None and (eff_harness != "agy" or final_conv_id != thread_name)))
                )
                if can_sync and (is_build or is_ra_enabled(eff_cfg)):
                    try:
                        sync_info = ra_sync_thread(
                            eff_cfg,
                            thread_name,
                            from_harness=eff_harness,
                            harness_config_override=chat_hcfg,
                        )
                    except Exception:
                        sync_info = None
                elif res.outcome != "completed":
                    # D1: NEVER lose interrupted / timed-out / failed turns from the canonical ledger!
                    ledger_raw = (thread_entry or {}).get("ledger_file")
                    if isinstance(ledger_raw, str) and ledger_raw:
                        norm_status = "interrupted" if "interrupt" in str(res.outcome).lower() else "failed"
                        try:
                            appended_rec = append_turn_outcome_to_ledger(
                                Path(ledger_raw),
                                origin_harness=eff_harness,
                                user_text=prompt,
                                assistant_text=res.response_text,
                                status=norm_status,
                                error=res.error,
                                tool_summary=collector.summarize_tools(),
                                tool_evidence=collector.extract_tool_evidence(),
                                turn_id=turn_id,
                                token_usage=res.usage,
                                ts=res.completed_at or started_at_iso,
                            )
                            sync_info = {
                                "ok": True,
                                "action": "record_noncompleted_turn",
                                "ledger_seq": appended_rec.get("seq"),
                                "status": norm_status,
                            }
                        except Exception:
                            pass

                cp_summary: dict[str, Any] | None = None
                if is_chat and thread_name and pre_snap is not None:
                    try:
                        seq_val = (sync_info or {}).get("ledger_seq")
                        if not isinstance(seq_val, int) or seq_val <= 0:
                            fresh_entry = resolve_any_thread_entry(eff_cfg, thread_name)
                            lf = fresh_entry.get("ledger_file") if isinstance(fresh_entry, dict) else None
                            if isinstance(lf, str) and lf and Path(lf).is_file():
                                seq_val = sum(
                                    1
                                    for ln in Path(lf).read_text(encoding="utf-8", errors="replace").splitlines()
                                    if ln.strip()
                                )
                        if isinstance(seq_val, int) and seq_val > 0:
                            cp_summary = finalize_turn_checkpoint(
                                eff_cfg,
                                thread_name,
                                resolved_cwd,
                                pre_snap,
                                seq=seq_val,
                                turn_id=turn_id,
                            )
                    except Exception:
                        cp_summary = None

                if uses_chat_ledger and thread_name:
                    try:
                        touch_chat_updated_at(eff_cfg, thread_name)
                    except Exception:
                        pass
                if thread_entry and not uses_chat_ledger and res.outcome == "completed":
                    maybe_refresh_group_blackboard(eff_cfg, thread_entry)

                self._publish_conv(
                    conv_id,
                    {
                        "type": "chat_end",
                        "turn_id": turn_id,
                        "conversation_id": final_conv_id,
                        "source": "workbench",
                        "harness": eff_harness,
                        "thread_name": thread_name or None,
                        "outcome": res.outcome,
                        "returncode": res.returncode,
                        "response_text": res.response_text,
                        "error": res.error,
                        "duration_seconds": res.duration_seconds,
                        "usage": res.usage,
                        "permission_denied_detected": res.permission_denied_detected,
                        "tool_errors": list(res.tool_errors),
                        "ssh_detected": collector.contains_ssh(),
                        "sync": sync_info,
                        "checkpoint": cp_summary,
                    },
                )
            except BaseException as exc:
                errors.append(exc)
                turn_outcome = "failed"
                traces_dir = traces_dir_for_config(eff_cfg)
                try:
                    rec = collector.build_record(
                        completed_at=datetime.now(eff_cfg.timezone).isoformat(timespec="seconds"),
                        outcome="failed",
                    )
                    if rec is not None:
                        append_trace_record(traces_dir, rec)
                    if collector.raw_events:
                        append_raw_trace_archive(traces_dir, turn_id, collector.raw_events)
                except Exception:
                    pass
                ledger_raw = (thread_entry or {}).get("ledger_file")
                if isinstance(ledger_raw, str) and ledger_raw:
                    try:
                        append_turn_outcome_to_ledger(
                            Path(ledger_raw),
                            origin_harness=eff_harness,
                            user_text=prompt,
                            assistant_text="",
                            status="failed",
                            error=str(exc),
                            tool_summary=collector.summarize_tools(),
                            tool_evidence=collector.extract_tool_evidence(),
                            turn_id=turn_id,
                        )
                    except Exception:
                        pass
                self._publish_conv(
                    conv_id,
                    {
                        "type": "chat_end",
                        "turn_id": turn_id,
                        "source": "workbench",
                        "harness": eff_harness,
                        "outcome": "failed",
                        "error": str(exc),
                    },
                )
            finally:
                ready.set()
                self._set_conv_process(conv_id, None)
                with self._lock:
                    self._conv_threads.pop(conv_id, None)
                    self._conv_active.pop(conv_id, None)
                    self._conv_collectors.pop(conv_id, None)
                self._publish_conv(
                    conv_id,
                    {
                        "type": "worker_done",
                        "turn_id": turn_id,
                        "source": "workbench",
                        "harness": eff_harness,
                    },
                )
                cb = self._on_chat_idle_cb
                if cb is not None:
                    for key_id in {k for k in (thread_name, conv_id) if k}:
                        try:
                            cb(f"chat:{key_id}")
                        except Exception:
                            pass
                # B7: Auto-dispatch next queued message ONLY when the turn completed cleanly
                if turn_outcome == "completed":
                    self._maybe_dispatch_next_queued(conv_id, thread_name=thread_name, fallback_cwd=resolved_cwd)

        with self._lock:
            if is_build:
                options = self._build_turn_options(eff_cfg, thread_entry, eff_harness)
                if resolved_cwd != options["cwd"]:
                    raise ExecutorError("Build 对话必须使用绑定的工作目录。")
                command_wrapper = options["command_wrapper"]
                no_server = options["no_server"]
                extra_instructions = options["extra_instructions"]
            if not resolved_cwd.is_dir():
                raise ExecutorError(f"目标工作目录不存在：{resolved_cwd}")
            if self.is_conversation_active(conv_id) or (thread_entry and self.is_thread_active(thread_entry)):
                raise RunConflictError(f"会话 {conv_id} 正在执行中，请等待完成或先停止后再发送。")
            thread = threading.Thread(target=_worker, name=f"ffa-chat-{turn_id}", daemon=True)
            self._conv_threads[conv_id] = thread
            self._conv_collectors[conv_id] = collector
            self._conv_active[conv_id] = {
                "kind": "chat_turn",
                "id": turn_id,
                "conversation_id": conv_id,
                "thread_name": thread_name or None,
                "harness": eff_harness,
                "cwd": str(resolved_cwd),
                "started_at": datetime.now(eff_cfg.timezone).isoformat(timespec="seconds"),
                "pid": None,
                "prompt": prompt,
            }
            thread.start()

        ready.wait(timeout=3.0)
        if errors:
            err = errors[0]
            if isinstance(err, Exception):
                raise err
            raise RuntimeError(str(err))
        return turn_id

    def interrupt_conversation(self, conversation_id: str) -> dict[str, Any]:
        """D4: Two-stage process-group interrupt (SIGINT -> grace -> SIGTERM -> SIGKILL + orphan sweep)."""
        conv_id = validate_conversation_id(conversation_id)
        with self._lock:
            proc = self._conv_procs.get(conv_id)
            slot = dict(self._conv_active.get(conv_id) or {})
            collector = self._conv_collectors.get(conv_id)
        if proc is None or proc.poll() is not None:
            return {"interrupted": False, "ssh_detected": False}

        ssh_detected = bool(collector is not None and collector.contains_ssh())
        sent = _signal_process_tree(proc, signal.SIGINT)
        if not sent:
            return {"interrupted": False, "ssh_detected": ssh_detected}

        notice = (
            "已发送温和停止 (SIGINT)；检测到本轮含 SSH 远端命令，仅停止本地 Agent，远端后台任务未受影响。"
            if ssh_detected
            else "已发送温和停止 (SIGINT)，等待进程组安全落盘退出..."
        )
        self._publish_conv(
            conv_id,
            {
                "type": "interrupt_sent",
                "id": slot.get("id"),
                "stage": "sigint",
                "ssh_detected": ssh_detected,
                "message": notice,
            },
        )

        def _escalate() -> None:
            deadline = time.monotonic() + self._interrupt_grace_seconds
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return
                time.sleep(0.1)
            if proc.poll() is not None:
                return
            _signal_process_tree(proc, signal.SIGTERM)
            self._publish_conv(
                conv_id,
                {
                    "type": "interrupt_escalated",
                    "id": slot.get("id"),
                    "stage": "sigterm",
                    "ssh_detected": ssh_detected,
                    "message": "温和停止超时，已自动升级为 SIGTERM 清理本地进程组...",
                },
            )
            term_deadline = time.monotonic() + self._interrupt_term_seconds
            while time.monotonic() < term_deadline:
                if proc.poll() is not None:
                    return
                time.sleep(0.1)
            if proc.poll() is not None:
                return
            _signal_process_tree(proc, signal.SIGKILL)
            self._publish_conv(
                conv_id,
                {
                    "type": "interrupt_escalated",
                    "id": slot.get("id"),
                    "stage": "sigkill",
                    "ssh_detected": ssh_detected,
                    "message": "进程组仍未退出，已执行 SIGKILL 强制清场本地子进程树。",
                },
            )

        esc_thread = threading.Thread(target=_escalate, name=f"ffa-int-{conv_id[:8]}", daemon=True)
        esc_thread.start()
        return {"interrupted": True, "ssh_detected": ssh_detected, "notice": notice}

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._lock:
            procs = list({id(p): p for p in self._conv_procs.values()}.values())
            threads = list({id(t): t for t in self._conv_threads.values()}.values())
        for proc in procs:
            if proc.poll() is None:
                _signal_process_tree(proc, signal.SIGINT)
        for th in threads:
            th.join(timeout=timeout)
        for proc in procs:
            if proc.poll() is None:
                _signal_process_tree(proc, signal.SIGKILL)
