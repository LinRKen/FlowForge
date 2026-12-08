"""aiohttp REST and SSE web server for FlowForge-agy (FFa)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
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
from flowforge.ra_bridge import (
    available_harnesses,
    get_open_tui_command,
    is_ra_enabled,
    list_models_for_harness,
    load_canonical_turns_as_ffa,
    switch_thread as ra_switch_thread,
    sync_thread as ra_sync_thread,
)
from flowforge.web.agy_info import list_conversations, list_models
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
from flowforge.web.threads import (
    compact_conversation,
    discover_slash_commands,
    load_threads_registry,
    resolve_thread_cwd,
    resolve_thread_entry,
)
from flowforge.web.traces import attach_traces_to_turns, traces_dir_for_config

STATIC_DIR = Path(__file__).resolve().parent / "static"
CONFIG_KEY: web.AppKey[FlowForgeConfig] = web.AppKey("config", FlowForgeConfig)
MANAGER_KEY: web.AppKey[RunManager] = web.AppKey("manager", RunManager)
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
    except RunConflictError as exc:
        return _json_error(409, str(exc))
    except FileExistsError as exc:
        return _json_error(409, str(exc))
    except FileNotFoundError as exc:
        return _json_error(404, str(exc))
    except (PlanError, ExecutorError, InterfaceError, ValueError) as exc:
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
    boot_id = uuid4().hex[:12]

    app = web.Application(
        middlewares=[_error_middleware, _no_cache_static_middleware],
        client_max_size=20 * 1024 * 1024,
    )
    app[CONFIG_KEY] = cfg
    app[MANAGER_KEY] = run_manager
    uploads_dir = (cfg.runs_dir.expanduser().resolve().parent / "uploads").resolve()

    def _allowed_media_roots() -> list[Path]:
        roots: list[Path] = [
            uploads_dir,
            cfg.agy_data_dir.expanduser().resolve(),
            REPOSITORY_ROOT.resolve(),
        ]
        reg = load_threads_registry(cfg.threads_file)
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

    async def _on_shutdown(application: web.Application) -> None:
        application[MANAGER_KEY].shutdown()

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

    # --- Chat Workbench & Threads API ---
    async def handle_threads_list(_request: web.Request) -> web.Response:
        reg = load_threads_registry(cfg.threads_file)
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
                "schema_version": reg.get("schema_version", 1),
                "updated_at": reg["updated_at"],
                "ra_enabled": is_ra_enabled(cfg),
                "available_harnesses": available_harnesses(cfg),
                "threads": enriched,
                "active_conversations": active_map,
                "error": reg["error"],
            }
        )

    async def handle_thread_switch(request: web.Request) -> web.Response:
        thread_name = request.match_info["name"]
        entry = resolve_thread_entry(cfg.threads_file, thread_name)
        if entry is None:
            return _json_error(404, f"未在 threads.json 中找到线程：{thread_name}")
        if not is_ra_enabled(cfg):
            raise ValueError("未启用 Ra 多 Harness 配置（缺少 harnesses.json / ra-thread）。")
        if run_manager.is_thread_active(entry):
            raise RunConflictError(f"线程 {entry['name']} 正在执行中，请等待完成或停止后再切换 Harness。")

        body = await _read_json_body(request)
        target = body.get("target")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("target 不能为空。")
        eager = bool(body.get("eager", False))

        loop = asyncio.get_running_loop()
        sw_res = await loop.run_in_executor(
            None,
            lambda: ra_switch_thread(cfg, entry["name"], target.strip(), eager=eager),
        )
        updated = resolve_thread_entry(cfg.threads_file, entry["name"]) or entry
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
        entry = resolve_thread_entry(cfg.threads_file, thread_name)
        if entry is None:
            return _json_error(404, f"未在 threads.json 中找到线程：{thread_name}")
        if not is_ra_enabled(cfg):
            raise ValueError("未启用 Ra 多 Harness 配置。")
        body = await _read_json_body(request) if request.can_read_body else {}
        from_h = body.get("from") if isinstance(body, dict) and isinstance(body.get("from"), str) else None
        loop = asyncio.get_running_loop()
        sync_res = await loop.run_in_executor(
            None,
            lambda: ra_sync_thread(cfg, entry["name"], from_harness=from_h),
        )
        updated = resolve_thread_entry(cfg.threads_file, entry["name"]) or entry
        return web.json_response({"ok": True, "thread": updated, "sync": sync_res})

    async def handle_conversation_turns(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        runtime = run_manager.get_conversation_status(conv_id)
        entry = resolve_thread_entry(cfg.threads_file, conv_id)
        tdir = traces_dir_for_config(cfg)
        if entry is not None:
            ledger_raw = entry.get("ledger_file")
            if is_ra_enabled(cfg) and not runtime.get("active") and not run_manager.is_thread_active(entry):
                loop = asyncio.get_running_loop()
                try:
                    await loop.run_in_executor(None, lambda: ra_sync_thread(cfg, entry["name"]))
                    entry = resolve_thread_entry(cfg.threads_file, entry["name"]) or entry
                    ledger_raw = entry.get("ledger_file")
                except Exception:
                    pass
            if isinstance(ledger_raw, str) and ledger_raw and Path(ledger_raw).is_file():
                items = load_canonical_turns_as_ffa(Path(ledger_raw), conv_id)
                items = attach_traces_to_turns(items, traces_dir=tdir, thread_name=entry["name"], conversation_id=conv_id)
                return web.json_response(
                    {
                        "conversation_id": conv_id,
                        "thread_name": entry["name"],
                        "active_harness": entry.get("active_harness", "agy"),
                        "source": "canonical_ledger",
                        "items": items,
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
        entry = resolve_thread_entry(cfg.threads_file, conv_id)
        req_h = request.query.get("harness")
        loop = asyncio.get_running_loop()
        info = await loop.run_in_executor(
            None,
            lambda: get_open_tui_command(cfg, entry, conversation_id=conv_id, harness=req_h),
        )
        return web.json_response({"conversation_id": conv_id, **info})

    async def handle_conversation_slash_commands(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        raw_cwd = request.query.get("cwd")
        if raw_cwd and raw_cwd.strip():
            cwd_path: Path | None = Path(raw_cwd.strip()).expanduser()
        else:
            cwd_path = resolve_thread_cwd(cfg.threads_file, conv_id)
        items = discover_slash_commands(cwd_path)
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
        entry = resolve_thread_entry(cfg.threads_file, conv_id)
        raw_cwd = body.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cwd_path = Path(raw_cwd.strip())
        elif raw_cwd is None:
            resolved = Path(entry["cwd"]).expanduser() if entry else resolve_thread_cwd(cfg.threads_file, conv_id)
            if resolved is None:
                raise ValueError("未在 threads.json 中找到该会话，请显式传入 cwd。")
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
        entry = resolve_thread_entry(cfg.threads_file, conv_id)
        if entry is not None and str(entry.get("active_harness") or "agy") != "agy":
            raise ValueError(f"当前引擎为 {entry.get('active_harness')}，仅 agy 支持原生 /compact 压缩。")
        if run_manager.is_conversation_active(conv_id):
            raise RunConflictError(f"会话 {conv_id} 正在执行中，请等待完成或停止后再压缩。")
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, lambda: compact_conversation(cfg, conv_id))
        return web.json_response(result)

    async def handle_conversation_upload(request: web.Request) -> web.Response:
        conv_id = validate_conversation_id(request.match_info["conv_id"])
        reader = await request.multipart()
        file_part = None
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "file":
                file_part = part
                break
        if file_part is None:
            raise ValueError("缺少 file 上传字段。")

        orig_name = Path(file_part.filename or "image.png").name
        ext = Path(orig_name).suffix.lower()
        ctype = (file_part.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if not ext and ctype in _MIME_TO_EXT:
            ext = _MIME_TO_EXT[ctype]
        if ext not in ALLOWED_IMAGE_EXTS:
            raise ValueError("仅支持上传 png / jpg / jpeg / gif / webp / bmp 格式图片。")

        chunks: list[bytes] = []
        total_size = 0
        while True:
            chunk = await file_part.read_chunk(size=65536)
            if not chunk:
                break
            total_size += len(chunk)
            if total_size > MAX_UPLOAD_IMAGE_BYTES:
                return _json_error(413, f"单张图片不能超过 {MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)} MB。")
            chunks.append(chunk)
        if total_size == 0:
            raise ValueError("上传的图片内容为空。")

        safe_stem = _SAFE_FILENAME_RE.sub("_", Path(orig_name).stem).strip("._-") or "image"
        stamp = datetime.now(cfg.timezone).strftime("%Y%m%d-%H%M%S")
        dest_dir = uploads_dir / conv_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = (dest_dir / f"{stamp}-{uuid4().hex[:8]}-{safe_stem[:48]}{ext}").resolve()
        dest_path.write_bytes(b"".join(chunks))

        guessed_mime = ctype or mimetypes.guess_type(str(dest_path))[0] or "application/octet-stream"
        return web.json_response(
            {
                "path": str(dest_path),
                "url": f"/api/media?path={quote(str(dest_path), safe='')}",
                "name": orig_name,
                "size": total_size,
                "mime": guessed_mime,
            }
        )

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

    app.router.add_get("/", handle_index)
    app.router.add_static("/static", STATIC_DIR, show_index=False)

    app.router.add_get("/api/meta", handle_meta)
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
    app.router.add_post("/api/threads/{name}/switch", handle_thread_switch)
    app.router.add_post("/api/threads/{name}/sync", handle_thread_sync)
    app.router.add_get("/api/media", handle_media_get)
    app.router.add_get("/api/conversations/{conv_id}/turns", handle_conversation_turns)
    app.router.add_get("/api/conversations/{conv_id}/tui-cmd", handle_conversation_tui_cmd)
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

    return app
