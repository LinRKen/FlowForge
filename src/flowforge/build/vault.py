"""Build Project Vault, project.json schema, 0-token bootstrap, and optional L0-L3 locks (B1)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .workflows import get_workflow_preset

VALID_MODES = ("local", "remote", "hybrid")
VALID_SANDBOX_TIERS = ("workspace", "strict", "host")
VALID_PUSH_POLICIES = ("feature_auto", "main_auto")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slugify(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw or "").strip()).strip("-.")
    return cleaned or "project"


def build_project_id(name: str, group: str) -> str:
    safe_group = _slugify(group or "default")
    safe_name = _slugify(name)
    return f"{safe_group}__{safe_name}" if safe_group != "default" else safe_name


@dataclass
class BuildProjectConfig:
    project_id: str
    name: str
    group: str = "default"
    mode: str = "local"  # local | remote | hybrid
    local_repo: str = ""
    vault_dir: str = ""
    remote_host: str | None = None
    remote_cwd: str | None = None
    remote_worktree_root: str | None = None
    git_workflow: str = "github-flow"
    push_policy: str = "feature_auto"
    sandbox_tier: str = "workspace"
    extra_writable_roots: list[str] = field(default_factory=list)
    verify_commands: list[str] = field(default_factory=list)
    max_worktrees: int = 3
    locks_enabled: bool = False
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def normalized(self) -> "BuildProjectConfig":
        mode = self.mode if self.mode in VALID_MODES else "local"
        tier = self.sandbox_tier if self.sandbox_tier in VALID_SANDBOX_TIERS else "workspace"
        push = self.push_policy if self.push_policy in VALID_PUSH_POLICIES else "feature_auto"
        return BuildProjectConfig(
            project_id=self.project_id or _slugify(self.name),
            name=self.name or self.project_id,
            group=self.group or "default",
            mode=mode,
            local_repo=str(self.local_repo or ""),
            vault_dir=str(self.vault_dir or ""),
            remote_host=str(self.remote_host).strip() if self.remote_host else None,
            remote_cwd=str(self.remote_cwd).strip() if self.remote_cwd else None,
            remote_worktree_root=str(self.remote_worktree_root).strip() if self.remote_worktree_root else None,
            git_workflow=str(self.git_workflow or "github-flow"),
            push_policy=push,
            sandbox_tier=tier,
            extra_writable_roots=list(dict.fromkeys(str(p).strip() for p in self.extra_writable_roots if str(p).strip())),
            verify_commands=[str(c).strip() for c in self.verify_commands if str(c).strip()],
            max_worktrees=max(1, min(10, int(self.max_worktrees or 3))),
            locks_enabled=bool(self.locks_enabled),
            created_at=self.created_at or _now_iso(),
            updated_at=_now_iso(),
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BuildProjectConfig":
        return cls(
            project_id=str(raw.get("project_id") or _slugify(raw.get("name") or "project")),
            name=str(raw.get("name") or raw.get("project_id") or "project"),
            group=str(raw.get("group") or "default"),
            mode=str(raw.get("mode") or "local"),
            local_repo=str(raw.get("local_repo") or ""),
            vault_dir=str(raw.get("vault_dir") or ""),
            remote_host=raw.get("remote_host"),
            remote_cwd=raw.get("remote_cwd"),
            remote_worktree_root=raw.get("remote_worktree_root"),
            git_workflow=str(raw.get("git_workflow") or "github-flow"),
            push_policy=str(raw.get("push_policy") or "feature_auto"),
            sandbox_tier=str(raw.get("sandbox_tier") or "workspace"),
            extra_writable_roots=list(raw.get("extra_writable_roots") or []),
            verify_commands=list(raw.get("verify_commands") or []),
            max_worktrees=int(raw.get("max_worktrees") or 3),
            locks_enabled=bool(raw.get("locks_enabled", False)),
            created_at=str(raw.get("created_at") or _now_iso()),
            updated_at=str(raw.get("updated_at") or _now_iso()),
        ).normalized()


def _detect_git_info(repo_dir: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"is_git": False, "branch": None, "remote_url": None}
    if not repo_dir.is_dir():
        return info
    try:
        top = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if top.returncode != 0:
            return info
        info["is_git"] = True
        info["toplevel"] = top.stdout.strip()
        br = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if br.returncode == 0:
            info["branch"] = br.stdout.strip()
        rem = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if rem.returncode == 0:
            info["remote_url"] = rem.stdout.strip()
    except Exception:
        pass
    return info


def _detect_verify_commands(repo_dir: Path) -> list[str]:
    """Deterministic 0-token heuristic to discover test/check commands for a repository."""
    cmds: list[str] = []
    if not repo_dir.is_dir():
        return cmds
    if (repo_dir / "pytest.ini").is_file() or (repo_dir / "pyproject.toml").is_file():
        if (repo_dir / "tests").is_dir():
            cmds.append("python3 -m unittest discover -s tests")
    elif (repo_dir / "tests").is_dir():
        cmds.append("python3 -m unittest discover -s tests")

    pkg_json = repo_dir / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
            if "test" in scripts and "no test specified" not in str(scripts["test"]):
                cmds.append("npm test")
            elif "lint" in scripts:
                cmds.append("npm run lint")
        except Exception:
            pass
    return cmds


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def project_json_path(vault_dir: Path) -> Path:
    return vault_dir / "project.json"


def load_build_project(vault_or_file: Path) -> BuildProjectConfig:
    p = Path(vault_or_file).expanduser().resolve()
    cfg_file = p if p.name == "project.json" else project_json_path(p)
    if not cfg_file.is_file():
        raise FileNotFoundError(f"找不到 Build 项目配置：{cfg_file}")
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    cfg = BuildProjectConfig.from_dict(raw)
    if not cfg.vault_dir:
        cfg.vault_dir = str(cfg_file.parent)
    return cfg


def save_build_project(cfg: BuildProjectConfig) -> BuildProjectConfig:
    norm = cfg.normalized()
    vdir = Path(norm.vault_dir).expanduser().resolve()
    vdir.mkdir(parents=True, exist_ok=True)
    norm.vault_dir = str(vdir)
    _atomic_write_json(project_json_path(vdir), norm.as_dict())
    return norm


def list_build_projects(vault_root: Path) -> list[BuildProjectConfig]:
    root = Path(vault_root).expanduser().resolve()
    if not root.is_dir():
        return []
    out: list[BuildProjectConfig] = []
    seen: set[str] = set()
    for pfile in sorted(root.rglob("project.json")):
        if ".git" in pfile.parts or "node_modules" in pfile.parts:
            continue
        try:
            cfg = load_build_project(pfile)
            if cfg.project_id not in seen:
                seen.add(cfg.project_id)
                out.append(cfg)
        except Exception:
            continue
    return out


def bootstrap_project_zero_token(
    *,
    vault_root: Path,
    name: str,
    group: str = "default",
    local_repo: Path | str | None = None,
    remote_host: str | None = None,
    remote_cwd: str | None = None,
    remote_worktree_root: str | None = None,
    git_workflow: str = "github-flow",
    push_policy: str = "feature_auto",
    sandbox_tier: str = "workspace",
    verify_commands: list[str] | None = None,
) -> dict[str, Any]:
    """B1 0-Token Bootstrap: deterministically scan local/remote metadata & scaffold Build Vault without any LLM call."""
    safe_group = _slugify(group or "default")
    safe_name = _slugify(name)
    proj_id = build_project_id(name, group)
    vroot = Path(vault_root).expanduser().resolve()
    vdir = vroot / "projects" / safe_group / safe_name
    vdir.mkdir(parents=True, exist_ok=True)

    repo_path = Path(local_repo).expanduser().resolve() if local_repo else None
    git_info = _detect_git_info(repo_path) if repo_path else {"is_git": False}
    detected_verify = verify_commands if verify_commands is not None else (_detect_verify_commands(repo_path) if repo_path else [])

    if remote_host and repo_path:
        mode = "hybrid"
    elif remote_host:
        mode = "remote"
    else:
        mode = "local"

    cfg = BuildProjectConfig(
        project_id=proj_id,
        name=name.strip() or safe_name,
        group=safe_group,
        mode=mode,
        local_repo=str(repo_path) if repo_path else "",
        vault_dir=str(vdir),
        remote_host=remote_host,
        remote_cwd=remote_cwd,
        remote_worktree_root=remote_worktree_root,
        git_workflow=git_workflow,
        push_policy=push_policy,
        sandbox_tier=sandbox_tier,
        verify_commands=detected_verify,
    )
    saved = save_build_project(cfg)

    # Create lightweight Build Vault skeleton files if missing (never overwrite existing notes!)
    wf = get_workflow_preset(saved.git_workflow)
    created_files: list[str] = ["project.json"]

    agents_md = vdir / "AGENTS.md"
    if not agents_md.exists():
        agents_md.write_text(
            f"# {saved.name} — Build 项目约束\n\n"
            f"- 模式：`{saved.mode}`\n"
            f"- 本地仓库：`{saved.local_repo or '(无)'}`\n"
            f"- 远端主机：`{saved.remote_host or '(无)'}` · 远端目录：`{saved.remote_cwd or '(无)'}`\n"
            f"- Git 工作流：`{wf['label']}` — {wf['agent_rules']}\n"
            f"- Push 策略：`{saved.push_policy}`（强推与删远端分支默认强拦截）\n"
            f"- 沙盒等级：`{saved.sandbox_tier}`\n",
            encoding="utf-8",
        )
        created_files.append("AGENTS.md")

    state_md = vdir / "STATE.md"
    if not state_md.exists():
        state_md.write_text(
            f"# {saved.name} — 当前状态\n\n"
            f"- 初始化时间：{saved.created_at}\n"
            f"- Git 分支：`{git_info.get('branch') or '未检测'}`\n"
            f"- 自动验收命令：`{'; '.join(saved.verify_commands) or '(尚未配置)'}`\n",
            encoding="utf-8",
        )
        created_files.append("STATE.md")

    for fname, title in (("DECISIONS.md", "关键架构决策"), ("NOTES.md", "开发笔记与交接")):
        fp = vdir / fname
        if not fp.exists():
            fp.write_text(f"# {saved.name} — {title}\n\n", encoding="utf-8")
            created_files.append(fname)

    return {
        "project": saved.as_dict(),
        "git_info": git_info,
        "created_files": created_files,
        "tokens_used": 0,
    }


def add_extra_writable_root(vault_dir: Path, extra_path: Path | str) -> BuildProjectConfig:
    """S4: One-click allowlist an extra writable directory into project.json."""
    cfg = load_build_project(vault_dir)
    resolved = str(Path(extra_path).expanduser().resolve())
    if resolved not in cfg.extra_writable_roots:
        cfg.extra_writable_roots.append(resolved)
    return save_build_project(cfg)


def set_lock_level(vault_dir: Path, *, enabled: bool) -> dict[str, Any]:
    """Optional L0-L3 protection: toggle read-only permission on Build project.json/AGENTS.md."""
    cfg = load_build_project(vault_dir)
    cfg.locks_enabled = bool(enabled)
    # Unlock project.json first if it was read-only
    pjson = project_json_path(Path(cfg.vault_dir))
    for target in (pjson, Path(cfg.vault_dir) / "AGENTS.md"):
        if target.is_file():
            try:
                cur_mode = target.stat().st_mode
                target.chmod(cur_mode | stat.S_IWUSR)
            except OSError:
                pass
    saved = save_build_project(cfg)
    changed: list[str] = []
    if enabled:
        for target in (Path(saved.vault_dir) / "AGENTS.md",):
            if target.is_file():
                try:
                    cur_mode = target.stat().st_mode
                    target.chmod(cur_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
                    changed.append(str(target))
                except OSError:
                    pass
    return {"locks_enabled": saved.locks_enabled, "locked_files": changed}


def check_workspace_health(cfg: BuildProjectConfig) -> dict[str, Any]:
    """Inspect Build project health (vault, local repo, git cleanliness, verify commands)."""
    issues: list[str] = []
    vdir = Path(cfg.vault_dir) if cfg.vault_dir else None
    if not vdir or not vdir.is_dir():
        issues.append("Build Vault 目录不存在")
    git_info: dict[str, Any] = {}
    if cfg.local_repo:
        rp = Path(cfg.local_repo)
        if not rp.is_dir():
            issues.append(f"本地仓库路径不存在：{rp}")
        else:
            git_info = _detect_git_info(rp)
            if not git_info.get("is_git"):
                issues.append(f"本地路径不是 Git 仓库：{rp}")
    return {
        "project_id": cfg.project_id,
        "healthy": len(issues) == 0,
        "issues": issues,
        "git_info": git_info,
        "sandbox_tier": cfg.sandbox_tier,
        "verify_commands_count": len(cfg.verify_commands),
    }
