"""Git workflow presets and 3-tier git push policy guardrails for Build (B6)."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

GIT_WORKFLOW_PRESETS: dict[str, dict[str, Any]] = {
    "trunk-based": {
        "id": "trunk-based",
        "label": "Trunk-Based (主干小步提交)",
        "default_branch": "main",
        "feature_prefix": "feat/",
        "summary": "所有改动以短生命周期小分支或主干原子提交推进，每次提交前必须通过确定性验收门禁。",
        "agent_rules": (
            "Git 工作流：Trunk-Based。保持小步原子提交；短生命周期分支完成后通过验收门禁立即合回主干并清理分支。"
        ),
    },
    "github-flow": {
        "id": "github-flow",
        "label": "GitHub Flow (特性分支 + PR 合并)",
        "default_branch": "main",
        "feature_prefix": "feat/",
        "summary": "主分支 main 始终可发布；新功能/修复在独立特性分支开发，验收通过后合并回 main。",
        "agent_rules": (
            "Git 工作流：GitHub Flow。禁止直接在 main 上开发未验收代码；每个任务在独立分支（feat/* 或 fix/*）推进，验收通过后合并回 main。"
        ),
    },
    "git-flow": {
        "id": "git-flow",
        "label": "Git Flow (develop + feature + release)",
        "default_branch": "develop",
        "feature_prefix": "feature/",
        "summary": "长期维护 main 与 develop 双分支，日常开发在 feature/* 分支进行并合入 develop，发布前切 release/*。",
        "agent_rules": (
            "Git 工作流：Git Flow。日常开发从 develop 切出 feature/* 分支并经批准检查后由 Build 非快进合入并推送 develop；main、发布分支和版本标签由发布流程管理。"
        ),
    },
    "experiment-flow": {
        "id": "experiment-flow",
        "label": "Experiment Flow (科研实验隔离分支)",
        "default_branch": "main",
        "feature_prefix": "exp/",
        "summary": "针对机器学习/科研实验：每个方法或超参实验在独立 exp/* 分支或 worktree 隔离运行，主干仅保留经核验的基线与汇总脚本。",
        "agent_rules": (
            "Git 工作流：Experiment Flow。每次实验改动在独立 exp/* 分支或 worktree 中推进并记录可复现提交 SHA；未通过核验的结果不得污染主干。"
        ),
    },
}

DEFAULT_PROTECTED_BRANCHES = ("main", "master", "production", "prod")
DANGEROUS_PUSH_FLAGS = ("--force", "-f", "--force-with-lease", "--force-if-includes", "--delete", "-d", "--mirror", "--prune")


@dataclass(frozen=True)
class PushPolicyDecision:
    allowed: bool
    tier: str  # "feature_auto" | "main_auto" | "dangerous_blocked" | "protected_requires_approval"
    severity: str  # "ok" | "warn" | "danger"
    reason: str
    target_branch: str | None = None
    is_force: bool = False
    is_delete: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "tier": self.tier,
            "severity": self.severity,
            "reason": self.reason,
            "target_branch": self.target_branch,
            "is_force": self.is_force,
            "is_delete": self.is_delete,
        }


def get_workflow_preset(workflow_id: str | None) -> dict[str, Any]:
    key = str(workflow_id or "github-flow").strip().lower()
    if key in GIT_WORKFLOW_PRESETS:
        return dict(GIT_WORKFLOW_PRESETS[key])
    return {
        "id": key or "custom",
        "label": f"自定义工作流 ({key or 'custom'})",
        "default_branch": "main",
        "feature_prefix": "feat/",
        "summary": "自定义 Git 协作约定。",
        "agent_rules": f"Git 工作流：自定义（{key or 'custom'}），请遵循项目 AGENTS.md 约定。",
    }


def list_workflow_presets() -> list[dict[str, Any]]:
    return [dict(v) for v in GIT_WORKFLOW_PRESETS.values()]


def evaluate_push_policy(
    *,
    branch: str | None = None,
    raw_command: str | None = None,
    push_policy: str = "feature_auto",
    protected_branches: tuple[str, ...] = DEFAULT_PROTECTED_BRANCHES,
    allow_dangerous_override: bool = False,
    git_workflow: str | None = None,
) -> PushPolicyDecision:
    """Evaluate B6 3-tier git push policy.

    - Tier 1 (`feature_auto`, default): auto-push feature branches; block/confirm protected branches.
    - Tier 2 (`main_auto`): auto-push normal fast-forward pushes to main/protected branches too.
    - Tier 3 (always enforced unless `allow_dangerous_override=True`): hard-block `--force`/`-f`/remote branch deletion.
    """
    is_force = False
    is_delete = False
    parsed_branch = (branch or "").strip() or None

    if raw_command:
        try:
            tokens = shlex.split(raw_command)
        except ValueError:
            tokens = raw_command.split()
        # Look for flags & refspecs after `push`
        push_idx = -1
        for i, tok in enumerate(tokens):
            if tok == "push":
                push_idx = i
                break
        tail = tokens[push_idx + 1 :] if push_idx >= 0 else tokens
        positionals: list[str] = []
        for tok in tail:
            if tok in ("--force", "-f", "--force-with-lease", "--force-if-includes") or tok.startswith("--force-with-lease="):
                is_force = True
            elif tok in ("--delete", "-d", "--prune", "--mirror"):
                is_delete = True
            elif tok.startswith("-"):
                # Combined short flags like -fu
                if re.match(r"^-[a-zA-Z]*f[a-zA-Z]*$", tok):
                    is_force = True
                if re.match(r"^-[a-zA-Z]*d[a-zA-Z]*$", tok):
                    is_delete = True
            else:
                positionals.append(tok)
        # Inspect refspecs (e.g. `:branch` deletion or `+src:dst` force push)
        refspecs = positionals[1:] if len(positionals) >= 2 else []
        for spec in refspecs:
            if spec.startswith(":"):
                is_delete = True
                parsed_branch = spec[1:] or parsed_branch
            elif spec.startswith("+"):
                is_force = True
                rhs = spec.split(":", 1)[-1].lstrip("+")
                if rhs:
                    parsed_branch = rhs
            elif ":" in spec:
                rhs = spec.split(":", 1)[1]
                if not rhs:
                    is_delete = True
                else:
                    parsed_branch = rhs
            else:
                parsed_branch = spec

    if git_workflow == 'git-flow' and parsed_branch:
        ref = parsed_branch.removeprefix('refs/heads/')
        if ref == 'develop':
            return PushPolicyDecision(False, 'git_flow_managed', 'warn',
                                      'develop 只允许 Build 通过批准检查后推送。', parsed_branch)
        if ref == 'main' or ref.startswith(('release/', 'hotfix/', 'refs/tags/')):
            return PushPolicyDecision(False, 'git_flow_managed', 'warn',
                                      '此引用只能在发布流程中更新。', parsed_branch)

    # Tier 3: Hard-block force / remote branch delete unless explicitly overridden
    if is_force or is_delete:
        action_desc = "强制推送 (--force)" if is_force else "删除远端分支"
        if allow_dangerous_override:
            return PushPolicyDecision(
                allowed=True,
                tier="dangerous_blocked",
                severity="warn",
                reason=f"已通过用户显式二次确认放行危险操作：{action_desc}。",
                target_branch=parsed_branch,
                is_force=is_force,
                is_delete=is_delete,
            )
        return PushPolicyDecision(
            allowed=False,
            tier="dangerous_blocked",
            severity="danger",
            reason=f"触发 B6 三级防呆拦截：禁止自动执行「{action_desc}」，请先在 Git Graph 或确认弹窗中显式放行。",
            target_branch=parsed_branch,
            is_force=is_force,
            is_delete=is_delete,
        )

    policy_norm = (push_policy or "feature_auto").strip().lower()
    is_protected = bool(parsed_branch and parsed_branch in protected_branches)

    if is_protected and policy_norm != "main_auto":
        return PushPolicyDecision(
            allowed=False,
            tier="protected_requires_approval",
            severity="warn",
            reason=(
                f"当前策略为 feature_auto：推送保护分支 `{parsed_branch}` 需要人工确认"
                "（或在项目设置中开启 main_auto 策略）。"
            ),
            target_branch=parsed_branch,
        )

    return PushPolicyDecision(
        allowed=True,
        tier="main_auto" if is_protected else "feature_auto",
        severity="ok",
        reason=f"允许推送分支 `{parsed_branch or 'HEAD'}`（策略：{policy_norm}）。",
        target_branch=parsed_branch,
    )
