"""B2-B5 Automated Git Worktree Manager (`ffa-worktree`) with verification gates & pre-merge backups."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flowforge.ledger.adapters.codex import ensure_codex_trusted_root

from .vault import BuildProjectConfig
from .verify import VerificationTracker, format_verification_feedback, run_verification_gate


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(raw: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw or "").strip().lower()).strip("-.")
    return s[:40] or "task"


def _git(repo: Path, *args: str, check: bool = True, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"git {' '.join(args)} 失败 (rc={res.returncode}): {detail}")
    return res


class WorktreeManager:
    """Manages local (and optional remote) Git worktrees for Build projects with B3/B4/B5 guardrails."""

    def __init__(
        self,
        *,
        worktrees_root: Path | None = None,
        state_dir: Path | None = None,
        codex_home: Path | None = None,
    ) -> None:
        self.worktrees_root = Path(
            worktrees_root or (Path.home() / ".flowforge" / "worktrees")
        ).expanduser().resolve()
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        self.state_dir = Path(state_dir or (self.worktrees_root / ".meta")).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.registry_file = self.state_dir / "worktrees.json"
        self.verify_tracker = VerificationTracker(self.state_dir / "verify_circuit.json")
        self.codex_home = Path(codex_home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser().resolve()

    def _load_registry(self) -> dict[str, dict[str, Any]]:
        if not self.registry_file.is_file():
            return {}
        try:
            raw = json.loads(self.registry_file.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_registry(self, data: dict[str, dict[str, Any]]) -> None:
        tmp = self.registry_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.registry_file)

    def list_worktrees(self, project_id: str | None = None) -> list[dict[str, Any]]:
        reg = self._load_registry()
        items: list[dict[str, Any]] = []
        for wt in reg.values():
            if project_id and wt.get("project_id") != project_id:
                continue
            exists = Path(str(wt.get("path") or "")).is_dir() if wt.get("location") == "local" else True
            items.append({**wt, "exists": exists})
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items

    def create_worktree(
        self,
        project: BuildProjectConfig,
        *,
        task_slug: str,
        base_ref: str = "HEAD",
        copy_dirty_draft: bool = False,
        parent_conv_id: str | None = None,
    ) -> dict[str, Any]:
        """B3: Create an isolated Git worktree (enforcing max_worktrees=3 default + Codex auto-trust)."""
        active_for_proj = [
            w for w in self.list_worktrees(project.project_id) if w.get("status") == "active" and w.get("exists")
        ]
        if len(active_for_proj) >= project.max_worktrees:
            raise ValueError(
                f"项目 {project.name} 已达到活跃 worktree 上限（{project.max_worktrees} 个），"
                "请先合并或丢弃旧的 worktree。"
            )

        if not project.local_repo or not Path(project.local_repo).is_dir():
            raise ValueError(f"项目 {project.name} 未配置有效的本地 Git 仓库路径。")
        repo = Path(project.local_repo).expanduser().resolve()

        wt_id = f"wt-{_slug(task_slug)}-{uuid.uuid4().hex[:6]}"
        branch = f"wt/{_slug(task_slug)}-{wt_id[-6:]}"
        wt_path = self.worktrees_root / project.project_id / wt_id
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        base_sha = _git(repo, "rev-parse", base_ref).stdout.strip()
        target_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        _git(repo, "worktree", "add", "-b", branch, str(wt_path), base_sha)

        draft_applied = False
        if copy_dirty_draft:
            diff_res = _git(repo, "diff", "HEAD", check=False)
            if diff_res.returncode == 0 and diff_res.stdout.strip():
                apply_proc = subprocess.run(
                    ["git", "-C", str(wt_path), "apply", "--whitespace=nowarn", "-"],
                    input=diff_res.stdout,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                draft_applied = apply_proc.returncode == 0

        # Guardrail #2: auto-trust ~/.flowforge/worktrees in ~/.codex/config.toml
        ensure_codex_trusted_root(self.codex_home, self.worktrees_root)

        rec = {
            "id": wt_id,
            "project_id": project.project_id,
            "project_name": project.name,
            "location": "local",
            "repo_path": str(repo),
            "path": str(wt_path),
            "branch": branch,
            "base_branch": target_branch,
            "base_sha": base_sha,
            "parent_conv_id": parent_conv_id or "",
            "draft_applied": draft_applied,
            "status": "active",
            "created_at": _now_iso(),
            "backup_ref": None,
            "merged_sha": None,
        }
        reg = self._load_registry()
        reg[wt_id] = rec
        self._save_registry(reg)
        return rec

    def merge_worktree(
        self,
        project: BuildProjectConfig,
        wt_id: str,
        *,
        run_verify: bool = True,
        target_branch: str | None = None,
        squash: bool = False,
        commit_message: str | None = None,
        active_monitors: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """B4 + B5: Run verification gate -> record pre-merge backup ref -> merge -> auto-clean worktree."""
        reg = self._load_registry()
        rec = reg.get(wt_id)
        if not rec or rec.get("project_id") != project.project_id:
            raise FileNotFoundError(f"未找到 worktree：{wt_id}")
        wt_path = Path(rec["path"])
        repo = Path(rec["repo_path"])
        if not wt_path.is_dir():
            raise FileNotFoundError(f"worktree 目录已不存在：{wt_path}")

        # Ensure any uncommitted worktree changes are committed before merge
        st = _git(wt_path, "status", "--porcelain").stdout.strip()
        if st:
            _git(wt_path, "add", "-A")
            _git(wt_path, "commit", "-m", commit_message or f"chore(worktree): snapshot {wt_id}")

        # B5: Deterministic verification gate + 3-strike circuit breaker
        verify_info: dict[str, Any] | None = None
        if run_verify and project.verify_commands:
            raw_gate = run_verification_gate(project.verify_commands, cwd=wt_path)
            evaluated = self.verify_tracker.record_and_evaluate(wt_id, raw_gate)
            verify_info = {
                **evaluated.as_dict(),
                "feedback_markdown": format_verification_feedback(evaluated),
            }
            if not evaluated.passed:
                return {
                    "ok": False,
                    "blocked_by": "verification_gate",
                    "circuit_open": evaluated.circuit_open,
                    "verification": verify_info,
                    "worktree": rec,
                }

        tgt = (target_branch or rec.get("base_branch") or "main").strip()
        cur_main_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if cur_main_branch != tgt:
            _git(repo, "checkout", tgt)

        # B4: Create automatic pre-merge backup ref for one-click undo
        pre_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        backup_ref = f"refs/flowforge/pre-merge/{wt_id}"
        _git(repo, "update-ref", backup_ref, pre_sha)

        wt_branch = rec["branch"]
        wt_head = _git(wt_path, "rev-parse", "HEAD").stdout.strip()
        diff_stat = _git(repo, "diff", "--stat", f"{pre_sha}..{wt_head}", check=False).stdout.strip()

        if squash:
            _git(repo, "merge", "--squash", wt_branch)
            _git(repo, "commit", "-m", commit_message or f"feat(worktree): merge {wt_id}")
        else:
            _git(repo, "merge", "--no-ff", wt_branch, "-m", commit_message or f"Merge worktree {wt_branch}")

        merged_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

        # Auto-cleanup worktree and branch after clean merge
        _git(repo, "worktree", "remove", "--force", str(wt_path), check=False)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
        _git(repo, "branch", "-D", wt_branch, check=False)

        rec["status"] = "merged"
        rec["backup_ref"] = backup_ref
        rec["pre_merge_sha"] = pre_sha
        rec["merged_sha"] = merged_sha
        rec["merged_at"] = _now_iso()
        reg[wt_id] = rec
        self._save_registry(reg)

        affected_monitors = [
            m for m in (active_monitors or [])
            if wt_id in str(m.get("target") or "") or str(wt_path) in str(m.get("command") or "")
        ]
        summary_md = (
            f"Worktree `{wt_id}`（分支 `{wt_branch}`）已通过验收门禁并合并至 `{tgt}`（`{merged_sha[:8]}`）。\n"
            f"一键撤销备份引用：`{backup_ref}`（原 HEAD `{pre_sha[:8]}`）。\n"
            + (f"\n变更统计：\n```text\n{diff_stat}\n```" if diff_stat else "")
        )
        return {
            "ok": True,
            "worktree": rec,
            "backup_ref": backup_ref,
            "pre_merge_sha": pre_sha,
            "merged_sha": merged_sha,
            "diff_stat": diff_stat,
            "verification": verify_info,
            "summary_markdown": summary_md,
            "affected_monitors": affected_monitors,
        }

    def discard_worktree(
        self,
        project: BuildProjectConfig,
        wt_id: str,
        *,
        active_monitors: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        reg = self._load_registry()
        rec = reg.get(wt_id)
        if not rec or rec.get("project_id") != project.project_id:
            raise FileNotFoundError(f"未找到 worktree：{wt_id}")
        wt_path = Path(rec["path"])
        repo = Path(rec["repo_path"])
        _git(repo, "worktree", "remove", "--force", str(wt_path), check=False)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
        _git(repo, "branch", "-D", rec["branch"], check=False)
        rec["status"] = "discarded"
        rec["discarded_at"] = _now_iso()
        reg[wt_id] = rec
        self._save_registry(reg)

        affected_monitors = [
            m for m in (active_monitors or [])
            if wt_id in str(m.get("target") or "") or str(wt_path) in str(m.get("command") or "")
        ]
        return {
            "ok": True,
            "worktree": rec,
            "affected_monitors": affected_monitors,
            "monitor_warning": (
                f"检测到 {len(affected_monitors)} 个关联监控仍在运行，建议迁移或取消。"
                if affected_monitors
                else None
            ),
        }

    def undo_merge(self, project: BuildProjectConfig, backup_ref: str) -> dict[str, Any]:
        """One-click undo of a worktree merge using refs/flowforge/pre-merge/<id>."""
        if not backup_ref.startswith("refs/flowforge/pre-merge/"):
            raise ValueError("仅允许使用 refs/flowforge/pre-merge/* 备份引用执行撤销。")
        repo = Path(project.local_repo).expanduser().resolve()
        target_sha = _git(repo, "rev-parse", backup_ref).stdout.strip()
        _git(repo, "reset", "--hard", target_sha)
        return {"ok": True, "restored_sha": target_sha, "backup_ref": backup_ref}
