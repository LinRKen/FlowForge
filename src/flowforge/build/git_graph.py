"""Classic Git Graph (with pluggable layout modes) and arbitrary 2-commit diff engine."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from .workflows import evaluate_push_policy

AVAILABLE_GRAPH_MODES = (
    {"id": "classic", "label": "经典模式", "description": "标准拓扑分叉泳道，保留完整分支合并历史"},
    {"id": "pinned_main", "label": "主干左置", "description": "主分支第一父链固定在最左侧 0 号泳道，特性分支向右展开"},
)

_LOG_SEP = "\x1f"
_REC_SEP = "\x1e"


def _git(repo: Path, *args: str, check: bool = True, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )
    if check and res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"git {' '.join(args)} 失败 (rc={res.returncode}): {detail}")
    return res


def _parse_refs(raw_deco: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    text = raw_deco.strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    if not text:
        return out
    for part in text.split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok.startswith("HEAD -> "):
            out.append({"kind": "head", "name": tok[len("HEAD -> ") :].strip()})
        elif tok == "HEAD":
            out.append({"kind": "head", "name": "HEAD"})
        elif tok.startswith("tag: "):
            out.append({"kind": "tag", "name": tok[len("tag: ") :].strip()})
        elif tok.startswith("refs/flowforge/pre-merge/"):
            out.append({"kind": "backup", "name": tok})
        elif "/" in tok and tok.split("/", 1)[0] in ("origin", "upstream"):
            out.append({"kind": "remote", "name": tok})
        else:
            out.append({"kind": "branch", "name": tok})
    return out


def _assign_lanes_classic(commits: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Classic Git Graph lane allocator (compact topological lanes with branch/merge edges)."""
    active_lanes: list[str | None] = []
    max_lanes = 1

    for c in commits:
        sha = c["hash"]
        parents: list[str] = c["parents"]
        if sha in active_lanes:
            lane = active_lanes.index(sha)
        else:
            if None in active_lanes:
                lane = active_lanes.index(None)
                active_lanes[lane] = sha
            else:
                lane = len(active_lanes)
                active_lanes.append(sha)

        # Collapse duplicate pointers to the same commit into `lane`
        incoming_lanes = [idx for idx, h in enumerate(active_lanes) if h == sha and idx != lane]
        for idx in incoming_lanes:
            active_lanes[idx] = None

        edges: list[dict[str, int | str]] = []
        if not parents:
            active_lanes[lane] = None
        else:
            first_parent = parents[0]
            if first_parent in active_lanes:
                target_lane = active_lanes.index(first_parent)
                active_lanes[lane] = None
                edges.append({"from_lane": lane, "to_lane": target_lane, "target": first_parent, "kind": "primary"})
            else:
                active_lanes[lane] = first_parent
                edges.append({"from_lane": lane, "to_lane": lane, "target": first_parent, "kind": "primary"})

            for p in parents[1:]:
                if p in active_lanes:
                    p_lane = active_lanes.index(p)
                elif None in active_lanes:
                    p_lane = active_lanes.index(None)
                    active_lanes[p_lane] = p
                else:
                    p_lane = len(active_lanes)
                    active_lanes.append(p)
                edges.append({"from_lane": lane, "to_lane": p_lane, "target": p, "kind": "merge"})

        # Trim trailing empty lanes
        while active_lanes and active_lanes[-1] is None:
            active_lanes.pop()

        c["lane"] = lane
        c["color_idx"] = lane % 8
        c["edges"] = edges
        c["active_lanes_after"] = [idx for idx, h in enumerate(active_lanes) if h is not None]
        max_lanes = max(max_lanes, lane + 1, len(active_lanes))

    return commits, max_lanes


def _assign_lanes_pinned_main(commits: list[dict[str, Any]], main_lineage: set[str]) -> tuple[list[dict[str, Any]], int]:
    """Pinned-left-main mode: reserves lane 0 strictly for main/master first-parent commits."""
    active_lanes: list[str | None] = [None]
    max_lanes = 1

    for c in commits:
        sha = c["hash"]
        parents: list[str] = c["parents"]
        is_main = sha in main_lineage
        if is_main:
            lane = 0
            active_lanes[0] = sha
            for idx in range(1, len(active_lanes)):
                if active_lanes[idx] == sha:
                    active_lanes[idx] = None
        else:
            if sha in active_lanes[1:]:
                lane = active_lanes.index(sha, 1)
            else:
                empty = [idx for idx in range(1, len(active_lanes)) if active_lanes[idx] is None]
                if empty:
                    lane = empty[0]
                    active_lanes[lane] = sha
                else:
                    lane = len(active_lanes)
                    active_lanes.append(sha)
            for idx in range(1, len(active_lanes)):
                if idx != lane and active_lanes[idx] == sha:
                    active_lanes[idx] = None

        edges: list[dict[str, int | str]] = []
        if not parents:
            active_lanes[lane] = None
        else:
            for p_idx, p in enumerate(parents):
                kind = "primary" if p_idx == 0 else "merge"
                if p in main_lineage:
                    active_lanes[0] = p
                    if p_idx == 0 and lane != 0:
                        active_lanes[lane] = None
                    edges.append({"from_lane": lane, "to_lane": 0, "target": p, "kind": kind})
                else:
                    if p in active_lanes[1:]:
                        p_lane = active_lanes.index(p, 1)
                        if p_idx == 0 and lane != p_lane:
                            active_lanes[lane] = None
                    elif p_idx == 0 and lane != 0:
                        p_lane = lane
                        active_lanes[lane] = p
                    else:
                        empty = [idx for idx in range(1, len(active_lanes)) if active_lanes[idx] is None]
                        if empty:
                            p_lane = empty[0]
                            active_lanes[p_lane] = p
                        else:
                            p_lane = len(active_lanes)
                            active_lanes.append(p)
                    edges.append({"from_lane": lane, "to_lane": p_lane, "target": p, "kind": kind})

        while len(active_lanes) > 1 and active_lanes[-1] is None:
            active_lanes.pop()

        c["lane"] = lane
        c["color_idx"] = lane % 8
        c["edges"] = edges
        c["active_lanes_after"] = [idx for idx, h in enumerate(active_lanes) if h is not None]
        max_lanes = max(max_lanes, lane + 1, len(active_lanes))

    return commits, max_lanes


def _list_worktrees_porcelain(repo: Path) -> list[dict[str, str]]:
    res = _git(repo, "worktree", "list", "--porcelain", check=False)
    if res.returncode != 0:
        return []
    out: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if not line.strip():
            if cur:
                out.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch ") :].strip().replace("refs/heads/", "")
        elif line == "detached":
            cur["detached"] = "true"
    if cur:
        out.append(cur)
    return out


def build_git_graph(
    repo_path: Path | str,
    *,
    limit: int = 80,
    mode: str = "classic",
) -> dict[str, Any]:
    repo = Path(repo_path).expanduser().resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"仓库目录不存在：{repo}")
    top_res = _git(repo, "rev-parse", "--show-toplevel", check=False)
    if top_res.returncode != 0:
        raise ValueError(f"目标目录不是 Git 仓库：{repo}")
    toplevel = Path(top_res.stdout.strip())

    n_limit = max(5, min(300, int(limit or 80)))
    fmt = f"%H{_LOG_SEP}%h{_LOG_SEP}%P{_LOG_SEP}%an{_LOG_SEP}%aI{_LOG_SEP}%D{_LOG_SEP}%s{_REC_SEP}"
    log_res = _git(
        toplevel,
        "log",
        "--all",
        "--date-order",
        f"--max-count={n_limit}",
        f"--format={fmt}",
        check=False,
    )

    commits: list[dict[str, Any]] = []
    if log_res.returncode == 0 and log_res.stdout.strip():
        for raw_rec in log_res.stdout.split(_REC_SEP):
            rec = raw_rec.strip()
            if not rec:
                continue
            parts = rec.split(_LOG_SEP)
            if len(parts) < 7:
                continue
            sha, short_sha, parents_raw, author, date_iso, deco, subject = parts[:7]
            commits.append(
                {
                    "hash": sha.strip(),
                    "short_hash": short_sha.strip(),
                    "parents": [p for p in parents_raw.strip().split() if p],
                    "author": author.strip(),
                    "date": date_iso.strip(),
                    "refs": _parse_refs(deco),
                    "subject": subject.strip(),
                }
            )

    eff_mode = "pinned_main" if str(mode or "classic").strip().lower() == "pinned_main" else "classic"
    if eff_mode == "pinned_main":
        main_lineage: set[str] = set()
        for cand_br in ("main", "master", "HEAD"):
            ml = _git(toplevel, "rev-list", "--first-parent", f"--max-count={n_limit}", cand_br, check=False)
            if ml.returncode == 0 and ml.stdout.strip():
                main_lineage = {ln.strip() for ln in ml.stdout.splitlines() if ln.strip()}
                break
        commits, max_lanes = _assign_lanes_pinned_main(commits, main_lineage)
    else:
        commits, max_lanes = _assign_lanes_classic(commits)

    cur_branch = _git(toplevel, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
    branches_raw = _git(toplevel, "branch", "--format=%(refname:short)", check=False).stdout.splitlines()
    branches = [b.strip() for b in branches_raw if b.strip()]

    pre_merge_raw = _git(
        toplevel,
        "for-each-ref",
        "--format=%(refname) %(objectname:short)",
        "refs/flowforge/pre-merge/",
        check=False,
    ).stdout.splitlines()
    pre_merge_refs = []
    for ln in pre_merge_raw:
        ps = ln.strip().split()
        if len(ps) >= 2:
            pre_merge_refs.append({"ref": ps[0], "short_hash": ps[1]})

    status_lines = [ln for ln in _git(toplevel, "status", "--porcelain", check=False).stdout.splitlines() if ln.strip()]

    return {
        "repo_path": str(toplevel),
        "mode": eff_mode,
        "available_modes": list(AVAILABLE_GRAPH_MODES),
        "current_branch": cur_branch,
        "branches": branches,
        "worktrees": _list_worktrees_porcelain(toplevel),
        "pre_merge_refs": pre_merge_refs,
        "dirty_count": len(status_lines),
        "dirty_files": status_lines[:50],
        "max_lanes": max_lanes,
        "commits": commits,
    }


def compute_commit_diff(
    repo_path: Path | str,
    *,
    to_ref: str,
    from_ref: str | None = None,
    max_chars: int = 220_000,
) -> dict[str, Any]:
    """Compute arbitrary 2-commit diff (`from_ref..to_ref`) or single commit show (`to_ref`)."""
    repo = Path(repo_path).expanduser().resolve()
    to_s = str(to_ref or "").strip()
    if not to_s:
        raise ValueError("to_ref 不能为空。")
    from_s = str(from_ref or "").strip() or None

    if from_s:
        stat_res = _git(repo, "diff", "--stat", from_s, to_s)
        patch_res = _git(repo, "diff", from_s, to_s)
        files_res = _git(repo, "diff", "--name-status", from_s, to_s)
    else:
        stat_res = _git(repo, "show", "--stat", "--format=%H%n%an · %aI%n%s", to_s)
        patch_res = _git(repo, "show", "--format=", to_s)
        files_res = _git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", to_s, check=False)

    patch_text = patch_res.stdout
    truncated = len(patch_text) > max_chars
    if truncated:
        patch_text = patch_text[:max_chars] + "\n... [diff truncated for UI performance]"

    files: list[dict[str, str]] = []
    for ln in files_res.stdout.splitlines():
        parts = ln.strip().split("\t", 1)
        if len(parts) == 2:
            files.append({"status": parts[0], "path": parts[1]})

    return {
        "repo_path": str(repo),
        "from_ref": from_s,
        "to_ref": to_s,
        "stat": stat_res.stdout.strip(),
        "files": files,
        "patch": patch_text,
        "truncated": truncated,
    }


def execute_git_action(
    repo_path: Path | str,
    *,
    action: str,
    branch: str | None = None,
    message: str | None = None,
    push_policy: str = "feature_auto",
    force: bool = False,
    allow_dangerous_override: bool = False,
    backup_ref: str | None = None,
    git_workflow: str | None = None,
) -> dict[str, Any]:
    repo = Path(repo_path).expanduser().resolve()
    act = str(action or "").strip().lower()

    if act == "commit":
        msg = str(message or "").strip()
        if not msg:
            raise ValueError("提交信息 message 不能为空。")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", msg)
        sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        return {"ok": True, "action": "commit", "sha": sha}

    if act == "push":
        br = str(branch or "").strip() or _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        raw_cmd = f"git push {'--force ' if force else ''}origin {br}"
        decision = evaluate_push_policy(
            branch=br,
            raw_command=raw_cmd,
            push_policy=push_policy,
            git_workflow=git_workflow,
            allow_dangerous_override=allow_dangerous_override,
        )
        if not decision.allowed:
            return {"ok": False, "action": "push", "policy": decision.as_dict()}
        push_ref = br
        if git_workflow == 'git-flow':
            _git(repo, 'check-ref-format', '--branch', br)
            ref = 'refs/heads/' + br
            _git(repo, 'show-ref', '--verify', ref)
            push_ref = ref + ':' + ref
        push_args = ["-c", "push.followTags=false", "push"]
        if force:
            push_args.append("--force")
        push_args.extend(["origin", "--", push_ref])
        res = _git(repo, *push_args)
        return {"ok": True, "action": "push", "branch": br, "policy": decision.as_dict(), "output": (res.stdout + res.stderr).strip()}

    if act == "undo_merge":
        if git_workflow == 'git-flow':
            raise ValueError('Git Flow 使用功能分支提交 revert，保留 develop 历史。')
        ref = str(backup_ref or "").strip()
        if not ref.startswith("refs/flowforge/pre-merge/"):
            raise ValueError("仅允许使用 refs/flowforge/pre-merge/* 备份引用撤销合并。")
        sha = _git(repo, "rev-parse", ref).stdout.strip()
        _git(repo, "reset", "--hard", sha)
        return {"ok": True, "action": "undo_merge", "restored_sha": sha, "backup_ref": ref}

    raise ValueError(f"不支持的 Git 动作：{action}")
