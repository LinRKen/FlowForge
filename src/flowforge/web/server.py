"""aiohttp REST and SSE web server for FlowForge-agy (FFa)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import queue
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from aiohttp import web

from flowforge.agy.ids import validate_conversation_id
from flowforge.config import ALLOWED_AGY_MODES, FlowForgeConfig, load_config
from flowforge.defaults import REPOSITORY_ROOT
from flowforge.executor.engine import (
    ExecutorError,
    RunConflictError,
    build_inspection_report,
    update_run_plan,
)
from flowforge.executor.plan import PlanError, validate_plan_mapping
from flowforge.executor.plan_sync import (
    PlansMdConflictError,
    compile_plans_md,
    inspect_plans_md_status,
    send_prompt_with_config,
    sync_plan_to_plans_md,
)
from flowforge.executor.state import RunStore, list_runs
from flowforge.interfaces.logs import InterfaceError
from flowforge.interfaces.turns import load_conversation_turns
from flowforge.plugins import PluginHostAPI, PluginManager, set_active_plugin_manager
from flowforge.rules import discover_rules
from flowforge.skills import (
    discover_skills,
    get_disabled_skills,
    is_isolated_chat_workspace,
    session_key_for_thread,
    set_disabled_skills,
    toggle_session_skill,
)
from flowforge.ra_bridge import (
    _read_ledger_turns,
    available_harnesses,
    get_open_tui_command,
    is_ra_enabled,
    list_models_for_harness,
    load_canonical_turns_as_ffa,
    rewind_thread as ra_rewind_thread,
    switch_thread as ra_switch_thread,
    sync_thread as ra_sync_thread,
)
from flowforge.web.agy_info import list_conversations, list_models
from flowforge.monitors import (
    MonitorActor,
    MonitorConflictError,
    MonitorEngine,
    MonitorNotFoundError,
    MonitorPermissionError,
    MonitorValidationError,
)
from flowforge.teamwork import (
    TeamworkConflictError,
    TeamworkCoordinator,
    TeamworkError,
    load_group_blackboard,
    refresh_group_blackboard,
)
from flowforge.web.manager import RunManager
from flowforge.web.plans import (
    delete_builtin_plan,
    list_builtin_plans,
    list_prompt_templates,
    load_plan_file,
    render_prompt_template,
    resolve_absolute_plan_path,
    save_plan_file,
)
from flowforge.web.chats import (
    chats_root_for_config,
    create_chat_thread,
    ensure_chat_harness_config,
    fork_chat_thread,
    load_all_threads,
    resolve_any_thread_entry,
    touch_chat_updated_at,
    update_chat_meta,
)
from flowforge.web.checkpoints import (
    load_chat_checkpoints,
    preview_rewind_code,
    restore_workspace_paths,
    truncate_chat_checkpoints,
    undo_last_code_restore,
)
from flowforge.web.threads import (
    compact_conversation,
    discover_slash_commands,
    load_threads_registry,
    resolve_thread_cwd,
    resolve_thread_entry,
)
from flowforge.web.traces import (
    attach_traces_to_turns,
    filter_traces_for_turns,
    prune_traces_for_dropped_turns,
    traces_dir_for_config,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
CONFIG_KEY: web.AppKey[FlowForgeConfig] = web.AppKey("config", FlowForgeConfig)
MANAGER_KEY: web.AppKey[RunManager] = web.AppKey("manager", RunManager)
TEAMWORK_KEY: web.AppKey[TeamworkCoordinator] = web.AppKey("teamwork", TeamworkCoordinator)
PLUGINS_KEY: web.AppKey[PluginManager] = web.AppKey("plugins", PluginManager)
MONITORS_KEY: web.AppKey[MonitorEngine] = web.AppKey("monitors", MonitorEngine)
ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
MAX_UPLOAD_IMAGE_BYTES = 15 * 1024 * 1024
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}


def _compute_static_version() -> str:
    parts: list[str] = []
    if STATIC_DIR.is_dir():
        for p in sorted(STATIC_DIR.iterdir()):
            if p.is_file() and p.suffix in {".html", ".js", ".css"}:
                st = p.stat()
                parts.append(f"{p.name}:{st.st_mtime_ns}:{st.st_size}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def _json_error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _read_json_body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception as exc:
        raise ValueError(f"请求体不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象。")
    return data


@web.middleware
async def _error_middleware(
    request: web.Request,
    handler: web.Handler,
) -> web.StreamResponse:
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except (RunConflictError, TeamworkConflictError, MonitorConflictError, FileExistsError) as exc:
        return _json_error(409, str(exc))
    except MonitorPermissionError as exc:
        return _json_error(403, str(exc))
    except (FileNotFoundError, MonitorNotFoundError) as exc:
        return _json_error(404, str(exc))
    except (PlanError, ExecutorError, InterfaceError, TeamworkError, MonitorValidationError, ValueError) as exc:
        return _json_error(400, str(exc))
    except OSError as exc:
        return _json_error(500, str(exc))


@web.middleware
async def _no_cache_static_middleware(
    request: web.Request,
    handler: web.Handler,
) -> web.StreamResponse:
    response = await handler(request)
    if (request.path == "/" or request.path.startswith("/static/")) and not response.prepared:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


def create_app(
    config: FlowForgeConfig | None = None,
    *,
    manager: RunManager | None = None,
) -> web.Application:
    cfg = config or load_config()
    run_manager = manager or RunManager(cfg)
    teamwork = TeamworkCoordinator(cfg, run_manager)
    boot_id = uuid4().hex[:12]

    app = web.Application(
        middlewares=[_error_middleware, _no_cache_static_middleware],
        client_max_size=20 * 1024 * 1024,
    )
    app[CONFIG_KEY] = cfg
    app[MANAGER_KEY] = run_manager
    app[TEAMWORK_KEY] = teamwork

    def _wake_chat_from_monitor(chat_id: str, message: str, meta: dict[str, Any]) -> bool:
        entry = resolve_any_thread_entry(cfg, chat_id)
        conv_id = str(entry["conversation_id"]) if isinstance(entry, dict) and entry.get("conversation_id") else chat_id
        cwd_raw = (entry.get("cwd") if isinstance(entry, dict) else None) or resolve_thread_cwd(cfg.threads_file, conv_id)
        cwd_path = Path(str(cwd_raw or REPOSITORY_ROOT)).expanduser().resolve()
        if not cwd_path.is_dir():
            cwd_path = REPOSITORY_ROOT.resolve()
        run_manager._publish_conv(
            conv_id,
            {
                "type": "monitor_wake",
                "chat_id": chat_id,
                "conversation_id": conv_id,
                "message": message,
                "meta": meta,
            },
        )
        run_manager.send_chat_async(
            conversation_id=conv_id,
            cwd=cwd_path,
            prompt=message,
            thread_entry=entry,
        )
        return True

    def _is_chat_busy_for_monitor(chat_id: str) -> bool:
        entry = resolve_any_thread_entry(cfg, chat_id)
        conv_id = str(entry["conversation_id"]) if isinstance(entry, dict) and entry.get("conversation_id") else chat_id
        if run_manager.is_conversation_active(conv_id):
            return True
        if isinstance(entry, dict) and run_manager.is_thread_active(entry):
            return True
        return False

    monitor_engine = MonitorEngine(
        cfg,
        wake_room_member=teamwork.wake_member_from_monitor,
        post_room_event=lambda rid, kind, content, dedupe_key, meta: teamwork.post_system_event(
            rid, kind=kind, sender="monitor", content=content, dedupe_key=dedupe_key, meta=meta
        ),
        wake_chat=_wake_chat_from_monitor,
        is_room_paused=teamwork.is_room_paused,
        is_room_member_busy=teamwork.is_member_busy,
        is_chat_busy=_is_chat_busy_for_monitor,
        get_room_info=teamwork.get_room_info,
        inspect_room_health=teamwork.inspect_room_health,
    )
    teamwork.set_monitor_engine(monitor_engine)
    run_manager.set_on_chat_idle(monitor_engine.notify_target_idle)
    app[MONITORS_KEY] = monitor_engine

    def _host_list_active_turns() -> list[dict[str, Any]]:
        return run_manager.list_active_turn_summaries() + teamwork.list_active_member_summaries()

    def _host_resume_turn(payload: dict[str, Any]) -> dict[str, Any]:
        scope = str(payload.get("scope") or "chat").strip()
        if scope == "room":
            return teamwork.resume_suspended_member_turn(payload)
        conv_id = str(payload.get("conv_id") or payload.get("conversation_id") or "").strip()
        prompt_text = str(payload.get("prompt") or "").strip()
        if not conv_id or not prompt_text:
            raise ValueError("恢复会话回合缺少 conv_id 或 prompt")
        tname = payload.get("thread_name")
        if tname:
            fresh_entry = resolve_any_thread_entry(cfg, str(tname))
            if isinstance(fresh_entry, dict) and fresh_entry.get("conversation_id"):
                conv_id = str(fresh_entry["conversation_id"])
        cwd_val = payload.get("cwd") or resolve_thread_cwd(cfg.threads_file, conv_id)
        return run_manager.start_chat_turn(
            conv_id,
            prompt_text,
            cwd=cwd_val,
            mode=payload.get("mode"),
            model=payload.get("model"),
            effort=payload.get("effort"),
            images=list(payload.get("images") or []) or None,
        )

    def _host_notify_room_event(room_id: str, kind: str, content: str, dedupe_key: str | None = None) -> Any:
        return teamwork.post_system_event(room_id, kind=kind, content=content, dedupe_key=dedupe_key)

    plugin_host = PluginHostAPI(
        cfg,
        list_active_turns_fn=_host_list_active_turns,
        resume_turn_fn=_host_resume_turn,
        notify_room_event_fn=_host_notify_room_event,
    )
    plugin_manager = PluginManager(cfg, host=plugin_host)
    set_active_plugin_manager(plugin_manager)
    app[PLUGINS_KEY] = plugin_manager
    uploads_dir = (cfg.runs_dir.expanduser().resolve().parent / "uploads").resolve()

    def _allowed_media_roots() -> list[Path]:
        roots: list[Path] = [
            uploads_dir,
            chats_root_for_config(cfg),
            cfg.agy_data_dir.expanduser().resolve(),
            REPOSITORY_ROOT.resolve(),
        ]
        reg = load_all_threads(cfg)
        for item in reg.get("threads", []):
            raw_cwd = item.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                cwd_resolved = Path(raw_cwd.strip()).expanduser().resolve()
                if cwd_resolved.is_dir():
                    roots.append(cwd_resolved)
                    for anc in (cwd_resolved, *cwd_resolved.parents):
                        if (anc / ".git").exists():
                            roots.append(anc)
                            break
        deduped: list[Path] = []
        seen: set[Path] = set()
        for r in roots:
            if r not in seen:
                seen.add(r)
                deduped.append(r)
        return deduped

    def _resolve_allowed_image(raw_path: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("path 不能为空。")
        candidate = Path(raw_path.strip()).expanduser()
        if not candidate.is_absolute():
            raise ValueError("媒体路径必须是绝对路径。")
        target = candidate.resolve()
        if target.suffix.lower() not in ALLOWED_IMAGE_EXTS:
            raise web.HTTPForbidden(
                text=json.dumps({"error": "仅允许读取常见光栅图片文件（png/jpg/gif/webp/bmp）。"}, ensure_ascii=False),
                content_type="application/json",
            )
        if not any(target.is_relative_to(root) for root in _allowed_media_roots()):
            raise web.HTTPForbidden(
                text=json.dumps({"error": "拒绝访问：目标图片不在允许的工作区或附件目录范围内。"}, ensure_ascii=False),
                content_type="application/json",
            )
        if not target.is_file():
            raise FileNotFoundError(f"找不到图片文件：{target}")
        return target

    async def _on_startup(application: web.Application) -> None:
        await application[MONITORS_KEY].start()

    async def _on_shutdown(application: web.Application) -> None:
        await application[MONITORS_KEY].stop()
        application[TEAMWORK_KEY].shutdown()
        application[MANAGER_KEY].shutdown()

    app.on_startup.append(_on_startup)
    app.on_shutdown.append(_on_shutdown)

    # --- Static & Index ---
    async def handle_index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    # --- Meta, agy discovery & templates ---
    async def handle_meta(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "repository_root": str(REPOSITORY_ROOT),
                "plans_dir": str(cfg.plans_dir),
                "runs_dir": str(cfg.runs_dir),
                "skills_dir": str(cfg.skills_dir),
                "rules_dir": str(cfg.rules_dir),
                "protocol_log_dir": str(cfg.protocol_log_dir),
                "threads_file": str(cfg.threads_file) if cfg.threads_file else None,
                "agy": {
                    "executable": cfg.agy_executable,
                    "mode": cfg.agy_mode,
                    "model": cfg.agy_model,
                    "dangerously_skip_permissions": cfg.dangerously_skip_permissions,
                    "print_timeout": cfg.print_timeout,
                    "warn_after": cfg.agy_warn_after,
                    "allowed_modes": sorted(ALLOWED_AGY_MODES),
                },
                "web": {
                    "host": cfg.web_host,
                    "port": cfg.web_port,
                },
                "ra": {
                    "enabled": is_ra_enabled(cfg),
                    "harnesses": available_harnesses(cfg),
                },
                "runtime": {
                    "boot_id": boot_id,
                    "active_tasks": run_manager.active_task_count(),
                    "static_version": _compute_static_version(),
                },
            }
        )

    async def handle_agy_conversations(_request: web.Request) -> web.Response:
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(None, list_conversations, cfg)
        return web.json_response(data)

    async def handle_agy_models(_request: web.Request) -> web.Response:
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(None, list_models, cfg)
        return web.json_response(data)

    async def handle_harnesses_models(request: web.Request) -> web.Response:
        harness = (request.query.get("harness") or "agy").strip()
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(None, list_models_for_harness, cfg, harness)
        return web.json_response(data)

    async def handle_templates(_request: web.Request) -> web.Response:
        return web.json_response({"items": list_prompt_templates()})

    async def handle_template_render(request: web.Request) -> web.Response:
        name = request.match_info["name"]
        rendered = render_prompt_template(name)
        return web.json_response({"name": name, "text": rendered})

    # --- Plans Studio API ---
    async def handle_plans_list(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "plans_dir": str(cfg.plans_dir),
                "items": list_builtin_plans(cfg.plans_dir, timezone=cfg.timezone),
            }
        )

    async def handle_plans_load(request: web.Request) -> web.Response:
        name = request.query.get("name")
        path = request.query.get("path")
        return web.json_response(load_plan_file(cfg.plans_dir, name=name, path=path))

    async def handle_plans_projects(_request: web.Request) -> web.Response:
        reg = load_threads_registry(cfg.threads_file)
        items: list[dict[str, Any]] = []
        for item in reg["threads"]:
            plans_md = item.get("plans_md")
            if isinstance(plans_md, str) and plans_md.strip():
                status = inspect_plans_md_status(Path(plans_md))
                items.append({**item, "status": status})
        return web.json_response(
            {
                "threads_file": reg["path"],
                "exists": reg["exists"],
                "error": reg["error"],
                "items": items,
            }
        )

    async def handle_plans_validate(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        raw_plan = body.get("raw")
        try:
            plan = validate_plan_mapping(raw_plan)
            return web.json_response(
                {"valid": True, "unit_count": len(plan.units), "unit_ids": [u.id for u in plan.units]}
            )
        except PlanError as exc:
            return web.json_response({"valid": False, "error": str(exc)})

    async def handle_plans_save(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        saved = save_plan_file(
            cfg.plans_dir,
            raw_plan=body.get("raw"),
            name=body.get("name"),
            path=body.get("path"),
        )
        return web.json_response(saved)

    async def handle_plans_delete(request: web.Request) -> web.Response:
        name = request.match_info["name"]
        delete_builtin_plan(cfg.plans_dir, name)
        return web.json_response({"deleted": name})

    async def handle_plans_import_md(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        raw_md_path = body.get("plans_md_path")
        if not isinstance(raw_md_path, str):
            raise ValueError("plans_md_path 必须为非空字符串。")
        md_path = resolve_absolute_plan_path(raw_md_path)
        phase = body.get("phase")
        if phase is not None and not isinstance(phase, str):
            raise ValueError("phase 必须为字符串或 null。")
        compiled = compile_plans_md(md_path, phase=phase)
        return web.json_response(
            {
                "plans_md_path": str(md_path),
                "phase": compiled.phase_title,
                "phases": list(compiled.phases),
                "raw": compiled.plan.raw,
                "unit_count": len(compiled.plan.units),
                "suggested_breakpoints": list(compiled.suggested_breakpoints),
                "sha256": compiled.sha256,
            }
        )

    async def handle_plans_sync_md(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        raw_md_path = body.get("plans_md_path")
        if not isinstance(raw_md_path, str):
            raise ValueError("plans_md_path 必须为非空字符串。")
        md_path = resolve_absolute_plan_path(raw_md_path)
        phase = body.get("phase")
        if phase is not None and not isinstance(phase, str):
            raise ValueError("phase 必须为字符串或 null。")
        expected_sha256 = body.get("expected_sha256")
        if expected_sha256 is not None and not isinstance(expected_sha256, str):
            raise ValueError("expected_sha256 必须为字符串或 null。")
        save_plan_name = body.get("save_plan_name")
        if save_plan_name is not None and not isinstance(save_plan_name, str):
            raise ValueError("save_plan_name 必须为字符串或 null。")
        dry_run = bool(body.get("dry_run", False))
        force = bool(body.get("force", False))

        try:
            res = sync_plan_to_plans_md(
                md_path,
                body.get("raw"),
                phase=phase,
                dry_run=dry_run,
                expected_sha256=expected_sha256,
                force=force,
            )
        except PlansMdConflictError as exc:
            return web.json_response(
                {
                    "error": str(exc),
                    "code": "plans_md_conflict",
                    "plans_md_path": str(exc.plans_md_path),
                    "expected_sha256": exc.expected_sha256,
                    "current_sha256": exc.current_sha256,
                    "diff": exc.diff,
                },
                status=409,
            )

        saved_plan = None
        if not dry_run and isinstance(save_plan_name, str) and save_plan_name.strip():
            saved_plan = save_plan_file(
                cfg.plans_dir,
                raw_plan=body.get("raw"),
                name=save_plan_name.strip(),
            )

        return web.json_response(
            {
                "plans_md_path": str(res.plans_md_path),
                "phase": res.phase_title,
                "unit_count": res.unit_count,
                "changed": res.changed,
                "dry_run": res.dry_run,
                "diff": res.diff,
                "sync_prompt": res.sync_prompt,
                "previous_sha256": res.previous_sha256,
                "new_sha256": res.new_sha256,
                "saved_plan": saved_plan,
            }
        )

    async def handle_plans_review_md(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        raw_md_path = body.get("plans_md_path")
        if not isinstance(raw_md_path, str):
            raise ValueError("plans_md_path 必须为非空字符串。")
        md_path = resolve_absolute_plan_path(raw_md_path)
        phase = body.get("phase")
        if phase is not None and not isinstance(phase, str):
            raise ValueError("phase 必须为字符串或 null。")
        send = bool(body.get("send", False))

        res = sync_plan_to_plans_md(md_path, body.get("raw"), phase=phase, dry_run=True)
        if not send:
            return web.json_response(
                {
                    "plans_md_path": str(res.plans_md_path),
                    "phase": res.phase_title,
                    "changed": res.changed,
                    "diff": res.diff,
                    "review_prompt": res.review_prompt,
                    "sent": False,
                }
            )

        conv_raw = body.get("conversation_id")
        if not isinstance(conv_raw, str) or not conv_raw.strip():
            raise ValueError("send=true 时必须提供 conversation_id。")
        conv_id = validate_conversation_id(conv_raw)

        if run_manager.is_conversation_active(conv_id):
            raise RunConflictError(
                f"会话 {conv_id} 正在执行中，请先停机后再发送评审。"
            )
        entry = resolve_thread_entry(cfg.threads_file, conv_id)
        if entry and run_manager.is_thread_active(entry):
            raise RunConflictError(
                f"线程 {entry['name']} 正在执行中，请先停机后再发送评审。"
            )
        for item in list_runs(cfg.runs_dir):
            rid = item.get("run_id")
            if rid and run_manager.is_active(str(rid)) and item.get("conversation_id") == conv_id:
                raise RunConflictError(
                    f"会话 {conv_id} 正在被后台 run {rid} 执行，请先停机后再发送评审。"
                )

        proj_raw = body.get("project_root")
        if proj_raw is None or (isinstance(proj_raw, str) and not proj_raw.strip()):
            project_dir = md_path.resolve().parent
        elif isinstance(proj_raw, str):
            project_dir = Path(proj_raw.strip()).expanduser().resolve()
        else:
            raise ValueError("project_root 必须为字符串。")
        if not project_dir.is_dir():
            raise ValueError(f"目标项目目录不存在：{project_dir}")

        harness_raw = body.get("harness")
        if harness_raw is not None and not isinstance(harness_raw, str):
            raise ValueError("harness 必须为字符串或 null。")
        model_raw = body.get("model")
        if model_raw is not None and not isinstance(model_raw, str):
            raise ValueError("model 必须为字符串或 null。")
        effort_raw = body.get("effort")
        if effort_raw is not None and not isinstance(effort_raw, str):
            raise ValueError("effort 必须为字符串或 null。")
        overrides = body.get("overrides")
        if overrides is not None and not isinstance(overrides, dict):
            raise ValueError("overrides 必须是对象。")

        loop = asyncio.get_running_loop()
        turn = await loop.run_in_executor(
            None,
            lambda: run_manager.run_review_turn(
                conversation_id=conv_id,
                cwd=project_dir,
                prompt=res.review_prompt,
                harness=(harness_raw.strip() or None) if isinstance(harness_raw, str) else None,
                model=(model_raw.strip() or None) if isinstance(model_raw, str) else None,
                effort=(effort_raw.strip() or None) if isinstance(effort_raw, str) else None,
                overrides=overrides,
            ),
        )
        return web.json_response(
            {
                "plans_md_path": str(res.plans_md_path),
                "phase": res.phase_title,
                "changed": res.changed,
                "diff": res.diff,
                "review_prompt": res.review_prompt,
                "sent": True,
                "harness": turn.get("harness") or "agy",
                "conversation_id": turn.get("conversation_id") or conv_id,
                "outcome": turn.get("outcome"),
                "response_text": turn.get("response_text"),
                "error": turn.get("error"),
            }
        )

    # --- Runs Monitor & Control API ---
    async def handle_runs_list(request: web.Request) -> web.Response:
        project_q = request.query.get("project")
        status_q = request.query.get("status")
        project_path = Path(project_q) if project_q else None
        runs = list_runs(cfg.runs_dir, project_root=project_path, status=status_q or None)
        for item in runs:
            rid = item.get("run_id")
            item["is_active"] = bool(rid and run_manager.is_active(str(rid)))
        return web.json_response({"items": runs})

    async def handle_runs_start(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        plan_name = body.get("plan_name")
        plan_path_str = body.get("plan_path")
        if plan_name and plan_path_str:
            raise ValueError("plan_name 与 plan_path 请二选一。")
        if plan_name:
            loaded = load_plan_file(cfg.plans_dir, name=plan_name)
            resolved_plan = Path(loaded["path"])
        elif plan_path_str:
            resolved_plan = resolve_absolute_plan_path(plan_path_str)
        else:
            raise ValueError("必须提供 plan_name 或 plan_path。")

        project_str = body.get("project_root")
        if not isinstance(project_str, str) or not project_str.strip():
            raise ValueError("project_root 不能为空。")
        conv_id = body.get("conversation_id")
        if not isinstance(conv_id, str) or not conv_id.strip():
            raise ValueError("conversation_id 不能为空。")
        pause_after = body.get("pause_after") or []
        if not isinstance(pause_after, list) or any(
            not isinstance(x, int) or isinstance(x, bool) for x in pause_after
        ):
            raise ValueError("pause_after 必须是整数数组。")
        issue_codes = body.get("issue_exit_codes") or []
        overrides = body.get("overrides")
        if overrides is not None and not isinstance(overrides, dict):
            raise ValueError("overrides 必须是对象。")
        harness_raw = body.get("harness")
        if harness_raw is not None and not isinstance(harness_raw, str):
            raise ValueError("harness 必须是字符串或 null。")
        effort_raw = body.get("effort")
        if effort_raw is not None and not isinstance(effort_raw, str):
            raise ValueError("effort 必须是字符串或 null。")

        rid = run_manager.start_async(
            plan_path=resolved_plan,
            project_root=Path(project_str.strip()),
            conversation_id=conv_id.strip(),
            pause_after=pause_after,
            run_id=body.get("run_id"),
            harness=(harness_raw.strip() or None) if isinstance(harness_raw, str) else None,
            effort=(effort_raw.strip() or None) if isinstance(effort_raw, str) else None,
            issue_exit_codes=issue_codes,
            overrides=overrides,
        )
        store = RunStore(cfg.runs_dir, rid)
        meta = store.read_meta() if store.exists() else {}
        return web.json_response(
            {
                "run_id": rid,
                "harness": meta.get("harness") or (harness_raw.strip() if isinstance(harness_raw, str) and harness_raw.strip() else "agy"),
                "conversation_id": meta.get("conversation_id") or conv_id.strip(),
                "is_active": run_manager.is_active(rid),
                "state": store.read_state() if store.exists() else None,
            }
        )

    def _get_store(run_id: str) -> RunStore:
        rid = validate_conversation_id(run_id)
        store = RunStore(cfg.runs_dir, rid)
        if not store.exists():
            raise FileNotFoundError(f"找不到 run：{rid}")
        return store

    async def handle_run_detail(request: web.Request) -> web.Response:
        store = _get_store(request.match_info["run_id"])
        meta = store.read_meta()
        state = store.read_state()
        plan_snapshot = store.read_plan_snapshot()
        last_idx = state.get("last_unit_index")
        locked_count = (int(last_idx) + 1) if last_idx is not None else 0
        events: list[dict[str, Any]] = []
        if store.events_path.is_file():
            for line in store.events_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    events.append(json.loads(line))
        return web.json_response(
            {
                "run_id": store.run_id,
                "is_active": run_manager.is_active(store.run_id),
                "locked_count": locked_count,
                "meta": meta,
                "state": state,
                "plan_snapshot": plan_snapshot,
                "events": events[-100:],
            }
        )

    async def handle_run_inspect(request: web.Request) -> web.Response:
        rid = validate_conversation_id(request.match_info["run_id"])
        store = _get_store(rid)
        unit_q = request.query.get("unit")
        unit_id: int | None = None
        if unit_q is not None and unit_q != "":
            try:
                unit_id = int(unit_q)
            except ValueError as exc:
                raise ValueError(f"无效的 unit 参数：{unit_q!r}") from exc
        report = build_inspection_report(store.run_id, unit_id=unit_id, config=cfg)
        return web.json_response(report)

    async def handle_run_turns(request: web.Request) -> web.Response:
        store = _get_store(request.match_info["run_id"])
        meta = store.read_meta()
        conv_id = meta["conversation_id"]
        entry = resolve_thread_entry(cfg.threads_file, meta.get("thread_name") or conv_id)
        tname = entry["name"] if isinstance(entry, dict) else meta.get("thread_name")
        tdir = traces_dir_for_config(cfg)
        ledger_raw = entry.get("ledger_file") if isinstance(entry, dict) else None
        if is_ra_enabled(cfg) and isinstance(ledger_raw, str) and ledger_raw and Path(ledger_raw).is_file():
            items = load_canonical_turns_as_ffa(Path(ledger_raw), conv_id)
            items = attach_traces_to_turns(items, traces_dir=tdir, thread_name=tname, conversation_id=conv_id)
            return web.json_response(
                {
                    "conversation_id": conv_id,
                    "source": "canonical_ledger",
                    "items": items,
                    "error": None,
                }
            )
        try:
            turns = load_conversation_turns(
                conv_id,
                agy_data_dir=cfg.agy_data_dir,
                log_dir=cfg.protocol_log_dir,
            )
            items = [t.as_dict() for t in turns]
            items = attach_traces_to_turns(items, traces_dir=tdir, thread_name=tname, conversation_id=conv_id)
            return web.json_response(
                {
                    "conversation_id": conv_id,
                    "source": "agy_transcript",
                    "items": items,
                    "error": None,
                }
            )
        except InterfaceError as exc:
            return web.json_response(
                {
                    "conversation_id": conv_id,
                    "source": "agy_transcript",
                    "items": [],
                    "error": str(exc),
                }
            )

    async def handle_run_stream(request: web.Request) -> web.StreamResponse:
        store = _get_store(request.match_info["run_id"])
        rid = store.run_id
        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        loop = asyncio.get_running_loop()
        history, queue = run_manager.subscribe(rid, loop)
        try:
            snapshot_payload = json.dumps(
                {"type": "snapshot", "run_id": rid, "is_active": run_manager.is_active(rid), "state": store.read_state()},
                ensure_ascii=False,
            )
            await response.write(f"data: {snapshot_payload}\n\n".encode("utf-8"))
            for item in history:
                payload = json.dumps(item, ensure_ascii=False)
                await response.write(f"data: {payload}\n\n".encode("utf-8"))

            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    await response.write(b": keepalive\n\n")
                    continue
                if ev is None:
                    break
                payload = json.dumps(ev, ensure_ascii=False)
                await response.write(f"data: {payload}\n\n".encode("utf-8"))
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            run_manager.unsubscribe(rid, loop, queue)
        return response

    async def handle_run_pause(request: web.Request) -> web.Response:
        store = _get_store(request.match_info["run_id"])
        body = await _read_json_body(request) if request.can_read_body else {}
        flag = run_manager.request_soft_pause(store.run_id, reason=body.get("reason"))
        return web.json_response({"run_id": store.run_id, "pause_flag": str(flag)})

    async def handle_run_interrupt(request: web.Request) -> web.Response:
        store = _get_store(request.match_info["run_id"])
        sent = run_manager.interrupt_run(store.run_id)
        return web.json_response({"run_id": store.run_id, "signal_sent": sent})

    async def handle_run_resume(request: web.Request) -> web.Response:
        store = _get_store(request.match_info["run_id"])
        body = await _read_json_body(request)
        action = body.get("action")
        if not isinstance(action, str):
            raise ValueError("action 不能为空。")
        goto_id = body.get("goto_unit_id")
        if goto_id is not None and (not isinstance(goto_id, int) or isinstance(goto_id, bool)):
            raise ValueError("goto_unit_id 必须是整数。")
        pause_after = body.get("pause_after")
        if pause_after is not None and (
            not isinstance(pause_after, list)
            or any(not isinstance(x, int) or isinstance(x, bool) for x in pause_after)
        ):
            raise ValueError("pause_after 必须是整数数组。")
        confirm_state = bool(body.get("confirm_state", False))
        issue_codes = body.get("issue_exit_codes") or []
        overrides = body.get("overrides")
        if overrides is not None and not isinstance(overrides, dict):
            raise ValueError("overrides 必须是对象。")
        harness_raw = body.get("harness")
        if harness_raw is not None and not isinstance(harness_raw, str):
            raise ValueError("harness 必须是字符串或 null。")
        effort_raw = body.get("effort")
        if effort_raw is not None and not isinstance(effort_raw, str):
            raise ValueError("effort 必须是字符串或 null。")

        run_manager.resume_async(
            store.run_id,
            action=action,
            goto_unit_id=goto_id,
            confirm_state=confirm_state,
            pause_after=pause_after,
            harness=(harness_raw.strip() or None) if isinstance(harness_raw, str) else None,
            effort=(effort_raw.strip() or None) if isinstance(effort_raw, str) else None,
            issue_exit_codes=issue_codes,
            overrides=overrides,
        )
        meta_after = store.read_meta()
        return web.json_response(
            {
                "run_id": store.run_id,
                "harness": meta_after.get("harness") or "agy",
                "conversation_id": meta_after.get("conversation_id"),
                "is_active": run_manager.is_active(store.run_id),
                "state": store.read_state(),
            }
        )

    async def handle_run_update_plan(request: web.Request) -> web.Response:
        store = _get_store(request.match_info["run_id"])
        if run_manager.is_active(store.run_id):
            raise RunConflictError("该 run 仍在后台执行，请先停机后再编辑后续计划。")
        body = await _read_json_body(request)
        breakpoints = body.get("breakpoints")
        if breakpoints is not None and (
            not isinstance(breakpoints, list)
            or any(not isinstance(x, int) or isinstance(x, bool) for x in breakpoints)
        ):
            raise ValueError("breakpoints 必须是整数数组。")
        updated = update_run_plan(
            store.run_id,
            raw_plan=body.get("raw"),
            breakpoints=breakpoints,
            config=cfg,
        )
        return web.json_response(updated)

    async def handle_run_abort(request: web.Request) -> web.Response:
        store = _get_store(request.match_info["run_id"])
        state = run_manager.abort(store.run_id)
        return web.json_response({"run_id": store.run_id, "state": state})

    # --- Group Blackboard & War Rooms ---
    async def handle_group_blackboard(request: web.Request) -> web.Response:
        group = request.match_info["group"]
        res = load_group_blackboard(cfg, group, refresh_if_missing=True)
        if not res.get("ok"):
            return _json_error(404, str(res.get("error") or f"未找到 {group} 黑板"))
        return web.json_response(res)

    async def handle_group_blackboard_refresh(request: web.Request) -> web.Response:
        group = request.match_info["group"]
        res = refresh_group_blackboard(cfg, group)
        if not res.get("ok"):
            return _json_error(400, str(res.get("error") or f"刷新 {group} 黑板失败"))
        return web.json_response(res)

    async def handle_rooms_list(request: web.Request) -> web.Response:
        group = request.query.get("group") or None
        inc_raw = str(request.query.get("include_archived", "true")).strip().lower()
        include_archived = inc_raw not in ("0", "false", "no")
        return web.json_response({"rooms": teamwork.list_rooms(group=group, include_archived=include_archived)})

    async def handle_rooms_create(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        created = teamwork.create_room(body)
        return web.json_response(created, status=201)

    async def handle_room_detail(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        limit_raw = request.query.get("limit")
        limit = int(limit_raw) if (limit_raw and limit_raw.isdigit()) else 200
        return web.json_response(teamwork.get_room_bundle(room_id, timeline_limit=limit))

    async def handle_room_patch(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        return web.json_response({"room": teamwork.update_room_settings(room_id, body)})

    async def handle_room_spec_patch(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        model_by_harness = body.get("model_by_harness") if isinstance(body.get("model_by_harness"), dict) else None
        effort_by_harness = body.get("effort_by_harness") if isinstance(body.get("effort_by_harness"), dict) else None
        spec = teamwork.update_room_spec(
            room_id,
            body,
            auto_trigger=bool(body.get("auto_trigger", False)),
            model_by_harness=model_by_harness,
            effort_by_harness=effort_by_harness,
        )
        return web.json_response({"spec": spec})

    async def handle_room_messages_post(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        content = str(body.get("content") or "")
        targets = body.get("targets") if isinstance(body.get("targets"), list) else None
        harness = str(body.get("harness") or "").strip() or None
        mode = str(body.get("mode") or "").strip() or None
        model_by_harness = body.get("model_by_harness") if isinstance(body.get("model_by_harness"), dict) else None
        effort_by_harness = body.get("effort_by_harness") if isinstance(body.get("effort_by_harness"), dict) else None
        raw_images = body.get("images")
        images = [str(p).strip() for p in raw_images if isinstance(p, str) and p.strip()] if isinstance(raw_images, list) else []
        res = teamwork.send_room_message(
            room_id,
            content,
            targets=targets,
            harness_override=harness,
            mode=mode,
            model_by_harness=model_by_harness,
            effort_by_harness=effort_by_harness,
            images=images,
        )
        return web.json_response(res, status=202)

    async def handle_room_question_answer(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        answer = str(body.get("answer") or "")
        qid = str(body.get("question_id") or "").strip() or None
        model_by_harness = body.get("model_by_harness") if isinstance(body.get("model_by_harness"), dict) else None
        effort_by_harness = body.get("effort_by_harness") if isinstance(body.get("effort_by_harness"), dict) else None
        return web.json_response(
            teamwork.answer_room_question(
                room_id,
                answer,
                question_id=qid,
                model_by_harness=model_by_harness,
                effort_by_harness=effort_by_harness,
            )
        )

    async def handle_room_question_dismiss(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        qid = str(body.get("question_id") or "").strip() or None
        return web.json_response(teamwork.dismiss_room_question(room_id, question_id=qid))

    async def handle_room_pause(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        return web.json_response({"room": teamwork.pause_room(room_id)})

    async def handle_room_member_stop(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        member = request.match_info["member"]
        return web.json_response(teamwork.stop_member(room_id, member))

    async def handle_room_system_event(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        content = str(body.get("content") or "")
        kind = str(body.get("kind") or "watchdog_alert").strip() or "watchdog_alert"
        sender = str(body.get("sender") or "watchdog").strip() or "watchdog"
        dedupe_key = str(body.get("dedupe_key") or "").strip() or None
        meta = body.get("meta") if isinstance(body.get("meta"), dict) else None
        return web.json_response(
            teamwork.post_system_event(
                room_id,
                content=content,
                kind=kind,
                sender=sender,
                dedupe_key=dedupe_key,
                meta=meta,
            )
        )

    async def handle_room_resume(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        msg = str(body.get("message") or "").strip() or None
        model_by_harness = body.get("model_by_harness") if isinstance(body.get("model_by_harness"), dict) else None
        effort_by_harness = body.get("effort_by_harness") if isinstance(body.get("effort_by_harness"), dict) else None
        return web.json_response(
            teamwork.resume_room(
                room_id,
                message=msg,
                model_by_harness=model_by_harness,
                effort_by_harness=effort_by_harness,
            ),
            status=202,
        )

    async def handle_room_archive_preview(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        mode = str(request.query.get("mode") or "archive").strip()
        return web.json_response(teamwork.preview_archive(room_id, mode=mode))

    async def handle_room_sync(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        targets = body.get("targets") if isinstance(body.get("targets"), list) else None
        title = str(body.get("title") or "").strip() or None
        summary = str(body.get("summary") or "").strip() or None
        return web.json_response(teamwork.sync_room_to_mainline(room_id, targets=targets, title=title, summary=summary))

    async def handle_room_archive(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        body = await _read_json_body(request)
        targets = body.get("targets") if isinstance(body.get("targets"), list) else None
        title = str(body.get("title") or "").strip() or None
        summary = str(body.get("summary") or "").strip() or None
        return web.json_response(teamwork.archive_room(room_id, targets=targets, title=title, summary=summary))

    async def handle_room_delete(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        return web.json_response(teamwork.delete_room(room_id))

    async def handle_room_stream(request: web.Request) -> web.StreamResponse:
        room_id = request.match_info["room_id"]
        loop = asyncio.get_running_loop()
        sub_q = teamwork.subscribe_room(room_id, loop)
        bundle = teamwork.get_room_bundle(room_id)
        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        try:
            snap = json.dumps({"type": "snapshot", **bundle}, ensure_ascii=False)
            await response.write(f"data: {snap}\n\n".encode("utf-8"))
            while True:
                try:
                    ev = await asyncio.wait_for(sub_q.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    await response.write(b": keepalive\n\n")
                    continue
                if ev is None:
                    break
                payload = json.dumps(ev, ensure_ascii=False)
                await response.write(f"data: {payload}\n\n".encode("utf-8"))
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            teamwork.unsubscribe_room(room_id, loop, sub_q)
        return response

    # --- Chat Workbench & Threads API ---
    async def handle_threads_list(_request: web.Request) -> web.Response:
        reg = load_all_threads(cfg)
        active_map = run_manager.list_active_conversations()
        enriched = []
        for item in reg["threads"]:
            cid = item["conversation_id"]
            rt = active_map.get(cid, {"active": False, "conversation_id": cid})
            enriched.append({**item, "runtime": rt})
        return web.json_response(
            {
                "path": reg["path"],
                "exists": reg["exists"],
                "schema_version": reg.get("schema_version", 2),
                "updated_at": reg["updated_at"],
                "ra_enabled": is_ra_enabled(cfg),
                "chats_enabled": True,
                "chat_count": reg.get("chat_count", 0),
                "ra_count": reg.get("ra_count", 0),
                "available_harnesses": available_harnesses(cfg),
                "threads": enriched,
                "active_conversations": active_map,
                "error": reg["error"],
            }
        )

    async def handle_chats_create(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        title = body.get("title")
        first_prompt = body.get("first_prompt")
        harness = body.get("harness")
        cwd = body.get("cwd")
        if title is not None and not isinstance(title, str):
            raise ValueError("title 必须为字符串或 null。")
        if first_prompt is not None and not isinstance(first_prompt, str):
            raise ValueError("first_prompt 必须为字符串或 null。")
        if harness is not None and not isinstance(harness, str):
            raise ValueError("harness 必须为字符串或 null。")
        if cwd is not None and not isinstance(cwd, str):
            raise ValueError("cwd 必须为字符串或 null。")

        loop = asyncio.get_running_loop()
        entry = await loop.run_in_executor(
            None,
            lambda: create_chat_thread(
                cfg,
                title=title,
                first_prompt=first_prompt,
                harness=harness,
                cwd=cwd,
            ),
        )
        cid = entry["conversation_id"]
        return web.json_response(
            {
                "ok": True,
                "chat": {**entry, "runtime": run_manager.get_conversation_status(cid)},
            }
        )

    async def handle_chats_update(request: web.Request) -> web.Response:
        chat_id = validate_conversation_id(request.match_info["chat_id"])
        body = await _read_json_body(request)
        title = body.get("title") if "title" in body else None
        pinned = body.get("pinned") if "pinned" in body else None
        archived = body.get("archived") if "archived" in body else None
        if title is not None and not isinstance(title, str):
            raise ValueError("title 必须为字符串。")
        if pinned is not None and not isinstance(pinned, bool):
            raise ValueError("pinned 必须为布尔值。")
        if archived is not None and not isinstance(archived, bool):
            raise ValueError("archived 必须为布尔值。")

        updated = update_chat_meta(cfg, chat_id, title=title, pinned=pinned, archived=archived)
        cid = updated["conversation_id"]
        if archived is True:
            monitor_engine.on_chat_deleted(chat_id)
            if cid != chat_id:
                monitor_engine.on_chat_deleted(cid)
        return web.json_response(
            {
                "ok": True,
                "chat": {**updated, "runtime": run_manager.get_conversation_status(cid)},
            }
        )

    def _require_general_chat(identifier: str) -> dict[str, Any]:
        entry = resolve_any_thread_entry(cfg, identifier)
        if entry is None:
            raise FileNotFoundError(f"未找到普通对话：{identifier}")
        if entry.get("registry") != "chat":
            raise ValueError("仅支持对普通对话执行回撤/分叉/代码还原，Ra 项目线程保持只增不撤。")
        return entry

    async def handle_chats_rewind_preview(request: web.Request) -> web.Response:
        chat_id = validate_conversation_id(request.match_info["chat_id"])
        entry = _require_general_chat(chat_id)
        raw_seq = request.query.get("to_seq")
        if raw_seq is None:
            raise ValueError("缺少查询参数 to_seq。")
        try:
            to_seq = int(raw_seq)
        except ValueError as exc:
            raise ValueError("to_seq 必须为整数。") from exc

        ledger_raw = entry.get("ledger_file")
        turns = _read_ledger_turns(Path(ledger_raw)) if isinstance(ledger_raw, str) and ledger_raw else []
        max_seq = int(turns[-1].get("seq", 0)) if turns else 0
        if to_seq < 0 or to_seq >= max_seq:
            raise ValueError(f"to_seq={to_seq} 超出可回撤范围 (0–{max(0, max_seq - 1)})。")

        kept_turns = [t for t in turns if int(t.get("seq", 0)) <= to_seq]
        dropped_turns = [t for t in turns if int(t.get("seq", 0)) > to_seq]
        refill_prompt = str(dropped_turns[0].get("user_text") or "") if dropped_turns else ""
        dropped_traces = filter_traces_for_turns(
            traces_dir_for_config(cfg),
            thread_name=entry["name"],
            target_turns=dropped_turns,
        )
        loop = asyncio.get_running_loop()
        code_preview = await loop.run_in_executor(
            None,
            lambda: preview_rewind_code(
                cfg,
                entry["name"],
                Path(entry["cwd"]),
                to_seq,
                dropped_traces=dropped_traces,
            ),
        )
        return web.json_response(
            {
                "ok": True,
                "chat_id": entry["name"],
                "to_seq": to_seq,
                "kept_count": len(kept_turns),
                "dropped_count": len(dropped_turns),
                "refill_prompt": refill_prompt,
                "code": code_preview,
            }
        )

    async def handle_chats_rewind(request: web.Request) -> web.Response:
        chat_id = validate_conversation_id(request.match_info["chat_id"])
        entry = _require_general_chat(chat_id)
        if not is_ra_enabled(cfg):
            raise ValueError("未启用 Ra 多 Harness 配置（缺少 harnesses.json / ra-thread）。")
        if run_manager.is_thread_active(entry):
            raise RunConflictError(f"对话 {entry.get('title') or entry['name']} 正在执行中，请等待完成或停止后再回撤。")

        body = await _read_json_body(request)
        raw_seq = body.get("to_seq")
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int):
            raise ValueError("to_seq 必须为整数。")
        to_seq = int(raw_seq)
        restore_code = bool(body.get("restore_code", False))
        force_conflicts = body.get("force_conflict_paths") or []
        skip_paths = body.get("skip_paths") or []
        if not isinstance(force_conflicts, list) or not all(isinstance(x, str) for x in force_conflicts):
            raise ValueError("force_conflict_paths 必须为字符串数组。")
        if not isinstance(skip_paths, list) or not all(isinstance(x, str) for x in skip_paths):
            raise ValueError("skip_paths 必须为字符串数组。")

        ledger_raw = entry.get("ledger_file")
        turns_before = _read_ledger_turns(Path(ledger_raw)) if isinstance(ledger_raw, str) and ledger_raw else []
        max_seq = int(turns_before[-1].get("seq", 0)) if turns_before else 0
        if to_seq < 0 or to_seq >= max_seq:
            raise ValueError(f"to_seq={to_seq} 超出可回撤范围 (0–{max(0, max_seq - 1)})。")

        kept_before = [t for t in turns_before if int(t.get("seq", 0)) <= to_seq]
        dropped_before = [t for t in turns_before if int(t.get("seq", 0)) > to_seq]
        refill_prompt = str(dropped_before[0].get("user_text") or "") if dropped_before else ""

        chat_hcfg = ensure_chat_harness_config(cfg)
        loop = asyncio.get_running_loop()

        code_preview: dict[str, Any] | None = None
        if restore_code:
            code_preview = await loop.run_in_executor(
                None,
                lambda: preview_rewind_code(cfg, entry["name"], Path(entry["cwd"]), to_seq),
            )

        rewind_res = await loop.run_in_executor(
            None,
            lambda: ra_rewind_thread(
                cfg,
                entry["name"],
                to_seq,
                harness_config_override=chat_hcfg,
            ),
        )

        dropped_turns = rewind_res.get("dropped_turns") if isinstance(rewind_res.get("dropped_turns"), list) else dropped_before
        try:
            prune_traces_for_dropped_turns(
                traces_dir_for_config(cfg),
                thread_name=entry["name"],
                dropped_turns=dropped_turns,
                kept_turns=kept_before,
            )
        except Exception:
            pass

        code_restore_res: dict[str, Any] | None = None
        if restore_code and code_preview and code_preview.get("target_tree"):
            force_set = set(force_conflicts)
            skip_set = set(skip_paths)
            selected_paths: list[str] = []
            skipped_conflicts: list[str] = []
            for f in code_preview.get("files") or []:
                rel = f.get("path")
                if not isinstance(rel, str):
                    continue
                if rel in skip_set:
                    if f.get("conflict"):
                        skipped_conflicts.append(rel)
                    continue
                if f.get("conflict") and rel not in force_set:
                    skipped_conflicts.append(rel)
                    continue
                selected_paths.append(rel)
            if selected_paths:
                code_restore_res = await loop.run_in_executor(
                    None,
                    lambda: restore_workspace_paths(
                        cfg,
                        entry["name"],
                        Path(entry["cwd"]),
                        str(code_preview["target_tree"]),
                        paths=selected_paths,
                        rewound_to_seq=to_seq,
                        skipped_conflicts=skipped_conflicts,
                        save_pre_rewind=True,
                    ),
                )
            else:
                truncate_chat_checkpoints(cfg, entry["name"], to_seq)
                code_restore_res = {
                    "restored_paths": [],
                    "deleted_paths": [],
                    "skipped_conflicts": skipped_conflicts,
                    "pre_rewind_available": bool(load_chat_checkpoints(cfg, entry["name"]).get("last_pre_rewind")),
                }
        else:
            truncate_chat_checkpoints(cfg, entry["name"], to_seq)

        touch_chat_updated_at(cfg, entry["name"])
        updated = resolve_any_thread_entry(cfg, entry["name"]) or entry
        cid = updated["conversation_id"]
        return web.json_response(
            {
                "ok": True,
                "chat": {**updated, "runtime": run_manager.get_conversation_status(cid)},
                "rewind": rewind_res,
                "code_restore": code_restore_res,
                "refill_prompt": refill_prompt,
            }
        )

    async def handle_chats_undo_code_restore(request: web.Request) -> web.Response:
        chat_id = validate_conversation_id(request.match_info["chat_id"])
        entry = _require_general_chat(chat_id)
        if run_manager.is_thread_active(entry):
            raise RunConflictError(f"对话 {entry.get('title') or entry['name']} 正在执行中，请稍后再试。")
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(
            None,
            lambda: undo_last_code_restore(cfg, entry["name"], Path(entry["cwd"])),
        )
        touch_chat_updated_at(cfg, entry["name"])
        return web.json_response(res)

    async def handle_chats_fork(request: web.Request) -> web.Response:
        chat_id = validate_conversation_id(request.match_info["chat_id"])
        entry = _require_general_chat(chat_id)
        if run_manager.is_thread_active(entry):
            raise RunConflictError(f"对话 {entry.get('title') or entry['name']} 正在执行中，请等待完成后再分叉。")
        body = await _read_json_body(request)
        raw_seq = body.get("up_to_seq")
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int):
            raise ValueError("up_to_seq 必须为整数。")
        title = body.get("title")
        if title is not None and not isinstance(title, str):
            raise ValueError("title 必须为字符串或 null。")
        cwd_mode = body.get("cwd_mode") or "auto"
        if cwd_mode not in ("auto", "empty"):
            raise ValueError("cwd_mode 必须为 'auto' 或 'empty'。")

        loop = asyncio.get_running_loop()
        forked = await loop.run_in_executor(
            None,
            lambda: fork_chat_thread(
                cfg,
                entry["name"],
                up_to_seq=int(raw_seq),
                title=title,
                cwd_mode=str(cwd_mode),
            ),
        )
        cid = forked["conversation_id"]
        return web.json_response(
            {
                "ok": True,
                "chat": {**forked, "runtime": run_manager.get_conversation_status(cid)},
            }
        )

    async def handle_thread_switch(request: web.Request) -> web.Response:
        thread_name = request.match_info["name"]
        entry = resolve_any_thread_entry(cfg, thread_name)
        if entry is None:
            return _json_error(404, f"未找到线程或对话：{thread_name}")
        if not is_ra_enabled(cfg):
            raise ValueError("未启用 Ra 多 Harness 配置（缺少 harnesses.json / ra-thread）。")
        if run_manager.is_thread_active(entry):
            raise RunConflictError(f"线程 {entry['name']} 正在执行中，请等待完成或停止后再切换 Harness。")

        body = await _read_json_body(request)
        target = body.get("target")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("target 不能为空。")
        eager = bool(body.get("eager", False))
        hcfg_override = ensure_chat_harness_config(cfg) if entry.get("registry") == "chat" else None

        loop = asyncio.get_running_loop()
        sw_res = await loop.run_in_executor(
            None,
            lambda: ra_switch_thread(
                cfg,
                entry["name"],
                target.strip(),
                eager=eager,
                harness_config_override=hcfg_override,
            ),
        )
        updated = resolve_any_thread_entry(cfg, entry["name"]) or entry
        cid = updated["conversation_id"]
        return web.json_response(
            {
                "ok": True,
                "thread": {**updated, "runtime": run_manager.get_conversation_status(cid)},
                "switch": sw_res,
            }
        )

    async def handle_thread_sync(request: web.Request) -> web.Response:
        thread_name = request.match_info["name"]
        entry = resolve_any_thread_entry(cfg, thread_name)
        if entry is None:
            return _json_error(404, f"未找到线程或对话：{thread_name}")
        if not is_ra_enabled(cfg):
            raise ValueError("未启用 Ra 多 Harness 配置。")
        body = await _read_json_body(request) if request.can_read_body else {}
        from_h = body.get("from") if isinstance(body, dict) and isinstance(body.get("from"), str) else None
        hcfg_override = ensure_chat_harness_config(cfg) if entry.get("registry") == "chat" else None
        loop = asyncio.get_running_loop()
        sync_res = await loop.run_in_executor(
            None,
            lambda: ra_sync_thread(
                cfg,
                entry["name"],
                from_harness=from_h,
                harness_config_override=hcfg_override,
            ),
        )
        updated = resolve_any_thread_entry(cfg, entry["name"]) or entry
        return web.json_response({"ok": True, "thread": updated, "sync": sync_res})

    async def handle_conversation_turns(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        runtime = run_manager.get_conversation_status(conv_id)
        entry = resolve_any_thread_entry(cfg, conv_id)
        tdir = traces_dir_for_config(cfg)
        if entry is not None:
            is_chat = entry.get("registry") == "chat"
            ledger_raw = entry.get("ledger_file")
            hcfg_override = ensure_chat_harness_config(cfg) if is_chat else None
            if (
                is_ra_enabled(cfg)
                and not entry.get("session_pending")
                and not runtime.get("active")
                and not run_manager.is_thread_active(entry)
            ):
                loop = asyncio.get_running_loop()
                try:
                    await loop.run_in_executor(
                        None,
                        lambda: ra_sync_thread(cfg, entry["name"], harness_config_override=hcfg_override),
                    )
                    entry = resolve_any_thread_entry(cfg, entry["name"]) or entry
                    ledger_raw = entry.get("ledger_file")
                except Exception:
                    pass
            cp_doc = load_chat_checkpoints(cfg, entry["name"]) if is_chat else {}
            cp_by_seq = {
                int(c["seq"]): c
                for c in (cp_doc.get("turns") or [])
                if isinstance(c, dict) and c.get("seq") is not None
            }
            pre_rewind_avail = bool(cp_doc.get("last_pre_rewind")) if is_chat else False

            if isinstance(ledger_raw, str) and ledger_raw and Path(ledger_raw).is_file():
                items = load_canonical_turns_as_ffa(Path(ledger_raw), conv_id)
                items = attach_traces_to_turns(items, traces_dir=tdir, thread_name=entry["name"], conversation_id=conv_id)
                if is_chat and cp_by_seq:
                    for item in items:
                        seq_val = item.get("seq")
                        if isinstance(seq_val, int) and seq_val in cp_by_seq:
                            cfiles = cp_by_seq[seq_val].get("changed_files") or []
                            item["checkpoint"] = {
                                "changed_count": len(cfiles),
                                "files": [
                                    {
                                        "path": f.get("path"),
                                        "status": f.get("status"),
                                        "added": f.get("added", 0),
                                        "deleted": f.get("deleted", 0),
                                    }
                                    for f in cfiles[:50]
                                    if isinstance(f, dict)
                                ],
                            }
                return web.json_response(
                    {
                        "conversation_id": conv_id,
                        "thread_name": entry["name"],
                        "active_harness": entry.get("active_harness", "agy"),
                        "source": "canonical_ledger",
                        "items": items,
                        "pre_rewind_available": pre_rewind_avail,
                        "runtime": runtime,
                        "error": None,
                    }
                )
            if is_chat:
                return web.json_response(
                    {
                        "conversation_id": conv_id,
                        "thread_name": entry["name"],
                        "active_harness": entry.get("active_harness", "agy"),
                        "source": "canonical_ledger",
                        "items": [],
                        "pre_rewind_available": pre_rewind_avail,
                        "runtime": runtime,
                        "error": None,
                    }
                )
        try:
            turns = load_conversation_turns(
                conv_id,
                agy_data_dir=cfg.agy_data_dir,
                log_dir=cfg.protocol_log_dir,
            )
            items = [t.as_dict() for t in turns]
            items = attach_traces_to_turns(
                items,
                traces_dir=tdir,
                thread_name=entry["name"] if entry else None,
                conversation_id=conv_id,
            )
            return web.json_response(
                {
                    "conversation_id": conv_id,
                    "thread_name": entry["name"] if entry else None,
                    "active_harness": entry.get("active_harness", "agy") if entry else "agy",
                    "source": "transcript",
                    "items": items,
                    "runtime": runtime,
                    "error": None,
                }
            )
        except InterfaceError as exc:
            msg = str(exc)
            return web.json_response(
                {
                    "conversation_id": conv_id,
                    "items": [],
                    "runtime": runtime,
                    "error": None if "does not exist" in msg else msg,
                }
            )

    async def handle_conversation_tui_cmd(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        entry = resolve_any_thread_entry(cfg, conv_id)
        req_h = request.query.get("harness")
        hcfg_override = ensure_chat_harness_config(cfg) if entry and entry.get("registry") == "chat" else None
        loop = asyncio.get_running_loop()
        info = await loop.run_in_executor(
            None,
            lambda: get_open_tui_command(
                cfg,
                entry,
                conversation_id=conv_id,
                harness=req_h,
                harness_config_override=hcfg_override,
            ),
        )
        return web.json_response({"conversation_id": conv_id, **info})

    def _resolve_skills_context(
        conv_id: str | None,
        raw_cwd: str | None,
    ) -> tuple[dict[str, Any] | None, Path | None, bool, str | None]:
        entry = resolve_any_thread_entry(cfg, conv_id) if conv_id else None
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cwd_path: Path | None = Path(raw_cwd.strip()).expanduser()
        elif entry and entry.get("cwd"):
            cwd_path = Path(entry["cwd"]).expanduser()
        elif conv_id:
            cwd_path = resolve_thread_cwd(cfg.threads_file, conv_id)
        else:
            cwd_path = None
        isolated_ws = is_isolated_chat_workspace(cfg, cwd_path, entry)
        skey = session_key_for_thread(conv_id, entry) if conv_id else None
        return entry, cwd_path, isolated_ws, skey

    def _resolve_eff_harness(entry: dict[str, Any] | None, raw_harness: str | None) -> str:
        val = (raw_harness or (entry.get("active_harness") if isinstance(entry, dict) else None) or "agy")
        return str(val).strip().lower() or "agy"

    def _build_session_skills_payload(
        conv_id: str | None,
        raw_cwd: str | None,
    ) -> dict[str, Any]:
        _entry, cwd_path, isolated_ws, skey = _resolve_skills_context(conv_id, raw_cwd)
        disabled = get_disabled_skills(cfg, skey) if skey else set()
        skills = discover_skills(
            cwd_path,
            global_skills_dir=cfg.skills_dir,
            isolated_cwd=isolated_ws,
        )
        rules = discover_rules(
            cwd_path,
            global_rules_dir=cfg.rules_dir,
            isolated_cwd=isolated_ws,
            include_workspace=True,
            include_global=True,
        )
        items = [s.as_dict(enabled=(s.name.lower() not in disabled)) for s in skills]
        enabled_count = sum(1 for item in items if item["enabled"])
        return {
            "conversation_id": conv_id,
            "session_key": skey,
            "cwd": str(cwd_path) if cwd_path else None,
            "global_skills_dir": str(cfg.skills_dir),
            "rules_dir": str(cfg.rules_dir),
            "enabled_count": enabled_count,
            "total_count": len(items),
            "items": items,
            "rules_count": len(rules),
            "rules": [r.as_dict() for r in rules],
        }

    async def handle_global_skills(request: web.Request) -> web.Response:
        raw_cwd = request.query.get("cwd")
        payload = _build_session_skills_payload(None, raw_cwd)
        _entry, cwd_path, isolated_ws, _skey = _resolve_skills_context(None, raw_cwd)
        eff_h = _resolve_eff_harness(None, request.query.get("harness"))
        payload["slash_commands"] = discover_slash_commands(
            cwd_path,
            global_skills_dir=cfg.skills_dir,
            isolated_cwd=isolated_ws,
            harness=eff_h,
        )
        return web.json_response(payload)

    async def handle_conversation_skills(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        raw_cwd = request.query.get("cwd")
        return web.json_response(_build_session_skills_payload(conv_id, raw_cwd))

    async def handle_conversation_skills_patch(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        body = await _read_json_body(request)
        raw_cwd_body = body.get("cwd")
        if raw_cwd_body is not None and not isinstance(raw_cwd_body, str):
            raise ValueError("cwd 必须为字符串或 null。")
        raw_cwd = raw_cwd_body if isinstance(raw_cwd_body, str) else request.query.get("cwd")
        raw_h = body.get("harness") if isinstance(body.get("harness"), str) else request.query.get("harness")
        entry, cwd_path, isolated_ws, skey = _resolve_skills_context(conv_id, raw_cwd)
        assert skey is not None

        if "disabled_skills" in body:
            raw_disabled = body.get("disabled_skills")
            if not isinstance(raw_disabled, list) or not all(isinstance(x, str) for x in raw_disabled):
                raise ValueError("disabled_skills 必须是字符串数组。")
            set_disabled_skills(cfg, skey, raw_disabled)
        elif "skill" in body and "enabled" in body:
            skill_name = body.get("skill")
            enabled_val = body.get("enabled")
            if not isinstance(skill_name, str) or not skill_name.strip():
                raise ValueError("skill 必须为非空字符串。")
            if not isinstance(enabled_val, bool):
                raise ValueError("enabled 必须为布尔值。")
            toggle_session_skill(cfg, skey, skill_name, enabled_val)
        else:
            raise ValueError("请提供 disabled_skills 数组或 skill + enabled 参数。")

        payload = _build_session_skills_payload(conv_id, raw_cwd)
        disabled = get_disabled_skills(cfg, skey)
        payload["ok"] = True
        payload["slash_commands"] = discover_slash_commands(
            cwd_path,
            global_skills_dir=cfg.skills_dir,
            disabled_skills=disabled,
            isolated_cwd=isolated_ws,
            harness=_resolve_eff_harness(entry, raw_h),
        )
        return web.json_response(payload)

    async def handle_conversation_slash_commands(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        raw_cwd = request.query.get("cwd")
        entry, cwd_path, isolated_ws, skey = _resolve_skills_context(conv_id, raw_cwd)
        disabled = get_disabled_skills(cfg, skey) if skey else set()
        eff_h = _resolve_eff_harness(entry, request.query.get("harness"))
        items = discover_slash_commands(
            cwd_path,
            global_skills_dir=cfg.skills_dir,
            disabled_skills=disabled,
            isolated_cwd=isolated_ws,
            harness=eff_h,
        )
        return web.json_response(
            {
                "conversation_id": conv_id,
                "cwd": str(cwd_path) if cwd_path else None,
                "items": items,
            }
        )

    async def handle_conversation_stream(request: web.Request) -> web.StreamResponse:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        loop = asyncio.get_running_loop()
        history, queue = run_manager.subscribe_conversation(conv_id, loop)
        try:
            snapshot_payload = json.dumps(
                {
                    "type": "snapshot",
                    "conversation_id": conv_id,
                    "runtime": run_manager.get_conversation_status(conv_id),
                },
                ensure_ascii=False,
            )
            await response.write(f"data: {snapshot_payload}\n\n".encode("utf-8"))
            for item in history:
                payload = json.dumps(item, ensure_ascii=False)
                await response.write(f"data: {payload}\n\n".encode("utf-8"))
            await response.write(
                f"data: {json.dumps({'type': 'replay_done', 'conversation_id': conv_id})}\n\n".encode("utf-8")
            )

            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    await response.write(b": keepalive\n\n")
                    continue
                if ev is None:
                    break
                payload = json.dumps(ev, ensure_ascii=False)
                await response.write(f"data: {payload}\n\n".encode("utf-8"))
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            run_manager.unsubscribe_conversation(conv_id, loop, queue)
        return response

    async def handle_conversation_chat(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        body = await _read_json_body(request)
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt 不能为空。")
        entry = resolve_any_thread_entry(cfg, conv_id)
        raw_cwd = body.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cwd_path = Path(raw_cwd.strip())
        elif raw_cwd is None:
            resolved = Path(entry["cwd"]).expanduser() if entry else resolve_thread_cwd(cfg.threads_file, conv_id)
            if resolved is None:
                raise ValueError("未找到该会话，请显式传入 cwd。")
            cwd_path = resolved
        else:
            raise ValueError("cwd 必须为非空字符串。")
        overrides = body.get("overrides")
        if overrides is not None and not isinstance(overrides, dict):
            raise ValueError("overrides 必须是对象。")

        harness = body.get("harness")
        if not isinstance(harness, str) or not harness.strip():
            harness = entry.get("active_harness", "agy") if entry else "agy"
        effort = body.get("effort") if isinstance(body.get("effort"), str) else None
        raw_images = body.get("images")
        images: list[str] = [str(p) for p in raw_images if isinstance(p, str)] if isinstance(raw_images, list) else []
        if not images and "[用户附图" in prompt:
            for m in re.finditer(r"^\s*-\s+(/\S+)\s*$", prompt, re.MULTILINE):
                images.append(m.group(1))

        turn_id = run_manager.send_chat_async(
            conversation_id=conv_id,
            cwd=cwd_path,
            prompt=prompt,
            overrides=overrides,
            harness=harness.strip(),
            effort=effort.strip() if effort else None,
            images=images,
            thread_entry=entry,
        )
        return web.json_response(
            {
                "turn_id": turn_id,
                "conversation_id": conv_id,
                "harness": harness.strip(),
                "runtime": run_manager.get_conversation_status(conv_id),
            }
        )

    async def handle_conversation_interrupt(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        sent = run_manager.interrupt_conversation(conv_id)
        return web.json_response({"conversation_id": conv_id, "signal_sent": sent})

    async def handle_conversation_compact(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        entry = resolve_any_thread_entry(cfg, conv_id)
        if entry is not None and entry.get("session_pending"):
            raise ValueError("该新对话尚未发送首条消息，暂无需压缩。")
        if entry is not None and str(entry.get("active_harness") or "agy") != "agy":
            raise ValueError(f"当前引擎为 {entry.get('active_harness')}，仅 agy 支持原生 /compact 压缩。")
        if run_manager.is_conversation_active(conv_id):
            raise RunConflictError(f"会话 {conv_id} 正在执行中，请等待完成或停止后再压缩。")
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, lambda: compact_conversation(cfg, conv_id))
        return web.json_response(result)

    async def _save_uploaded_image(request: web.Request, subdir: str) -> web.Response:
        reader = await request.multipart()
        file_part: dict[str, Any] | None = None
        model_part: dict[str, Any] | None = None
        while True:
            part = await reader.next()
            if part is None:
                break
            pname = str(part.name or "").strip()
            if pname not in ("file", "model_file"):
                continue
            orig_name = Path(part.filename or "image.png").name
            ext = Path(orig_name).suffix.lower()
            ctype = (part.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if not ext and ctype in _MIME_TO_EXT:
                ext = _MIME_TO_EXT[ctype]
            if ext not in ALLOWED_IMAGE_EXTS:
                if pname == "file":
                    raise ValueError("仅支持上传 png / jpg / jpeg / gif / webp / bmp 格式图片。")
                continue
            chunks: list[bytes] = []
            total_size = 0
            while True:
                chunk = await part.read_chunk(size=65536)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > MAX_UPLOAD_IMAGE_BYTES:
                    return _json_error(413, f"单张图片不能超过 {MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)} MB。")
                chunks.append(chunk)
            if total_size == 0:
                if pname == "file":
                    raise ValueError("上传的图片内容为空。")
                continue
            item = {
                "orig_name": orig_name,
                "ext": ext,
                "ctype": ctype,
                "size": total_size,
                "data": b"".join(chunks),
            }
            if pname == "file" and file_part is None:
                file_part = item
            elif pname == "model_file" and model_part is None:
                model_part = item

        if file_part is None:
            raise ValueError("缺少 file 上传字段。")

        safe_stem = _SAFE_FILENAME_RE.sub("_", Path(file_part["orig_name"]).stem).strip("._-") or "image"
        stamp = datetime.now(cfg.timezone).strftime("%Y%m%d-%H%M%S")
        dest_dir = uploads_dir / subdir
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = (dest_dir / f"{stamp}-{uuid4().hex[:8]}-{safe_stem[:48]}{file_part['ext']}").resolve()
        dest_path.write_bytes(file_part["data"])

        model_dest_path: Path | None = None
        model_size: int | None = None
        if model_part is not None:
            model_dest_path = dest_path.with_name(f"{dest_path.stem}-model{model_part['ext']}").resolve()
            model_dest_path.write_bytes(model_part["data"])
            model_size = int(model_part["size"])

        effective_path = model_dest_path or dest_path
        guessed_mime = file_part["ctype"] or mimetypes.guess_type(str(dest_path))[0] or "application/octet-stream"
        return web.json_response(
            {
                "path": str(effective_path),
                "original_path": str(dest_path),
                "url": f"/api/media?path={quote(str(dest_path), safe='')}",
                "name": file_part["orig_name"],
                "size": file_part["size"],
                "model_size": model_size,
                "compressed": bool(model_dest_path),
                "mime": guessed_mime,
            }
        )

    async def handle_conversation_upload(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        return await _save_uploaded_image(request, conv_id)

    async def handle_room_upload(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        room = teamwork.store.load_room(room_id)
        if room.get("status") == "archived":
            raise TeamworkConflictError("已归档作战群只读，无法上传图片")
        return await _save_uploaded_image(request, room_id)

    async def handle_media_get(request: web.Request) -> web.StreamResponse:
        raw_path = request.query.get("path")
        if raw_path is None:
            raise ValueError("缺少 path 查询参数。")
        target = _resolve_allowed_image(raw_path)
        return web.FileResponse(
            target,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def handle_plugins_list(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "plugins": plugin_manager.list_descriptors(),
                "errors": plugin_manager.load_errors,
            }
        )

    async def handle_plugin_ui_asset(request: web.Request) -> web.StreamResponse:
        pid = request.match_info["plugin_id"]
        rel = request.match_info["rel_path"]
        plugin = plugin_manager.get(pid)
        if plugin is None:
            raise FileNotFoundError(f"未找到已加载插件：{pid}")
        root = plugin.manifest.root_dir.resolve()
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise web.HTTPForbidden(
                text=json.dumps({"error": "非法插件静态资源路径"}, ensure_ascii=False),
                content_type="application/json",
            )
        return web.FileResponse(target, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    app.router.add_get("/", handle_index)
    app.router.add_static("/static", STATIC_DIR, show_index=False)

    app.router.add_get("/api/meta", handle_meta)
    app.router.add_get("/api/plugins", handle_plugins_list)
    app.router.add_get("/api/plugins/{plugin_id}/ui/{rel_path:.*}", handle_plugin_ui_asset)
    plugin_manager.register_web_routes(app)
    app.router.add_get("/api/skills", handle_global_skills)
    app.router.add_get("/api/agy/conversations", handle_agy_conversations)
    app.router.add_get("/api/agy/models", handle_agy_models)
    app.router.add_get("/api/harnesses/models", handle_harnesses_models)
    app.router.add_get("/api/templates", handle_templates)
    app.router.add_get("/api/templates/{name}/render", handle_template_render)

    app.router.add_get("/api/plans", handle_plans_list)
    app.router.add_get("/api/plans/load", handle_plans_load)
    app.router.add_get("/api/plans/projects", handle_plans_projects)
    app.router.add_post("/api/plans/validate", handle_plans_validate)
    app.router.add_post("/api/plans/save", handle_plans_save)
    app.router.add_post("/api/plans/import-md", handle_plans_import_md)
    app.router.add_post("/api/plans/sync-md", handle_plans_sync_md)
    app.router.add_post("/api/plans/review-md", handle_plans_review_md)
    app.router.add_delete("/api/plans/{name}", handle_plans_delete)

    app.router.add_get("/api/threads", handle_threads_list)
    app.router.add_post("/api/chats", handle_chats_create)
    app.router.add_patch("/api/chats/{chat_id}", handle_chats_update)
    app.router.add_get("/api/chats/{chat_id}/rewind-preview", handle_chats_rewind_preview)
    app.router.add_post("/api/chats/{chat_id}/rewind", handle_chats_rewind)
    app.router.add_post("/api/chats/{chat_id}/undo-code-restore", handle_chats_undo_code_restore)
    app.router.add_post("/api/chats/{chat_id}/fork", handle_chats_fork)
    app.router.add_post("/api/threads/{name}/switch", handle_thread_switch)
    app.router.add_post("/api/threads/{name}/sync", handle_thread_sync)
    app.router.add_get("/api/media", handle_media_get)
    app.router.add_get("/api/conversations/{conv_id}/turns", handle_conversation_turns)
    app.router.add_get("/api/conversations/{conv_id}/tui-cmd", handle_conversation_tui_cmd)
    app.router.add_get("/api/conversations/{conv_id}/skills", handle_conversation_skills)
    app.router.add_patch("/api/conversations/{conv_id}/skills", handle_conversation_skills_patch)
    app.router.add_get("/api/conversations/{conv_id}/slash-commands", handle_conversation_slash_commands)
    app.router.add_get("/api/conversations/{conv_id}/stream", handle_conversation_stream)
    app.router.add_post("/api/conversations/{conv_id}/uploads", handle_conversation_upload)
    app.router.add_post("/api/conversations/{conv_id}/chat", handle_conversation_chat)
    app.router.add_post("/api/conversations/{conv_id}/interrupt", handle_conversation_interrupt)
    app.router.add_post("/api/conversations/{conv_id}/compact", handle_conversation_compact)

    app.router.add_get("/api/runs", handle_runs_list)
    app.router.add_post("/api/runs/start", handle_runs_start)
    app.router.add_get("/api/runs/{run_id}", handle_run_detail)
    app.router.add_get("/api/runs/{run_id}/inspect", handle_run_inspect)
    app.router.add_get("/api/runs/{run_id}/turns", handle_run_turns)
    app.router.add_get("/api/runs/{run_id}/stream", handle_run_stream)
    app.router.add_post("/api/runs/{run_id}/pause", handle_run_pause)
    app.router.add_post("/api/runs/{run_id}/interrupt", handle_run_interrupt)
    app.router.add_post("/api/runs/{run_id}/resume", handle_run_resume)
    app.router.add_put("/api/runs/{run_id}/plan", handle_run_update_plan)
    app.router.add_post("/api/runs/{run_id}/abort", handle_run_abort)

    # --- Universal Monitors ---
    def _extract_monitor_actor(request: web.Request) -> MonitorActor:
        hdr = request.headers
        src = str(hdr.get("X-FFA-Actor-Source") or "").strip().lower()
        rid = str(hdr.get("X-FFA-Room-Id") or "").strip() or None
        cid = str(hdr.get("X-FFA-Chat-Id") or "").strip() or None
        mem = str(hdr.get("X-FFA-Member") or "").strip() or None
        role = str(hdr.get("X-FFA-Role") or "").strip().lower() or None
        if not src and not (rid or cid or mem or role):
            return MonitorActor(source="user")
        return MonitorActor(source=src or "agent", room_id=rid, chat_id=cid, member=mem, role=role)

    async def handle_monitors_list(request: web.Request) -> web.Response:
        q = request.query
        monitors = monitor_engine.list_monitors(
            room_id=q.get("room_id") or None,
            chat_id=q.get("chat_id") or None,
            member=q.get("member") or None,
            status=q.get("status") or None,
            active_only=str(q.get("active_only") or "").lower() in {"1", "true", "yes"},
        )
        return web.json_response({"monitors": monitors, "config": monitor_engine.get_config()})

    async def handle_monitors_create(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        actor = _extract_monitor_actor(request)
        mon = monitor_engine.create_monitor(body, actor=actor)
        return web.json_response({"ok": True, "monitor": mon}, status=201)

    async def handle_monitors_config_get(_request: web.Request) -> web.Response:
        return web.json_response({"config": monitor_engine.get_config()})

    async def handle_monitors_config_patch(request: web.Request) -> web.Response:
        body = await _read_json_body(request)
        cfg_out = monitor_engine.update_config(body)
        return web.json_response({"ok": True, "config": cfg_out})

    async def handle_monitor_get(request: web.Request) -> web.Response:
        mid = request.match_info["monitor_id"]
        return web.json_response({"monitor": monitor_engine.get_monitor(mid)})

    async def handle_monitor_probe(request: web.Request) -> web.Response:
        mid = request.match_info["monitor_id"]
        mon = await monitor_engine.probe_now(mid)
        return web.json_response({"ok": True, "monitor": mon})

    async def handle_monitor_pause(request: web.Request) -> web.Response:
        mid = request.match_info["monitor_id"]
        actor = _extract_monitor_actor(request)
        mon = monitor_engine.pause_monitor(mid, actor=actor)
        return web.json_response({"ok": True, "monitor": mon})

    async def handle_monitor_resume(request: web.Request) -> web.Response:
        mid = request.match_info["monitor_id"]
        actor = _extract_monitor_actor(request)
        mon = monitor_engine.resume_monitor(mid, actor=actor)
        return web.json_response({"ok": True, "monitor": mon})

    async def handle_monitor_cancel(request: web.Request) -> web.Response:
        mid = request.match_info["monitor_id"]
        actor = _extract_monitor_actor(request)
        mon = monitor_engine.cancel_monitor(mid, actor=actor)
        return web.json_response({"ok": True, "monitor": mon})

    async def handle_monitor_delete(request: web.Request) -> web.Response:
        mid = request.match_info["monitor_id"]
        actor = _extract_monitor_actor(request)
        mon = monitor_engine.delete_monitor(mid, actor=actor)
        return web.json_response({"ok": True, "monitor": mon})

    async def handle_monitors_stream(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await resp.prepare(request)
        q = monitor_engine.subscribe()
        try:
            init_payload = json.dumps(
                {"type": "monitor_snapshot", "monitors": monitor_engine.list_monitors()},
                ensure_ascii=False,
            )
            await resp.write(f"data: {init_payload}\n\n".encode("utf-8"))
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")
                    continue
                if ev is None:
                    break
                await resp.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            monitor_engine.unsubscribe(q)
        return resp

    app.router.add_get("/api/monitors", handle_monitors_list)
    app.router.add_post("/api/monitors", handle_monitors_create)
    app.router.add_get("/api/monitors/config", handle_monitors_config_get)
    app.router.add_patch("/api/monitors/config", handle_monitors_config_patch)
    app.router.add_get("/api/monitors/stream", handle_monitors_stream)
    app.router.add_get("/api/monitors/{monitor_id}", handle_monitor_get)
    app.router.add_post("/api/monitors/{monitor_id}/probe", handle_monitor_probe)
    app.router.add_post("/api/monitors/{monitor_id}/pause", handle_monitor_pause)
    app.router.add_post("/api/monitors/{monitor_id}/resume", handle_monitor_resume)
    app.router.add_post("/api/monitors/{monitor_id}/cancel", handle_monitor_cancel)
    app.router.add_delete("/api/monitors/{monitor_id}", handle_monitor_delete)

    app.router.add_get("/api/groups/{group}/blackboard", handle_group_blackboard)
    app.router.add_post("/api/groups/{group}/blackboard/refresh", handle_group_blackboard_refresh)
    app.router.add_get("/api/rooms", handle_rooms_list)
    app.router.add_post("/api/rooms", handle_rooms_create)
    app.router.add_get("/api/rooms/{room_id}", handle_room_detail)
    app.router.add_patch("/api/rooms/{room_id}", handle_room_patch)
    app.router.add_patch("/api/rooms/{room_id}/spec", handle_room_spec_patch)
    app.router.add_post("/api/rooms/{room_id}/uploads", handle_room_upload)
    app.router.add_post("/api/rooms/{room_id}/messages", handle_room_messages_post)
    app.router.add_post("/api/rooms/{room_id}/questions/answer", handle_room_question_answer)
    app.router.add_post("/api/rooms/{room_id}/questions/dismiss", handle_room_question_dismiss)
    app.router.add_post("/api/rooms/{room_id}/pause", handle_room_pause)
    app.router.add_post("/api/rooms/{room_id}/members/{member}/stop", handle_room_member_stop)
    app.router.add_post("/api/rooms/{room_id}/system-event", handle_room_system_event)
    app.router.add_post("/api/rooms/{room_id}/resume", handle_room_resume)
    app.router.add_get("/api/rooms/{room_id}/archive-preview", handle_room_archive_preview)
    app.router.add_post("/api/rooms/{room_id}/sync", handle_room_sync)
    app.router.add_post("/api/rooms/{room_id}/archive", handle_room_archive)
    app.router.add_delete("/api/rooms/{room_id}", handle_room_delete)
    app.router.add_get("/api/rooms/{room_id}/stream", handle_room_stream)

    return app
