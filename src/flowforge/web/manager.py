"""Background run execution coordinator, unified conversation SSE hub, and SIGINT control."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from flowforge.agy.ids import validate_conversation_id
from flowforge.config import ALLOWED_AGY_MODES, FlowForgeConfig
from flowforge.ra_bridge import is_ra_enabled, sync_thread as ra_sync_thread
from flowforge.runners import run_harness_turn
from flowforge.teamwork.blackboard import maybe_refresh_group_blackboard
from flowforge.executor.engine import (
    ExecutorError,
    RunConflictError,
    _resolve_run_target,
    abort_run,
    pause_run,
    resume_run,
    start_run,
)
from flowforge.executor.plan import load_plan, validate_plan_mapping
from flowforge.executor.state import RunStore
from flowforge.web.chats import bind_initial_agy_session, ensure_chat_harness_config, resolve_any_thread_entry, touch_chat_updated_at
from flowforge.web.checkpoints import capture_turn_before, clear_pre_rewind_backup, finalize_turn_checkpoint
from flowforge.web.threads import rebind_ra_agy_session, resolve_thread_entry
from flowforge.web.traces import TurnTraceCollector, append_trace_record, traces_dir_for_config


class RunManager:
    """Manage background executor runs, live workbench chat turns, and SSE subscribers."""

    def __init__(self, config: FlowForgeConfig, *, max_history: int = 500) -> None:
        self.config = config
        self._max_history = max_history
        self._lock = threading.RLock()
        self._active_threads: dict[str, threading.Thread] = {}
        self._active_procs: dict[str, subprocess.Popen[str]] = {}
        self._history: dict[str, deque[dict[str, Any]]] = {}
        self._subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]]] = {}

        # Per-conversation unified runtime state, mutex, and SSE broadcast channels
        self._run_to_conv: dict[str, str] = {}
        self._conv_active: dict[str, dict[str, Any]] = {}
        self._conv_threads: dict[str, threading.Thread] = {}
        self._conv_procs: dict[str, subprocess.Popen[str]] = {}
        self._conv_history: dict[str, deque[dict[str, Any]]] = {}
        self._conv_subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]]] = {}
        self._external_active_threads: dict[str, dict[str, Any]] = {}
        self._on_chat_idle_cb: Callable[[str], None] | None = None

    def set_on_chat_idle(self, cb: Callable[[str], None] | None) -> None:
        self._on_chat_idle_cb = cb

    def is_active(self, run_id: str) -> bool:
        with self._lock:
            th = self._active_threads.get(run_id)
            return th is not None and th.is_alive()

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
            if isinstance(tname, str) and tname and tname in self._external_active_threads:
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
        """Reserve an exclusive logical thread slot for a War Room branch turn."""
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
            if entry is not None and self.is_thread_active(entry):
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
                return {"active": False, "conversation_id": conv_id}
            proc = self._conv_procs.get(conv_id)
            pid = proc.pid if (proc is not None and proc.poll() is None) else slot.get("pid")
            return {"active": True, **slot, "pid": pid}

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
            for th in self._active_threads.values():
                if th.is_alive():
                    live_ids.add(id(th))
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

    def _publish(self, run_id: str, event: dict[str, Any]) -> None:
        stamped = {
            **event,
            "emitted_at": datetime.now(self.config.timezone).isoformat(timespec="milliseconds"),
        }
        with self._lock:
            buf = self._history.setdefault(run_id, deque(maxlen=self._max_history))
            buf.append(stamped)
            subs = list(self._subscribers.get(run_id, ()))
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, stamped)
            except RuntimeError:
                pass

    def _publish_conv(self, conv_id: str, event: dict[str, Any]) -> None:
        stamped = {
            **event,
            "conversation_id": conv_id,
            "emitted_at": datetime.now(self.config.timezone).isoformat(timespec="milliseconds"),
        }
        with self._lock:
            buf = self._conv_history.setdefault(conv_id, deque(maxlen=800))
            buf.append(stamped)
            subs = list(self._conv_subscribers.get(conv_id, ()))
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, stamped)
            except RuntimeError:
                pass

    def subscribe(
        self, run_id: str, loop: asyncio.AbstractEventLoop
    ) -> tuple[list[dict[str, Any]], asyncio.Queue[dict[str, Any] | None]]:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        with self._lock:
            history = list(self._history.get(run_id, ()))
            self._subscribers.setdefault(run_id, set()).add((loop, queue))
        return history, queue

    def unsubscribe(
        self,
        run_id: str,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        with self._lock:
            subs = self._subscribers.get(run_id)
            if subs is not None:
                subs.discard((loop, queue))
                if not subs:
                    self._subscribers.pop(run_id, None)

    def subscribe_conversation(
        self, conv_id: str, loop: asyncio.AbstractEventLoop
    ) -> tuple[list[dict[str, Any]], asyncio.Queue[dict[str, Any] | None]]:
        cid = validate_conversation_id(conv_id)
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        with self._lock:
            history = list(self._conv_history.get(cid, ()))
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

    def _set_process(self, run_id: str, proc: subprocess.Popen[str] | None) -> None:
        with self._lock:
            if proc is None:
                self._active_procs.pop(run_id, None)
            else:
                self._active_procs[run_id] = proc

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

    def _forward_plan_event(
        self, run_id: str, conv_id: str, ev: dict[str, Any], *, harness: str = "agy"
    ) -> None:
        if ev.get("type") == "unit_start":
            with self._lock:
                slot = self._conv_active.get(conv_id)
                if slot is not None:
                    slot["unit_id"] = ev.get("unit_id")
                    slot["caption"] = ev.get("caption")
        payload = {"harness": ev.get("harness") or harness, **ev}
        self._publish(run_id, payload)
        self._publish_conv(conv_id, {**payload, "source": "flowforge"})

    def start_async(
        self,
        *,
        plan_path: Path,
        project_root: Path,
        conversation_id: str,
        pause_after: Sequence[int] = (),
        run_id: str | None = None,
        harness: str | None = None,
        effort: str | None = None,
        issue_exit_codes: Sequence[int] = (),
        overrides: dict[str, Any] | None = None,
    ) -> str:
        eff_cfg = self._effective_config(overrides)
        conv_id = validate_conversation_id(conversation_id)
        resolved_project = Path(project_root).expanduser().resolve()
        if not resolved_project.is_dir():
            raise ExecutorError(f"目标项目目录不存在：{resolved_project}")
        resolved_plan = Path(plan_path).expanduser().resolve()
        plan = load_plan(resolved_plan)
        for bp_id in pause_after:
            plan.index_of_id(bp_id)

        stamp = datetime.now(eff_cfg.timezone).strftime("%Y%m%d-%H%M%S")
        rid = validate_conversation_id(run_id) if run_id else f"run-{stamp}-{uuid4().hex[:6]}"
        store = RunStore(eff_cfg.runs_dir, rid)
        if store.run_dir.exists():
            raise RunConflictError(f"run 目录已存在：{rid}")

        ready = threading.Event()
        errors: list[BaseException] = []

        with self._lock:
            if rid in self._active_threads and self._active_threads[rid].is_alive():
                raise RunConflictError(f"run {rid} 已在运行中。")
            pre_entry = resolve_thread_entry(eff_cfg.threads_file, conv_id)
            if self.is_conversation_active(conv_id) or (pre_entry and self.is_thread_active(pre_entry)):
                raise RunConflictError(f"会话 {conv_id} 正在执行中，请先等待完成或停止后再启动新任务。")
            final_conv_id, eff_harness, resolved_entry = _resolve_run_target(
                eff_cfg,
                conversation_id=conv_id,
                harness=harness,
                thread_name=pre_entry["name"] if pre_entry else None,
                allow_switch=True,
            )
            if self.is_conversation_active(final_conv_id):
                raise RunConflictError(f"会话 {final_conv_id} 正在执行中，请先等待完成或停止后再启动新任务。")
            resolved_tname = resolved_entry["name"] if resolved_entry else None

            def _on_event(ev: dict[str, Any]) -> None:
                if not ready.is_set():
                    ready.set()
                self._forward_plan_event(rid, final_conv_id, ev, harness=eff_harness)

            def _on_process(proc: subprocess.Popen[str] | None) -> None:
                self._set_process(rid, proc)
                self._set_conv_process(final_conv_id, proc)

            def _worker() -> None:
                try:
                    start_run(
                        plan_path=resolved_plan,
                        project_root=resolved_project,
                        conversation_id=final_conv_id,
                        pause_after=list(pause_after),
                        run_id=rid,
                        harness=eff_harness,
                        effort=effort,
                        thread_name=resolved_tname,
                        config=eff_cfg,
                        issue_exit_codes=list(issue_exit_codes),
                        on_event=_on_event,
                        on_process=_on_process,
                    )
                except BaseException as exc:
                    errors.append(exc)
                    err_ev = {"type": "runner_error", "run_id": rid, "harness": eff_harness, "error": str(exc)}
                    self._publish(rid, err_ev)
                    self._publish_conv(final_conv_id, {**err_ev, "source": "flowforge"})
                finally:
                    ready.set()
                    self._set_process(rid, None)
                    self._set_conv_process(final_conv_id, None)
                    with self._lock:
                        self._active_threads.pop(rid, None)
                        self._conv_threads.pop(final_conv_id, None)
                        self._conv_active.pop(final_conv_id, None)
                        self._run_to_conv.pop(rid, None)
                    done_ev = {"type": "worker_done", "run_id": rid, "harness": eff_harness}
                    self._publish(rid, done_ev)
                    self._publish_conv(final_conv_id, {**done_ev, "source": "flowforge"})

            thread = threading.Thread(target=_worker, name=f"ffa-run-{rid}", daemon=True)
            self._active_threads[rid] = thread
            self._conv_threads[final_conv_id] = thread
            self._run_to_conv[rid] = final_conv_id
            self._conv_active[final_conv_id] = {
                "kind": "plan_run",
                "id": rid,
                "conversation_id": final_conv_id,
                "harness": eff_harness,
                "thread_name": resolved_tname,
                "cwd": str(resolved_project),
                "started_at": datetime.now(eff_cfg.timezone).isoformat(timespec="seconds"),
                "pid": None,
                "unit_id": None,
                "caption": None,
            }
            thread.start()

        ready.wait(timeout=3.0)
        if errors and not store.exists():
            err = errors[0]
            if isinstance(err, Exception):
                raise err
            raise RuntimeError(str(err))
        return rid

    def resume_async(
        self,
        run_id: str,
        *,
        action: str,
        goto_unit_id: int | None = None,
        confirm_state: bool = False,
        pause_after: Sequence[int] | None = None,
        harness: str | None = None,
        effort: str | None = None,
        issue_exit_codes: Sequence[int] = (),
        overrides: dict[str, Any] | None = None,
    ) -> str:
        eff_cfg = self._effective_config(overrides)
        store = RunStore(eff_cfg.runs_dir, run_id)
        if not store.exists():
            raise FileNotFoundError(f"找不到 run：{run_id}")

        meta = store.read_meta()
        conv_id = validate_conversation_id(meta["conversation_id"])
        state = store.read_state()
        if self.is_active(run_id) or state.get("status") == "running":
            raise RunConflictError(f"run {run_id} 正在运行中。")
        if state.get("status") == "aborted":
            raise RunConflictError("该 run 已被中止（aborted），无法继续放行。")
        if state.get("needs_state_confirmation") and not confirm_state:
            raise ExecutorError("上次执行发生故障或中断，恢复前必须核对现实状态并勾选状态确认。")

        plan = validate_plan_mapping(store.read_plan_snapshot())
        if action not in {"next", "rerun", "goto"}:
            raise ExecutorError(f"不支持的放行动作：{action!r}")
        if action == "goto":
            if goto_unit_id is None:
                raise ExecutorError("使用 goto 动作时必须提供目标 unit_id。")
            plan.index_of_id(goto_unit_id)
        if pause_after is not None:
            for bp_id in pause_after:
                plan.index_of_id(bp_id)

        old_harness = str(meta.get("harness") or "agy").strip().lower()
        target_harness = (harness or old_harness).strip().lower()
        eff_effort = effort if effort is not None else meta.get("effort")
        ready = threading.Event()
        errors: list[BaseException] = []

        with self._lock:
            if self.is_active(run_id):
                raise RunConflictError(f"run {run_id} 正在运行中。")
            pre_entry = resolve_thread_entry(eff_cfg.threads_file, meta.get("thread_name") or conv_id)
            if self.is_conversation_active(conv_id) or (pre_entry and self.is_thread_active(pre_entry)):
                raise RunConflictError(f"会话 {conv_id} 正在执行中，请先等待完成或停止后再继续放行。")
            final_conv_id, eff_harness, resolved_entry = _resolve_run_target(
                eff_cfg,
                conversation_id=conv_id,
                harness=target_harness,
                thread_name=meta.get("thread_name") or (pre_entry["name"] if pre_entry else None),
                allow_switch=True,
            )
            if self.is_conversation_active(final_conv_id):
                raise RunConflictError(f"会话 {final_conv_id} 正在执行中，请先等待完成或停止后再继续放行。")
            resolved_tname = resolved_entry["name"] if resolved_entry else meta.get("thread_name")

            def _on_event(ev: dict[str, Any]) -> None:
                if not ready.is_set():
                    ready.set()
                self._forward_plan_event(run_id, final_conv_id, ev, harness=eff_harness)

            def _on_process(proc: subprocess.Popen[str] | None) -> None:
                self._set_process(run_id, proc)
                self._set_conv_process(final_conv_id, proc)

            def _worker() -> None:
                try:
                    resume_run(
                        run_id,
                        action=action,
                        goto_unit_id=goto_unit_id,
                        confirm_state=confirm_state,
                        pause_after=list(pause_after) if pause_after is not None else None,
                        harness=eff_harness,
                        effort=eff_effort,
                        config=eff_cfg,
                        issue_exit_codes=list(issue_exit_codes),
                        on_event=_on_event,
                        on_process=_on_process,
                    )
                except BaseException as exc:
                    errors.append(exc)
                    err_ev = {"type": "runner_error", "run_id": run_id, "harness": eff_harness, "error": str(exc)}
                    self._publish(run_id, err_ev)
                    self._publish_conv(final_conv_id, {**err_ev, "source": "flowforge"})
                finally:
                    ready.set()
                    self._set_process(run_id, None)
                    self._set_conv_process(final_conv_id, None)
                    with self._lock:
                        self._active_threads.pop(run_id, None)
                        self._conv_threads.pop(final_conv_id, None)
                        self._conv_active.pop(final_conv_id, None)
                        self._run_to_conv.pop(run_id, None)
                    done_ev = {"type": "worker_done", "run_id": run_id, "harness": eff_harness}
                    self._publish(run_id, done_ev)
                    self._publish_conv(final_conv_id, {**done_ev, "source": "flowforge"})

            thread = threading.Thread(target=_worker, name=f"ffa-resume-{run_id}", daemon=True)
            self._active_threads[run_id] = thread
            self._conv_threads[final_conv_id] = thread
            self._run_to_conv[run_id] = final_conv_id
            self._conv_active[final_conv_id] = {
                "kind": "plan_run",
                "id": run_id,
                "conversation_id": final_conv_id,
                "harness": eff_harness,
                "thread_name": resolved_tname,
                "cwd": meta.get("project_root"),
                "started_at": datetime.now(eff_cfg.timezone).isoformat(timespec="seconds"),
                "pid": None,
                "unit_id": None,
                "caption": None,
            }
            thread.start()

        ready.wait(timeout=3.0)
        if errors:
            err = errors[0]
            if isinstance(err, Exception):
                raise err
            raise RuntimeError(str(err))
        return run_id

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
    ) -> str:
        """Execute a single interactive workbench prompt on conversation_id and broadcast SSE events."""
        eff_cfg = self._effective_config(overrides)
        conv_id = validate_conversation_id(conversation_id)
        if not isinstance(prompt, str) or not prompt.strip():
            raise ExecutorError("prompt 不能为空。")
        resolved_cwd = Path(cwd).expanduser().resolve()
        if not resolved_cwd.is_dir():
            raise ExecutorError(f"目标工作目录不存在：{resolved_cwd}")

        eff_harness = str(
            harness
            or (thread_entry.get("active_harness") if isinstance(thread_entry, dict) else None)
            or "agy"
        ).strip()
        thread_name = str(thread_entry.get("name") or "") if isinstance(thread_entry, dict) else ""
        is_chat = isinstance(thread_entry, dict) and (
            thread_entry.get("registry") == "chat" or thread_entry.get("thread_type") == "chat"
        )
        chat_hcfg = ensure_chat_harness_config(eff_cfg) if is_chat else None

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
                    turn_meta={
                        "scope": "chat" if is_chat else "ra",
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
                final_conv_id = res.conversation_id or conv_id
                collector.conversation_id = final_conv_id
                try:
                    rec = collector.build_record(
                        response_text=res.response_text,
                        completed_at=res.completed_at,
                        duration_seconds=res.duration_seconds,
                        outcome=res.outcome,
                    )
                    if rec is not None:
                        append_trace_record(traces_dir_for_config(eff_cfg), rec)
                except Exception:
                    pass
                if thread_name and eff_harness == "agy" and res.conversation_id and res.conversation_id != conv_id:
                    try:
                        if is_chat:
                            bind_initial_agy_session(eff_cfg, thread_name, res.conversation_id)
                        else:
                            rebind_ra_agy_session(eff_cfg, thread_name, res.conversation_id)
                    except Exception:
                        pass
                sync_info: dict[str, Any] | None = None
                can_sync = bool(
                    thread_name
                    and res.outcome == "completed"
                    and (not is_chat or (chat_hcfg is not None and (eff_harness != "agy" or final_conv_id != thread_name)))
                )
                if can_sync and is_ra_enabled(eff_cfg):
                    try:
                        sync_info = ra_sync_thread(
                            eff_cfg,
                            thread_name,
                            from_harness=eff_harness,
                            harness_config_override=chat_hcfg,
                        )
                    except Exception:
                        sync_info = None
                cp_summary: dict[str, Any] | None = None
                if is_chat and thread_name and res.outcome == "completed" and pre_snap is not None:
                    try:
                        seq_val = (sync_info or {}).get("ledger_seq")
                        if not isinstance(seq_val, int) or seq_val <= 0:
                            fresh_entry = resolve_any_thread_entry(eff_cfg, thread_name)
                            lf = fresh_entry.get("ledger_file") if isinstance(fresh_entry, dict) else None
                            if isinstance(lf, str) and lf and Path(lf).is_file():
                                seq_val = sum(1 for ln in Path(lf).read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())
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
                if is_chat and thread_name:
                    try:
                        touch_chat_updated_at(eff_cfg, thread_name)
                    except Exception:
                        pass
                if thread_entry and res.outcome == "completed":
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
                        "sync": sync_info,
                        "checkpoint": cp_summary,
                    },
                )
            except BaseException as exc:
                errors.append(exc)
                try:
                    rec = collector.build_record(
                        completed_at=datetime.now(eff_cfg.timezone).isoformat(timespec="seconds"),
                        outcome="failed",
                    )
                    if rec is not None:
                        append_trace_record(traces_dir_for_config(eff_cfg), rec)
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

        with self._lock:
            if self.is_conversation_active(conv_id) or (thread_entry and self.is_thread_active(thread_entry)):
                raise RunConflictError(f"会话 {conv_id} 正在执行中，请等待完成或先停止后再发送。")
            thread = threading.Thread(target=_worker, name=f"ffa-chat-{turn_id}", daemon=True)
            self._conv_threads[conv_id] = thread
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

    def run_review_turn(
        self,
        *,
        conversation_id: str,
        cwd: Path,
        prompt: str,
        harness: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run a synchronous read-only (mode='plan') review turn under thread mutex with Ra sync."""
        merged_overrides = dict(overrides or {})
        merged_overrides["mode"] = "plan"
        merged_overrides["dangerously_skip_permissions"] = False
        if model is not None:
            merged_overrides["model"] = model
        eff_cfg = self._effective_config(merged_overrides)
        conv_id = validate_conversation_id(conversation_id)
        resolved_cwd = Path(cwd).expanduser().resolve()
        if not resolved_cwd.is_dir():
            raise ExecutorError(f"目标项目目录不存在：{resolved_cwd}")

        review_id = f"review-{uuid4().hex[:8]}"
        with self._lock:
            pre_entry = resolve_thread_entry(eff_cfg.threads_file, conv_id)
            if self.is_conversation_active(conv_id) or (pre_entry and self.is_thread_active(pre_entry)):
                raise RunConflictError(f"会话 {conv_id} 正在执行中，请先停机后再发送评审。")
            final_conv_id, eff_harness, resolved_entry = _resolve_run_target(
                eff_cfg,
                conversation_id=conv_id,
                harness=harness,
                thread_name=pre_entry["name"] if pre_entry else None,
                allow_switch=True,
            )
            if self.is_conversation_active(final_conv_id):
                raise RunConflictError(f"会话 {final_conv_id} 正在执行中，请先停机后再发送评审。")
            resolved_tname = resolved_entry["name"] if resolved_entry else None
            self._conv_active[final_conv_id] = {
                "kind": "plan_review",
                "id": review_id,
                "conversation_id": final_conv_id,
                "harness": eff_harness,
                "thread_name": resolved_tname,
                "cwd": str(resolved_cwd),
                "started_at": datetime.now(eff_cfg.timezone).isoformat(timespec="seconds"),
                "pid": None,
            }

        review_started_at = datetime.now(eff_cfg.timezone).isoformat(timespec="seconds")
        collector = TurnTraceCollector(
            trace_id=review_id,
            conversation_id=final_conv_id,
            harness=eff_harness,
            prompt=prompt,
            thread_name=resolved_tname,
            started_at=review_started_at,
        )

        def _on_review_event(ev: dict[str, Any]) -> None:
            collector.ingest_event(ev)
            self._publish_conv(
                final_conv_id,
                {
                    "type": "stream_event",
                    "turn_id": review_id,
                    "source": "plan_review",
                    "harness": eff_harness,
                    "payload": ev,
                },
            )

        try:
            self._publish_conv(
                final_conv_id,
                {
                    "type": "chat_start",
                    "turn_id": review_id,
                    "source": "plan_review",
                    "harness": eff_harness,
                    "thread_name": resolved_tname,
                    "prompt": prompt,
                    "cwd": str(resolved_cwd),
                },
            )
            res = run_harness_turn(
                eff_harness,
                prompt,
                conversation_id=final_conv_id,
                cwd=resolved_cwd,
                config=eff_cfg,
                thread_entry=resolved_entry,
                mode="plan",
                model=eff_cfg.agy_model,
                effort=effort,
                dangerously_skip_permissions=False,
                print_timeout=eff_cfg.print_timeout,
                warn_after=eff_cfg.agy_warn_after,
                turn_meta={
                    "scope": "plan_review",
                    "conv_id": final_conv_id,
                    "thread_name": resolved_tname,
                    "cwd": str(resolved_cwd),
                    "mode": "plan",
                    "model": eff_cfg.agy_model,
                    "effort": effort,
                },
                on_event=_on_review_event,
                on_process=lambda proc: self._set_conv_process(final_conv_id, proc),
            )
            try:
                rec = collector.build_record(
                    response_text=res.response_text,
                    completed_at=res.completed_at,
                    duration_seconds=res.duration_seconds,
                    outcome=res.outcome,
                )
                if rec is not None:
                    append_trace_record(traces_dir_for_config(eff_cfg), rec)
            except Exception:
                pass
            if resolved_tname and is_ra_enabled(eff_cfg) and res.outcome == "completed":
                try:
                    ra_sync_thread(eff_cfg, resolved_tname, from_harness=eff_harness)
                except Exception:
                    pass
            self._publish_conv(
                final_conv_id,
                {
                    "type": "chat_end",
                    "turn_id": review_id,
                    "source": "plan_review",
                    "harness": eff_harness,
                    "thread_name": resolved_tname,
                    "outcome": res.outcome,
                    "returncode": res.returncode,
                    "response_text": res.response_text,
                    "error": res.error,
                    "duration_seconds": res.duration_seconds,
                },
            )
            return {
                "harness": eff_harness,
                "conversation_id": final_conv_id,
                "outcome": res.outcome,
                "response_text": res.response_text,
                "error": res.error,
            }
        finally:
            self._set_conv_process(final_conv_id, None)
            with self._lock:
                self._conv_active.pop(final_conv_id, None)
            self._publish_conv(
                final_conv_id,
                {
                    "type": "worker_done",
                    "turn_id": review_id,
                    "source": "plan_review",
                    "harness": eff_harness,
                },
            )

    def request_soft_pause(self, run_id: str, *, reason: str | None = None) -> Path:
        store = RunStore(self.config.runs_dir, run_id)
        if not store.exists():
            raise FileNotFoundError(f"找不到 run：{run_id}")
        flag = pause_run(run_id, config=self.config, reason=reason)
        self._publish(run_id, {"type": "pause_requested", "run_id": run_id, "reason": reason})
        return flag

    def interrupt_run(self, run_id: str) -> bool:
        """Send real SIGINT to the currently active child process for run_id."""
        with self._lock:
            proc = self._active_procs.get(run_id)
            conv_id = self._run_to_conv.get(run_id)
        if proc is None or proc.poll() is not None:
            return False
        try:
            proc.send_signal(signal.SIGINT)
        except OSError:
            return False
        self._publish(run_id, {"type": "interrupt_sent", "run_id": run_id})
        if conv_id is not None:
            self._publish_conv(conv_id, {"type": "interrupt_sent", "run_id": run_id, "source": "flowforge"})
        return True

    def interrupt_conversation(self, conversation_id: str) -> bool:
        """Send real SIGINT to whichever child process currently holds conversation_id."""
        conv_id = validate_conversation_id(conversation_id)
        with self._lock:
            proc = self._conv_procs.get(conv_id)
            slot = dict(self._conv_active.get(conv_id) or {})
        if proc is None or proc.poll() is not None:
            return False
        try:
            proc.send_signal(signal.SIGINT)
        except OSError:
            return False
        self._publish_conv(conv_id, {"type": "interrupt_sent", "id": slot.get("id")})
        if slot.get("kind") == "plan_run" and slot.get("id"):
            self._publish(str(slot["id"]), {"type": "interrupt_sent", "run_id": slot["id"]})
        return True

    def abort(self, run_id: str) -> dict[str, Any]:
        store = RunStore(self.config.runs_dir, run_id)
        if not store.exists():
            raise FileNotFoundError(f"找不到 run：{run_id}")
        if self.is_active(run_id):
            raise RunConflictError("该 run 正在运行中，请先软暂停或立即中断后再中止。")
        state = abort_run(run_id, config=self.config)
        self._publish(run_id, {"type": "run_aborted", "run_id": run_id, "status": "aborted"})
        return state

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._lock:
            procs = list({id(p): p for p in [*self._active_procs.values(), *self._conv_procs.values()]}.values())
            threads = list({id(t): t for t in [*self._active_threads.values(), *self._conv_threads.values()]}.values())
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.send_signal(signal.SIGINT)
                except OSError:
                    pass
        for th in threads:
            th.join(timeout=timeout)
