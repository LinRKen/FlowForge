"""B2-B5 Automated Git Worktree Manager (`ffa-worktree`) with verification gates & pre-merge backups."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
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

        git_flow = project.git_workflow == "git-flow"
        if git_flow:
            if base_ref not in {"HEAD", "develop"} or copy_dirty_draft:
                raise ValueError("Git Flow Worktree 必须从已提交的 develop 创建。")
            base_ref = "refs/heads/develop"

        wt_id = f"wt-{_slug(task_slug)}-{uuid.uuid4().hex[:6]}"
        branch = f"wt/{_slug(task_slug)}-{wt_id[-6:]}"
        if git_flow:
            branch = f"feature/{_slug(task_slug)}-{wt_id[-6:]}"
        wt_path = self.worktrees_root / project.project_id / wt_id
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        base_sha = _git(repo, "rev-parse", base_ref).stdout.strip()
        target_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if git_flow:
            target_branch = "develop"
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
        selected_checks: list[str] | None = None,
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
        git_flow = project.git_workflow == "git-flow"
        if git_flow:
            if not project.local_repo or repo != Path(project.local_repo).expanduser().resolve():
                raise ValueError('工作树与 Build 项目的 develop 仓库不匹配。')
            if not rec['branch'].startswith('feature/') or rec.get('base_branch') != 'develop':
                raise ValueError('请使用从 develop 创建的 Git Flow 功能工作树。')
            if not run_verify or squash or target_branch not in {None, "develop"}:
                raise ValueError("Git Flow 只允许验证后的非快进合并到 develop。")
            if rec.get("status") == "merged" and rec.get("push_error"):
                push = self._push_develop(repo, rec["merged_sha"])
                rec["push_error"] = push["error"]
                self._save_registry(reg)
                return {"ok": True, "merged_sha": rec["merged_sha"], "push": push, "worktree": rec}
            if rec.get('status') != 'active':
                raise ValueError('只有活跃功能工作树可以合并。')
            if not selected_checks or not all(isinstance(c, str) and c in project.verify_commands for c in selected_checks):
                return {"ok": False, "blocked_by": "approved_checks_required", "worktree": rec}
            selected_checks = list(dict.fromkeys(selected_checks))
        if not wt_path.is_dir():
            raise FileNotFoundError(f"worktree 目录已不存在：{wt_path}")

        if git_flow and _git(wt_path, 'branch', '--show-current').stdout.strip() != rec['branch']:
            raise ValueError('工作树已切换分支，请恢复原功能分支后再合并。')

        # Ensure any uncommitted worktree changes are committed before merge
        st = _git(wt_path, "status", "--porcelain").stdout.strip()
        if st:
            _git(wt_path, "add", "-A")
            _git(wt_path, "commit", "-m", commit_message or f"chore(worktree): snapshot {wt_id}")

        if git_flow:
            return self._merge_develop(repo, wt_path, reg, rec, selected_checks, commit_message)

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

    @staticmethod
    @contextmanager
    def _candidate_worktree(repo: Path, sha: str):
        with tempfile.TemporaryDirectory(prefix="flowforge-merge-") as tmp:
            path = Path(tmp) / "candidate"
            _git(repo, "worktree", "add", "--detach", str(path), sha)
            try:
                yield path
            finally:
                _git(repo, "worktree", "remove", "--force", str(path))

    @staticmethod
    def _push_develop(repo: Path, sha: str) -> dict[str, Any]:
        if _git(repo, "rev-parse", "refs/heads/develop").stdout.strip() != sha:
            return {"ok": False, "error": "develop 已变更，不再推送这次合并。"}
        try:
            env = dict(os.environ, FLOWFORGE_VERIFIED_DEVELOP=sha, GIT_TERMINAL_PROMPT="0")
            result = subprocess.run(
                ["git", "-C", str(repo), "-c", "push.followTags=false", "push", "origin", f"{sha}:refs/heads/develop"],
                env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": result.returncode == 0, "error": (result.stderr.strip() or "推送失败") if result.returncode else None}

    def _merge_develop(self, repo, wt_path, reg, rec, selected_checks, commit_message):
        def develop_head():
            if _git(repo, "branch", "--show-current").stdout.strip() != "develop":
                raise ValueError("Build 项目目录必须指向 develop 的独立 worktree。")
            if _git(repo, "status", "--porcelain").stdout.strip():
                raise ValueError("develop worktree 有未提交改动；请先处理工作目录。")
            return _git(repo, "rev-parse", "HEAD").stdout.strip()

        before = develop_head()
        feature = _git(wt_path, "rev-parse", "HEAD").stdout.strip()
        if _git(repo, "merge-base", "--is-ancestor", feature, before, check=False).returncode == 0:
            raise ValueError("没有新的功能提交需要合并。")
        with self._candidate_worktree(repo, before) as candidate:
            _git(candidate, "merge", "--no-ff", feature, "-m", commit_message or f"Merge {rec['branch']} into develop")
            merged = _git(candidate, "rev-parse", "HEAD").stdout.strip()
            evaluated = self.verify_tracker.record_and_evaluate(
                rec["id"], run_verification_gate(selected_checks, cwd=candidate),
            )
            verification = {**evaluated.as_dict(), "feedback_markdown": format_verification_feedback(evaluated)}
            if not evaluated.passed:
                return {"ok": False, "blocked_by": "verification_gate", "verification": verification, "worktree": rec}
            if (_git(candidate, 'rev-parse', 'HEAD').stdout.strip() != merged
                or _git(candidate, 'status', '--porcelain', '--untracked-files=no').stdout.strip()):
                raise ValueError('批准检查修改了候选提交或已跟踪文件，请修正检查后重试。')
            if (develop_head() != before
                or _git(wt_path, "rev-parse", "HEAD").stdout.strip() != feature
                or _git(wt_path, "status", "--porcelain").stdout.strip()):
                raise ValueError("验证期间源码已变更，请重新验证。")
            backup_ref = f"refs/flowforge/pre-merge/{rec['id']}"
            _git(repo, "update-ref", backup_ref, before)
            _git(repo, "-c", "merge.autostash=false", "merge", "--ff-only", merged)
            if _git(repo, 'rev-parse', 'HEAD').stdout.strip() != merged:
                raise ValueError('develop 在合并时已变更，未推送。')
        rec.update(status="merged", backup_ref=backup_ref, pre_merge_sha=before, merged_sha=merged,
                   merged_at=_now_iso(), selected_checks=selected_checks, push_error="推送尚未确认")
        self._save_registry(reg)
        removed = _git(repo, "worktree", "remove", str(wt_path), check=False)
        if removed.returncode == 0:
            _git(repo, "branch", "-d", rec["branch"], check=False)
        push = self._push_develop(repo, merged)
        rec["push_error"] = push["error"]
        self._save_registry(reg)
        return {"ok": True, "merged_sha": merged, "worktree": rec, "verification": verification, "push": push}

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
        if project.git_workflow == "git-flow":
            raise ValueError("Git Flow 使用新功能分支提交 revert，保留 develop 历史。")
        if not backup_ref.startswith("refs/flowforge/pre-merge/"):
            raise ValueError("仅允许使用 refs/flowforge/pre-merge/* 备份引用执行撤销。")
        repo = Path(project.local_repo).expanduser().resolve()
        target_sha = _git(repo, "rev-parse", backup_ref).stdout.strip()
        _git(repo, "reset", "--hard", target_sha)
        return {"ok": True, "restored_sha": target_sha, "backup_ref": backup_ref}
