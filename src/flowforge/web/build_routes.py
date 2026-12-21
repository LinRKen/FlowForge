"""Modular aiohttp routes for FlowForge Build (Vault, Sandbox, Worktrees, Push Policy, BG Processes)."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable, ContextManager

from aiohttp import web

from flowforge.build.bg_manager import BackgroundProcessManager
from flowforge.build.git_graph import build_git_graph, compute_commit_diff, execute_git_action
from flowforge.build.sandbox import is_bwrap_available
from flowforge.build.vault import (
    BuildProjectConfig,
    add_extra_writable_root,
    bootstrap_project_zero_token,
    build_project_id,
    check_workspace_health,
    list_build_projects,
    save_build_project,
    set_lock_level,
)
from flowforge.build.workflows import evaluate_push_policy, list_workflow_presets
from flowforge.build.worktree import WorktreeManager
from flowforge.config import REPOSITORY_ROOT, FlowForgeConfig
from flowforge.web.build_threads import build_vault_root_for_config, ensure_build_thread, project_threads, record_merged_task
from flowforge.web.terminal import handle_terminal_ws


def register_build_routes(
    app: web.Application,
    cfg: FlowForgeConfig,
    *,
    read_json_body: Callable[[web.Request], Any],
    get_active_monitors: Callable[[], list[dict[str, Any]]] | None = None,
    reserve_task: Callable[[dict[str, Any]], ContextManager[None]] | None = None,
) -> dict[str, Any]:
    runtime_root = cfg.runs_dir.expanduser().resolve().parent
    vault_root = build_vault_root_for_config(cfg)
    wt_mgr = WorktreeManager(
        worktrees_root=runtime_root / "worktrees",
        state_dir=runtime_root / "worktrees_meta",
    )
    bg_mgr = BackgroundProcessManager(runtime_root / "bg_state")
    worktree_lock = asyncio.Lock()
    def reserve_task_thread(proj: BuildProjectConfig, wt_id: str) -> ContextManager[None]:
        thread = project_threads(cfg, proj.project_id).get(wt_id)
        return reserve_task(thread) if thread and reserve_task else nullcontext()

    def _find_project(project_id: str) -> BuildProjectConfig:
        for p in list_build_projects(vault_root):
            if p.project_id == project_id or p.name == project_id:
                return p
        raise FileNotFoundError(f"找不到 Build 项目：{project_id}")

    async def handle_build_workflows(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "presets": list_workflow_presets(),
                "bwrap_available": is_bwrap_available(),
                "bwrap_pid_ns": is_bwrap_available(check_pid_ns=True),
            }
        )

    async def handle_build_projects_list(_request: web.Request) -> web.Response:
        items = [p.as_dict() for p in list_build_projects(vault_root)]
        return web.json_response({"vault_root": str(vault_root), "items": items})

    async def handle_build_project_bootstrap(request: web.Request) -> web.Response:
        body = await read_json_body(request)
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("项目名称 name 不能为空。")
        # Preserve the checkout that existing project conversations refer to.
        requested_group = str(body.get("group") or "default").strip()
        if any(p.project_id == build_project_id(name, requested_group) for p in list_build_projects(vault_root)):
            raise ValueError("此 Build 项目已存在，请从项目列表打开。")
        res = bootstrap_project_zero_token(
            vault_root=vault_root,
            name=name,
            group=requested_group,
            local_repo=body.get("local_repo") or None,
            remote_host=body.get("remote_host") or None,
            remote_cwd=body.get("remote_cwd") or None,
            remote_worktree_root=body.get("remote_worktree_root") or None,
            git_workflow=str(body.get("git_workflow") or "github-flow"),
            push_policy=str(body.get("push_policy") or "feature_auto"),
            sandbox_tier=str(body.get("sandbox_tier") or "workspace"),
            verify_commands=body.get("verify_commands") if isinstance(body.get("verify_commands"), list) else None,
        )
        async with worktree_lock:
            res["thread"] = ensure_build_thread(cfg, BuildProjectConfig.from_dict(res["project"]))
        return web.json_response(res, status=201)

    async def handle_build_main_thread(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        async with worktree_lock:
            return web.json_response({"thread": ensure_build_thread(cfg, proj)})

    async def handle_build_project_detail(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        threads = project_threads(cfg, proj.project_id)
        return web.json_response(
            {
                "project": proj.as_dict(),
                "health": check_workspace_health(proj),
                "thread": threads.get(None),
                "worktrees": [{**wt, "thread": threads.get(wt["id"])} for wt in wt_mgr.list_worktrees(proj.project_id)],
            }
        )

    async def handle_build_project_patch(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        body = await read_json_body(request)
        if "local_repo" in body and body["local_repo"] != proj.local_repo and project_threads(cfg, proj.project_id):
            raise ValueError("项目已有对话，不能更改绑定的本地仓库。请为另一个仓库创建项目。")
        merged = {**proj.as_dict()}
        for field_name in (
            "mode",
            "local_repo",
            "remote_host",
            "remote_cwd",
            "remote_worktree_root",
            "git_workflow",
            "push_policy",
            "sandbox_tier",
            "extra_writable_roots",
            "verify_commands",
            "max_worktrees",
        ):
            if field_name in body:
                merged[field_name] = body[field_name]
        saved = save_build_project(BuildProjectConfig.from_dict(merged))
        return web.json_response({"ok": True, "project": saved.as_dict()})

    async def handle_build_add_writable_root(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        body = await read_json_body(request)
        raw_path = str(body.get("path") or "").strip()
        if not raw_path:
            raise ValueError("path 不能为空。")
        saved = add_extra_writable_root(Path(proj.vault_dir), raw_path)
        return web.json_response({"ok": True, "project": saved.as_dict()})

    async def handle_build_locks_toggle(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        body = await read_json_body(request)
        enabled = bool(body.get("enabled"))
        res = set_lock_level(Path(proj.vault_dir), enabled=enabled)
        return web.json_response({"ok": True, **res})

    async def handle_build_push_check(request: web.Request) -> web.Response:
        body = await read_json_body(request)
        project_id = str(body.get('project_id') or '').strip()
        proj = _find_project(project_id) if project_id else None
        decision = evaluate_push_policy(
            git_workflow=proj.git_workflow if proj else None,
            branch=body.get("branch"),
            raw_command=body.get("command"),
            push_policy=str(body.get("push_policy") or "feature_auto"),
            allow_dangerous_override=bool(body.get("allow_dangerous_override", False)),
        )
        return web.json_response(decision.as_dict())

    async def handle_worktrees_list(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        return web.json_response({"project_id": proj.project_id, "items": wt_mgr.list_worktrees(proj.project_id)})

    async def handle_worktrees_create(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        body = await read_json_body(request)
        task_slug = str(body.get("task") or body.get("task_slug") or "").strip()
        if not task_slug:
            raise ValueError("task 不能为空。")
        async with worktree_lock:
            main = ensure_build_thread(cfg, proj)
            rec = wt_mgr.create_worktree(
                proj,
                task_slug=task_slug,
                base_ref=str(body.get("base_ref") or "HEAD"),
                copy_dirty_draft=bool(body.get("copy_dirty_draft", False)),
                parent_conv_id=main["name"],
            )
            try:
                thread = ensure_build_thread(cfg, proj, worktree=rec, title=task_slug, harness=main["active_harness"])
            except Exception:
                wt_mgr.discard_worktree(proj, rec["id"])
                raise
        return web.json_response({"ok": True, "worktree": rec, "thread": thread}, status=201)

    async def handle_worktree_thread(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        wt_id = request.match_info["wt_id"]
        async with worktree_lock:
            threads = project_threads(cfg, proj.project_id)
            if wt_id in threads:
                return web.json_response({"thread": threads[wt_id]})
            rec = next((w for w in wt_mgr.list_worktrees(proj.project_id) if w["id"] == wt_id), None)
            if not rec or rec["status"] != "active" or not rec["exists"]:
                raise FileNotFoundError("找不到可绑定的活跃任务。")
            main = ensure_build_thread(cfg, proj)
            return web.json_response({"thread": ensure_build_thread(cfg, proj, worktree=rec, harness=main["active_harness"])})

    async def handle_worktree_merge(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        wt_id = request.match_info["wt_id"]
        body = await read_json_body(request)
        monitors = get_active_monitors() if get_active_monitors else []
        checks = body.get("selected_checks")
        async with worktree_lock:
            with reserve_task_thread(proj, wt_id):
                merge = asyncio.create_task(asyncio.to_thread(
                    wt_mgr.merge_worktree, proj, wt_id,
                    run_verify=bool(body.get("run_verify", True)),
                    target_branch=body.get("target_branch"),
                    squash=bool(body.get("squash", False)),
                    selected_checks=checks if isinstance(checks, list) else None,
                    commit_message=body.get("commit_message"),
                    active_monitors=monitors,
                ))
                try:
                    res = await asyncio.shield(merge)
                except asyncio.CancelledError:
                    await merge
                    raise
            if res.get("ok") and res["worktree"].get("status") == "merged":
                try:
                    record_merged_task(cfg, proj, res["worktree"])
                except (RuntimeError, OSError) as exc:
                    res["thread_warning"] = f"代码已合并，项目主线结果记录暂未写入：{exc}"
        return web.json_response(res, status=200 if res.get("ok") else 409)

    async def handle_worktree_discard(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        wt_id = request.match_info["wt_id"]
        monitors = get_active_monitors() if get_active_monitors else []
        async with worktree_lock:
            with reserve_task_thread(proj, wt_id):
                res = wt_mgr.discard_worktree(proj, wt_id, active_monitors=monitors)
        return web.json_response(res)

    async def handle_worktree_undo_merge(request: web.Request) -> web.Response:
        proj = _find_project(request.match_info["project_id"])
        body = await read_json_body(request)
        backup_ref = str(body.get("backup_ref") or "").strip()
        res = wt_mgr.undo_merge(proj, backup_ref)
        return web.json_response(res)

    # S2 Managed Background Processes
    async def handle_bg_list(request: web.Request) -> web.Response:
        pid = request.query.get("project_id") or None
        return web.json_response({"items": bg_mgr.list_processes(project_id=pid)})

    async def handle_bg_start(request: web.Request) -> web.Response:
        body = await read_json_body(request)
        rec = bg_mgr.start(
            name=str(body.get("name") or "service"),
            command=str(body.get("command") or ""),
            cwd=str(body.get("cwd") or ""),
            project_id=body.get("project_id"),
        )
        return web.json_response({"ok": True, "process": rec}, status=201)

    async def handle_bg_logs(request: web.Request) -> web.Response:
        proc_id = request.match_info["proc_id"]
        tail = int(request.query.get("tail", "120"))
        return web.json_response({"id": proc_id, "logs": bg_mgr.read_logs(proc_id, tail_lines=tail)})

    async def handle_bg_stop(request: web.Request) -> web.Response:
        proc_id = request.match_info["proc_id"]
        return web.json_response({"ok": True, "process": bg_mgr.stop(proc_id)})

    # Stage 4: Classic Git Graph & arbitrary 2-commit diff
    def _resolve_repo_for_git(request_or_body: Any, *, query_dict: Any = None) -> tuple[Path, str, str | None]:
        q = query_dict if query_dict is not None else request_or_body
        pid = str(q.get("project_id") or "").strip()
        raw_repo = str(q.get("repo") or "").strip()
        push_policy = "feature_auto"
        workflow = None
        if pid:
            proj = _find_project(pid)
            push_policy = proj.push_policy
            workflow = proj.git_workflow
            if proj.local_repo:
                return Path(proj.local_repo), push_policy, workflow
        if raw_repo:
            return Path(raw_repo), push_policy, workflow
        return REPOSITORY_ROOT, push_policy, workflow

    async def handle_git_graph(request: web.Request) -> web.Response:
        repo_p, _, _ = _resolve_repo_for_git(request.query)
        mode = str(request.query.get("mode") or "classic")
        limit = int(request.query.get("limit") or 80)
        return web.json_response(build_git_graph(repo_p, limit=limit, mode=mode))

    async def handle_git_diff(request: web.Request) -> web.Response:
        repo_p, _, _ = _resolve_repo_for_git(request.query)
        to_ref = str(request.query.get("to") or request.query.get("to_ref") or "HEAD").strip()
        from_ref = str(request.query.get("from") or request.query.get("from_ref") or "").strip() or None
        return web.json_response(compute_commit_diff(repo_p, to_ref=to_ref, from_ref=from_ref))

    async def handle_git_action(request: web.Request) -> web.Response:
        body = await read_json_body(request)
        repo_p, proj_policy, workflow = _resolve_repo_for_git(body)
        res = execute_git_action(
            repo_p,
            git_workflow=workflow,
            action=str(body.get("action") or ""),
            branch=body.get("branch"),
            message=body.get("message"),
            push_policy=str(body.get("push_policy") or proj_policy),
            force=bool(body.get("force", False)),
            allow_dangerous_override=bool(body.get("allow_dangerous_override", False)),
            backup_ref=body.get("backup_ref"),
        )
        return web.json_response(res, status=200 if res.get("ok") else 409)

    async def handle_terminal_ws_route(request: web.Request) -> web.WebSocketResponse:
        return await handle_terminal_ws(request, default_cwd=REPOSITORY_ROOT)

    app.router.add_get("/api/git/graph", handle_git_graph)
    app.router.add_get("/api/git/diff", handle_git_diff)
    app.router.add_post("/api/git/action", handle_git_action)
    app.router.add_get("/api/terminal/ws", handle_terminal_ws_route)

    app.router.add_get("/api/build/workflows", handle_build_workflows)
    app.router.add_post("/api/build/push-check", handle_build_push_check)
    app.router.add_get("/api/build/projects", handle_build_projects_list)
    app.router.add_post("/api/build/projects/bootstrap", handle_build_project_bootstrap)
    app.router.add_get("/api/build/projects/{project_id}", handle_build_project_detail)
    app.router.add_post("/api/build/projects/{project_id}/thread", handle_build_main_thread)
    app.router.add_patch("/api/build/projects/{project_id}", handle_build_project_patch)
    app.router.add_post("/api/build/projects/{project_id}/writable-roots", handle_build_add_writable_root)
    app.router.add_post("/api/build/projects/{project_id}/locks", handle_build_locks_toggle)
    app.router.add_get("/api/build/projects/{project_id}/worktrees", handle_worktrees_list)
    app.router.add_post("/api/build/projects/{project_id}/worktrees", handle_worktrees_create)
    app.router.add_post("/api/build/projects/{project_id}/worktrees/{wt_id}/thread", handle_worktree_thread)
    app.router.add_post("/api/build/projects/{project_id}/worktrees/{wt_id}/merge", handle_worktree_merge)
    app.router.add_post("/api/build/projects/{project_id}/worktrees/{wt_id}/discard", handle_worktree_discard)
    app.router.add_post("/api/build/projects/{project_id}/worktrees/undo-merge", handle_worktree_undo_merge)

    app.router.add_get("/api/bg-processes", handle_bg_list)
    app.router.add_post("/api/bg-processes", handle_bg_start)
    app.router.add_get("/api/bg-processes/{proc_id}/logs", handle_bg_logs)
    app.router.add_post("/api/bg-processes/{proc_id}/stop", handle_bg_stop)

    return {"vault_root": vault_root, "worktree_manager": wt_mgr, "bg_manager": bg_mgr}
