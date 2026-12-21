"""Connect Build projects to the conversation ledger of this instance."""

import json
from pathlib import Path
from typing import Any

from flowforge.build.sandbox import SandboxPolicy, build_sandbox_runner_hooks
from flowforge.build.vault import BuildProjectConfig, list_build_projects
from flowforge.config import FlowForgeConfig
from flowforge.errors import RunConflictError
from flowforge.ledger.ledger import CanonicalLedger, thread_flock
from flowforge.runners.base import get_profile_cfg
from flowforge.web.chats import create_chat_thread, load_chats_registry


def build_vault_root_for_config(cfg: FlowForgeConfig) -> Path:
    return cfg.runs_dir.expanduser().resolve().parent / "build_vault"


def project_threads(cfg: FlowForgeConfig, project_id: str) -> dict[str | None, dict[str, Any]]:
    return {
        t["build"].get("worktree_id"): t
        for t in load_chats_registry(cfg)
        if t.get("build") and t["build"]["project_id"] == project_id
    }


def ensure_build_thread(
    cfg: FlowForgeConfig,
    project: BuildProjectConfig,
    *,
    worktree: dict[str, Any] | None = None,
    title: str | None = None,
    harness: str | None = None,
) -> dict[str, Any]:
    wt_id = worktree["id"] if worktree else None
    threads = project_threads(cfg, project.project_id)
    if wt_id in threads:
        return threads[wt_id]
    cwd = worktree["path"] if worktree else project.local_repo or project.vault_dir
    return create_chat_thread(
        cfg, title=title or (worktree["branch"] if worktree else "项目主线"),
        harness=harness, cwd=cwd,
        build={"project_id": project.project_id, "project_name": project.name, "worktree_id": wt_id},
    )


def worktree_records(cfg: FlowForgeConfig) -> dict[str, dict[str, Any]]:
    path = cfg.runs_dir.expanduser().resolve().parent / "worktrees_meta" / "worktrees.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def record_merged_task(cfg: FlowForgeConfig, project: BuildProjectConfig, worktree: dict[str, Any]) -> None:
    parent = project_threads(cfg, project.project_id).get(None)
    if not parent:
        return
    path = Path(parent["ledger_file"])
    with thread_flock(path.parent / ".locks", parent["name"]):
        CanonicalLedger(path).append_turns("build", [{
            "turn_id": f"build-merge-{worktree['id']}",
            "user_text": "[Build] 功能任务已合并",
            "assistant_text": (
                f"功能分支 \u0060{worktree['branch']}\u0060 已合入 \u0060{worktree['base_branch']}\u0060"
                f"（\u0060{worktree['merged_sha'][:12]}\u0060）。任务对话保留在项目线程中。"
            ),
        }])


def build_turn_options(cfg: FlowForgeConfig, entry: dict[str, Any], harness: str) -> dict[str, Any]:
    linked = entry["build"]
    project = next((p for p in list_build_projects(build_vault_root_for_config(cfg))
                    if p.project_id == linked["project_id"]), None)
    if not project:
        raise RunConflictError("Build 项目配置已不可用。")
    records = worktree_records(cfg)
    wt_id = linked.get("worktree_id")
    wt = records.get(wt_id) if wt_id else None
    if wt_id and (not wt or wt["project_id"] != project.project_id or wt["status"] != "active"
                  or not Path(wt["path"]).is_dir()):
        raise RunConflictError("此任务已结束或工作树不可用；仍可查看历史，请从项目主线继续。")
    cwd = Path(wt["path"] if wt else project.local_repo or project.vault_dir).resolve()
    tier = project.sandbox_tier if wt or project.sandbox_tier == "strict" else "workspace"
    profile = get_profile_cfg(cfg, harness)
    driver = str(profile.get("driver") or harness).lower()
    if tier != "host" and driver not in {"agy", "codex", "claude", "claude_code"}:
        raise ValueError("这个引擎尚不支持 Build 沙盒，请切换到 AGY、Codex 或 Claude。")
    hooks = build_sandbox_runner_hooks(SandboxPolicy(
        tier=tier, cwd=cwd, harness=harness if harness in {"deepseek-cc", "deepseek-codex"} else driver,
        writable_workspace=bool(wt),
        extra_writable_roots=project.extra_writable_roots if wt else [],
    ))
    if tier != "host" and not hooks["command_wrapper"]:
        raise RunConflictError("Build 沙盒不可用，无法开始项目对话。")
    instructions = f"Build 项目：{project.name}\n项目档案：{project.vault_dir}\n"
    if wt:
        instructions += f"本任务只在功能工作树 {wt['branch']} 内修改代码。合并由 Build 运行批准检查后执行。"
        parent = project_threads(cfg, project.project_id).get(None)
        if parent:
            instructions += f"\n需要项目背景时可查看项目主线记录：{parent['ledger_file']}"
    else:
        instructions += "这是长期项目主线，用于讨论、查看代码和管理项目。修改代码时从 Build 创建功能任务。"
        merged = sorted(
            (row for row in records.values() if row["project_id"] == project.project_id and row["status"] == "merged"),
            key=lambda row: row.get("merged_at", ""), reverse=True,
        )[:5]
        if merged:
            instructions += "\n近期已合并任务：\n" + "\n".join(f"- {row['branch']}: {row['merged_sha']}" for row in merged)
    rules = Path(project.vault_dir) / "AGENTS.md"
    if rules.is_file():
        instructions += "\n\n" + rules.read_text(encoding="utf-8")
    return {"cwd": cwd, "command_wrapper": hooks["command_wrapper"], "no_server": hooks["no_server"],
            "extra_instructions": instructions}
