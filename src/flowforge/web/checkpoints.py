"""Shadow Git workspace checkpointing, conflict detection, and safe code restore for General Chats."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from flowforge.config import FlowForgeConfig
from flowforge.web.chats import chats_root_for_config

_CP_IO_LOCK = threading.Lock()
MAX_SNAPSHOT_FILE_BYTES = 10 * 1024 * 1024  # 10 MB safety limit
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

EXCLUDE_PATTERNS = (
    ".git/",
    ".git",
    "node_modules/",
    ".venv/",
    "venv/",
    "__pycache__/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    "dist/",
    "build/",
    ".next/",
    "*.pyc",
    "*.pyo",
    "*.so",
    "*.dylib",
    "*.dll",
    "*.pt",
    "*.pth",
    "*.ckpt",
    "*.safetensors",
    "*.bin",
    "*.gguf",
    "*.tar",
    "*.tar.gz",
    "*.zip",
    "*.parquet",
    "*.h5",
    "*.onnx",
)

_SSH_CMD_RE = re.compile(r"\b(?:ssh|scp|rsync)\b", re.IGNORECASE)
_MAX_DIFF_LINES = 180
_MAX_DIFF_CHARS = 8000


def checkpoints_root_for_config(config: FlowForgeConfig) -> Path:
    return (chats_root_for_config(config) / "checkpoints").resolve()


def _shadow_git_dir(config: FlowForgeConfig, chat_id: str) -> Path:
    return checkpoints_root_for_config(config) / f"{chat_id}.git"


def _checkpoint_meta_file(config: FlowForgeConfig, chat_id: str) -> Path:
    return checkpoints_root_for_config(config) / f"{chat_id}.json"


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _run_git_bytes(
    args: list[str],
    *,
    cwd: Path | None = None,
    env_extra: dict[str, str] | None = None,
    stdin_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        input=stdin_bytes,
        capture_output=True,
    )
    if check and res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed (rc={res.returncode}): {err[:400]}")
    return res


def ensure_shadow_repo(shadow_git: Path) -> Path:
    """Ensure bare Shadow Git repository exists with safety excludes (never touches user .git)."""
    if not (shadow_git / "HEAD").is_file():
        shadow_git.mkdir(parents=True, exist_ok=True)
        _run_git_bytes(["init", "--bare", str(shadow_git)])
        _run_git_bytes(["--git-dir", str(shadow_git), "config", "gc.auto", "0"])
        _run_git_bytes(["--git-dir", str(shadow_git), "config", "core.quotepath", "false"])
        _run_git_bytes(["--git-dir", str(shadow_git), "config", "core.autocrlf", "false"])
    info_dir = shadow_git / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude_file = info_dir / "exclude"
    desired = "\n".join(EXCLUDE_PATTERNS) + "\n"
    if not exclude_file.is_file() or exclude_file.read_text(encoding="utf-8", errors="replace") != desired:
        exclude_file.write_text(desired, encoding="utf-8", newline="\n")
    return shadow_git


def read_repo_git_head(cwd: Path) -> str | None:
    """Return user repository HEAD hash if cwd is inside a git work tree, else None."""
    if not cwd.is_dir():
        return None
    chk = _run_git_bytes(["-C", str(cwd), "rev-parse", "--is-inside-work-tree"], check=False)
    if chk.returncode != 0 or chk.stdout.decode("utf-8", errors="replace").strip().lower() != "true":
        return None
    head = _run_git_bytes(["-C", str(cwd), "rev-parse", "HEAD"], check=False)
    if head.returncode != 0:
        return None
    sha = head.stdout.decode("utf-8", errors="replace").strip()
    return sha or None


def _is_safe_relpath(rel: str, cwd_resolved: Path) -> bool:
    clean = rel.strip("/")
    if not clean or clean == ".git" or clean.startswith(".git/"):
        return False
    parts = Path(clean).parts
    if any(p in ("..", "", ".") for p in parts):
        return False
    try:
        candidate = (cwd_resolved / clean).resolve()
        return candidate != cwd_resolved and candidate.is_relative_to(cwd_resolved)
    except Exception:
        return False


def capture_tree(shadow_git: Path, cwd: Path) -> str:
    """Capture non-ignored workspace snapshot into Shadow Git and return its tree SHA."""
    ensure_shadow_repo(shadow_git)
    if not cwd.is_dir():
        return EMPTY_TREE_SHA

    cwd_res = cwd.resolve()
    tmp_idx = shadow_git / f"tmp-idx-{uuid4().hex}"
    env_extra = {"GIT_INDEX_FILE": str(tmp_idx)}
    try:
        listed = _run_git_bytes(
            [
                "--git-dir",
                str(shadow_git),
                "--work-tree",
                str(cwd_res),
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            env_extra=env_extra,
        )
        raw_paths = [p.decode("utf-8", errors="surrogateescape") for p in listed.stdout.split(b"\x00") if p]
        kept: list[str] = []
        for rel in raw_paths:
            if not _is_safe_relpath(rel, cwd_res):
                continue
            target = cwd_res / rel
            try:
                if not target.exists() and not target.is_symlink():
                    continue
                if target.is_file() and not target.is_symlink():
                    if target.stat().st_size > MAX_SNAPSHOT_FILE_BYTES:
                        continue
            except OSError:
                continue
            kept.append(rel)

        if not kept:
            return EMPTY_TREE_SHA

        stdin_payload = b"\x00".join(p.encode("utf-8", errors="surrogateescape") for p in kept) + b"\x00"
        _run_git_bytes(
            [
                "--git-dir",
                str(shadow_git),
                "--work-tree",
                str(cwd_res),
                "update-index",
                "--add",
                "--replace",
                "-z",
                "--stdin",
            ],
            env_extra=env_extra,
            stdin_bytes=stdin_payload,
        )
        tree_res = _run_git_bytes(
            ["--git-dir", str(shadow_git), "write-tree"],
            env_extra=env_extra,
        )
        sha = tree_res.stdout.decode("utf-8", errors="replace").strip()
        return sha or EMPTY_TREE_SHA
    finally:
        try:
            if tmp_idx.exists():
                tmp_idx.unlink()
        except OSError:
            pass


def _parse_numstat_z(raw: bytes) -> dict[str, tuple[int, int, bool]]:
    """Parse `git diff-tree -r --numstat -z` output into {path: (added, deleted, is_binary)}."""
    out: dict[str, tuple[int, int, bool]] = {}
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        parts = entry.split(b"\t", 2)
        if len(parts) != 3:
            continue
        add_b, del_b, path_b = parts
        path_s = path_b.decode("utf-8", errors="replace")
        is_bin = add_b == b"-" or del_b == b"-"
        add_n = 0 if is_bin else int(add_b)
        del_n = 0 if is_bin else int(del_b)
        out[path_s] = (add_n, del_n, is_bin)
    return out


def _parse_name_status_z(raw: bytes) -> list[tuple[str, str]]:
    """Parse `git diff-tree -r --name-status -z` into [(status, path)]."""
    tokens = [t.decode("utf-8", errors="replace") for t in raw.split(b"\x00") if t]
    out: list[tuple[str, str]] = []
    i = 0
    while i + 1 < len(tokens):
        st = tokens[i]
        path = tokens[i + 1]
        out.append((st, path))
        i += 2
    return out


def _cap_diff_text(text: str) -> tuple[str, bool]:
    lines = text.splitlines()
    truncated = False
    if len(lines) > _MAX_DIFF_LINES:
        lines = lines[:_MAX_DIFF_LINES]
        truncated = True
    joined = "\n".join(lines)
    if len(joined) > _MAX_DIFF_CHARS:
        joined = joined[:_MAX_DIFF_CHARS]
        truncated = True
    return joined, truncated


def diff_trees(
    shadow_git: Path,
    old_tree: str,
    new_tree: str,
    *,
    include_patch: bool = False,
) -> list[dict[str, Any]]:
    """Compare two Shadow Git tree SHAs and return per-file status, counts, and optional unified diff."""
    if not old_tree or not new_tree or old_tree == new_tree:
        return []
    ensure_shadow_repo(shadow_git)

    ns_res = _run_git_bytes(
        ["--git-dir", str(shadow_git), "diff-tree", "-r", "--name-status", "-z", old_tree, new_tree]
    )
    num_res = _run_git_bytes(
        ["--git-dir", str(shadow_git), "diff-tree", "-r", "--numstat", "-z", old_tree, new_tree]
    )
    statuses = _parse_name_status_z(ns_res.stdout)
    nums = _parse_numstat_z(num_res.stdout)

    results: list[dict[str, Any]] = []
    for st, rel in statuses:
        add_n, del_n, is_bin = nums.get(rel, (0, 0, False))
        item: dict[str, Any] = {
            "path": rel,
            "status": st[:1] or "M",
            "added": add_n,
            "deleted": del_n,
            "binary": is_bin,
        }
        if include_patch and not is_bin:
            d_res = _run_git_bytes(
                ["--git-dir", str(shadow_git), "diff", old_tree, new_tree, "--", rel],
                check=False,
            )
            diff_raw = d_res.stdout.decode("utf-8", errors="replace")
            capped, trunc = _cap_diff_text(diff_raw)
            item["diff"] = capped
            item["diff_truncated"] = trunc
        results.append(item)
    return results


def _default_cp_doc(chat_id: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "chat_id": chat_id,
        "turns": [],
        "last_pre_rewind": None,
    }


def load_chat_checkpoints(config: FlowForgeConfig, chat_id: str) -> dict[str, Any]:
    """Load checkpoint metadata JSON for a General Chat thread."""
    meta_file = _checkpoint_meta_file(config, chat_id)
    with _CP_IO_LOCK:
        if not meta_file.is_file():
            return _default_cp_doc(chat_id)
        try:
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _default_cp_doc(chat_id)
        if not isinstance(raw, dict):
            return _default_cp_doc(chat_id)
        raw.setdefault("schema_version", 1)
        raw.setdefault("chat_id", chat_id)
        if not isinstance(raw.get("turns"), list):
            raw["turns"] = []
        raw.setdefault("last_pre_rewind", None)
        return raw


def _save_chat_checkpoints(config: FlowForgeConfig, chat_id: str, doc: dict[str, Any]) -> None:
    meta_file = _checkpoint_meta_file(config, chat_id)
    with _CP_IO_LOCK:
        _atomic_write_json(meta_file, doc)


def clear_pre_rewind_backup(config: FlowForgeConfig, chat_id: str) -> None:
    """Clear 1-click undo code-restore entry when a new chat turn begins."""
    doc = load_chat_checkpoints(config, chat_id)
    if doc.get("last_pre_rewind") is not None:
        doc["last_pre_rewind"] = None
        _save_chat_checkpoints(config, chat_id, doc)


def truncate_chat_checkpoints(config: FlowForgeConfig, chat_id: str, to_seq: int) -> None:
    """Keep only checkpoint records with seq <= to_seq."""
    doc = load_chat_checkpoints(config, chat_id)
    turns = [t for t in doc.get("turns", []) if isinstance(t, dict) and int(t.get("seq", 0)) <= to_seq]
    doc["turns"] = turns
    _save_chat_checkpoints(config, chat_id, doc)


def capture_turn_before(config: FlowForgeConfig, chat_id: str, cwd: Path) -> dict[str, Any]:
    """Capture workspace tree and user git HEAD before executing a chat turn."""
    shadow = ensure_shadow_repo(_shadow_git_dir(config, chat_id))
    before_tree = capture_tree(shadow, cwd)
    git_head_before = read_repo_git_head(cwd)
    return {
        "before_tree": before_tree,
        "git_head_before": git_head_before,
        "cwd": str(cwd.resolve()),
    }


def finalize_turn_checkpoint(
    config: FlowForgeConfig,
    chat_id: str,
    cwd: Path,
    pre_snap: dict[str, Any],
    *,
    seq: int,
    turn_id: str,
) -> dict[str, Any]:
    """Capture after_tree, compute changed files, and persist turn checkpoint record."""
    shadow = ensure_shadow_repo(_shadow_git_dir(config, chat_id))
    after_tree = capture_tree(shadow, cwd)
    git_head_after = read_repo_git_head(cwd)
    before_tree = str(pre_snap.get("before_tree") or EMPTY_TREE_SHA)
    changed_files = diff_trees(shadow, before_tree, after_tree, include_patch=False)

    record = {
        "seq": int(seq),
        "turn_id": turn_id,
        "cwd": str(cwd.resolve()),
        "before_tree": before_tree,
        "after_tree": after_tree,
        "git_head_before": pre_snap.get("git_head_before"),
        "git_head_after": git_head_after,
        "changed_files": changed_files,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    doc = load_chat_checkpoints(config, chat_id)
    existing = [t for t in doc.get("turns", []) if isinstance(t, dict) and int(t.get("seq", 0)) != int(seq)]
    existing.append(record)
    existing.sort(key=lambda t: int(t.get("seq", 0)))
    doc["turns"] = existing
    _save_chat_checkpoints(config, chat_id, doc)

    return {
        "seq": int(seq),
        "changed_count": len(changed_files),
        "files": [{"path": f["path"], "status": f["status"], "added": f["added"], "deleted": f["deleted"]} for f in changed_files[:50]],
    }


def _traces_contain_ssh(dropped_traces: list[dict[str, Any]] | None) -> bool:
    if not dropped_traces:
        return False
    for rec in dropped_traces:
        if not isinstance(rec, dict):
            continue
        for step in rec.get("steps") or []:
            if not isinstance(step, dict):
                continue
            params = step.get("params") if isinstance(step.get("params"), dict) else {}
            for key in ("CommandLine", "command"):
                val = params.get(key)
                if isinstance(val, str) and _SSH_CMD_RE.search(val):
                    return True
    return False


def preview_rewind_code(
    config: FlowForgeConfig,
    chat_id: str,
    cwd: Path,
    to_seq: int,
    *,
    dropped_traces: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute revertible workspace diffs and conflict flags for rewinding to `to_seq`."""
    doc = load_chat_checkpoints(config, chat_id)
    ssh_detected = _traces_contain_ssh(dropped_traces)
    pre_avail = bool(doc.get("last_pre_rewind"))

    all_turns = sorted(
        (t for t in doc.get("turns", []) if isinstance(t, dict)),
        key=lambda t: int(t.get("seq", 0)),
    )
    dropped_cps = [t for t in all_turns if int(t.get("seq", 0)) > to_seq]
    kept_cps = [t for t in all_turns if int(t.get("seq", 0)) <= to_seq]

    target_tree: str | None = None
    if dropped_cps and dropped_cps[0].get("before_tree"):
        target_tree = str(dropped_cps[0]["before_tree"])
    elif kept_cps and kept_cps[-1].get("after_tree"):
        target_tree = str(kept_cps[-1]["after_tree"])

    if not target_tree or not dropped_cps:
        return {
            "has_checkpoint": bool(target_tree),
            "target_tree": target_tree,
            "files": [],
            "git_head_changed": False,
            "ssh_detected": ssh_detected,
            "pre_rewind_available": pre_avail,
        }

    shadow = ensure_shadow_repo(_shadow_git_dir(config, chat_id))
    latest_after_tree = str(dropped_cps[-1].get("after_tree") or target_tree)
    current_tree = capture_tree(shadow, cwd)

    agent_changed = diff_trees(shadow, target_tree, latest_after_tree, include_patch=False)
    agent_paths = {item["path"] for item in agent_changed}

    post_edits = {item["path"] for item in diff_trees(shadow, latest_after_tree, current_tree, include_patch=False)}
    live_to_target = {
        item["path"]: item
        for item in diff_trees(shadow, current_tree, target_tree, include_patch=True)
    }

    preview_files: list[dict[str, Any]] = []
    for item in agent_changed:
        rel = item["path"]
        if rel not in live_to_target:
            # Workspace already matches target_tree for this file
            continue
        cur_diff = live_to_target[rel]
        is_conflict = rel in post_edits
        preview_files.append(
            {
                "path": rel,
                "agent_status": item["status"],
                "revert_action": cur_diff["status"],
                "added": cur_diff["added"],
                "deleted": cur_diff["deleted"],
                "binary": cur_diff["binary"],
                "conflict": is_conflict,
                "default_selected": not is_conflict,
                "diff": cur_diff.get("diff", ""),
                "diff_truncated": bool(cur_diff.get("diff_truncated", False)),
            }
        )

    git_head_now = read_repo_git_head(cwd)
    earliest_head = dropped_cps[0].get("git_head_before")
    git_head_changed = bool(
        (earliest_head is not None and git_head_now is not None and earliest_head != git_head_now)
        or any(
            cp.get("git_head_before") is not None
            and cp.get("git_head_after") is not None
            and cp.get("git_head_before") != cp.get("git_head_after")
            for cp in dropped_cps
        )
    )

    return {
        "has_checkpoint": True,
        "target_tree": target_tree,
        "agent_changed_count": len(agent_paths),
        "files": preview_files,
        "git_head_changed": git_head_changed,
        "ssh_detected": ssh_detected,
        "pre_rewind_available": pre_avail,
    }


def _path_in_tree(shadow_git: Path, tree_sha: str, rel: str) -> bool:
    res = _run_git_bytes(
        ["--git-dir", str(shadow_git), "cat-file", "-e", f"{tree_sha}:{rel}"],
        check=False,
    )
    return res.returncode == 0


def _cleanup_empty_parents(path: Path, stop_at: Path) -> None:
    cur = path.parent
    while cur != stop_at and cur.is_relative_to(stop_at):
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _checkout_selected_from_tree(shadow_git: Path, cwd_res: Path, tree_sha: str, rel_paths: list[str]) -> tuple[list[str], list[str]]:
    """Restore or delete exact relative paths from `tree_sha` into `cwd_res`."""
    to_checkout: list[str] = []
    deleted_paths: list[str] = []
    for rel in rel_paths:
        if not _is_safe_relpath(rel, cwd_res):
            continue
        if tree_sha != EMPTY_TREE_SHA and _path_in_tree(shadow_git, tree_sha, rel):
            to_checkout.append(rel)
        else:
            target = cwd_res / rel
            if target.exists() or target.is_symlink():
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                _cleanup_empty_parents(target, cwd_res)
                deleted_paths.append(rel)

    restored_paths: list[str] = []
    if to_checkout:
        tmp_idx = shadow_git / f"tmp-co-{uuid4().hex}"
        env_extra = {"GIT_INDEX_FILE": str(tmp_idx)}
        try:
            _run_git_bytes(["--git-dir", str(shadow_git), "read-tree", tree_sha], env_extra=env_extra)
            stdin_payload = b"\x00".join(p.encode("utf-8", errors="surrogateescape") for p in to_checkout) + b"\x00"
            _run_git_bytes(
                [
                    "--git-dir",
                    str(shadow_git),
                    "--work-tree",
                    str(cwd_res),
                    "checkout-index",
                    "-f",
                    "-z",
                    "--stdin",
                ],
                env_extra=env_extra,
                stdin_bytes=stdin_payload,
            )
            restored_paths = list(to_checkout)
        finally:
            try:
                if tmp_idx.exists():
                    tmp_idx.unlink()
            except OSError:
                pass
    return restored_paths, deleted_paths


def restore_workspace_paths(
    config: FlowForgeConfig,
    chat_id: str,
    cwd: Path,
    target_tree: str,
    *,
    paths: list[str],
    rewound_to_seq: int,
    skipped_conflicts: list[str] | None = None,
    save_pre_rewind: bool = True,
    truncate_turns: bool = True,
) -> dict[str, Any]:
    """Restore selected workspace paths from `target_tree`, saving a 1-click pre-rewind backup."""
    cwd_res = cwd.resolve()
    cwd_res.mkdir(parents=True, exist_ok=True)
    shadow = ensure_shadow_repo(_shadow_git_dir(config, chat_id))

    safe_paths = [p for p in paths if isinstance(p, str) and _is_safe_relpath(p, cwd_res)]
    pre_tree: str | None = None
    if save_pre_rewind and safe_paths:
        pre_tree = capture_tree(shadow, cwd_res)

    restored_paths, deleted_paths = _checkout_selected_from_tree(shadow, cwd_res, target_tree, safe_paths)

    doc = load_chat_checkpoints(config, chat_id)
    if truncate_turns:
        doc["turns"] = [
            t for t in doc.get("turns", []) if isinstance(t, dict) and int(t.get("seq", 0)) <= rewound_to_seq
        ]
    if save_pre_rewind and safe_paths and pre_tree is not None:
        doc["last_pre_rewind"] = {
            "tree": pre_tree,
            "affected_paths": sorted(set([*restored_paths, *deleted_paths])),
            "rewound_to_seq": rewound_to_seq,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    elif not save_pre_rewind:
        doc["last_pre_rewind"] = None
    _save_chat_checkpoints(config, chat_id, doc)

    return {
        "restored_paths": restored_paths,
        "deleted_paths": deleted_paths,
        "skipped_conflicts": list(skipped_conflicts or []),
        "pre_rewind_available": bool(doc.get("last_pre_rewind")),
    }


def undo_last_code_restore(config: FlowForgeConfig, chat_id: str, cwd: Path) -> dict[str, Any]:
    """Undo the previous workspace code restore using the saved `last_pre_rewind` tree."""
    doc = load_chat_checkpoints(config, chat_id)
    backup = doc.get("last_pre_rewind")
    if not isinstance(backup, dict) or not backup.get("tree"):
        raise ValueError("当前没有可撤销的代码还原备份。")

    affected = [str(p) for p in (backup.get("affected_paths") or []) if isinstance(p, str)]
    res = restore_workspace_paths(
        config,
        chat_id,
        cwd,
        str(backup["tree"]),
        paths=affected,
        rewound_to_seq=int(backup.get("rewound_to_seq", 0)),
        save_pre_rewind=False,
        truncate_turns=False,
    )
    return {
        "ok": True,
        "restored_paths": res["restored_paths"],
        "deleted_paths": res["deleted_paths"],
        "pre_rewind_available": False,
    }


def materialize_tree_to_dir(
    config: FlowForgeConfig,
    source_chat_id: str,
    source_cwd: Path,
    seq: int,
    dest_dir: Path,
) -> bool:
    """Populate a forked sandbox directory from Turn `seq` checkpoint tree, or copy live sandbox dir."""
    dest_res = dest_dir.resolve()
    dest_res.mkdir(parents=True, exist_ok=True)
    doc = load_chat_checkpoints(config, source_chat_id)
    turns = sorted(
        (t for t in doc.get("turns", []) if isinstance(t, dict)),
        key=lambda t: int(t.get("seq", 0)),
    )

    tree_sha: str | None = None
    exact = next((t for t in turns if int(t.get("seq", 0)) == seq), None)
    if exact and exact.get("after_tree"):
        tree_sha = str(exact["after_tree"])
    else:
        prior = [t for t in turns if int(t.get("seq", 0)) <= seq and t.get("after_tree")]
        if prior:
            tree_sha = str(prior[-1]["after_tree"])
        else:
            later = [t for t in turns if int(t.get("seq", 0)) > seq and t.get("before_tree")]
            if later:
                tree_sha = str(later[0]["before_tree"])

    if tree_sha is not None:
        if tree_sha == EMPTY_TREE_SHA:
            return True
        shadow = ensure_shadow_repo(_shadow_git_dir(config, source_chat_id))
        ls_res = _run_git_bytes(["--git-dir", str(shadow), "ls-tree", "-r", "--name-only", "-z", tree_sha])
        paths = [p.decode("utf-8", errors="surrogateescape") for p in ls_res.stdout.split(b"\x00") if p]
        _checkout_selected_from_tree(shadow, dest_res, tree_sha, paths)
        return True

    # Fallback: copy current sandbox directory if no checkpoint existed for that turn
    if source_cwd.is_dir():
        ignore = shutil.ignore_patterns(".git", "node_modules", ".venv", "venv", "__pycache__")
        shutil.copytree(source_cwd, dest_res, dirs_exist_ok=True, ignore=ignore)
    return False
