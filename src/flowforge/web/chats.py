"""Isolated multi-harness General Chat registry and lifecycle manager for FlowForge-agy."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from flowforge.agy.ids import validate_conversation_id
from flowforge.config import FlowForgeConfig
from flowforge.ra_bridge import is_ra_enabled, load_ra_config_data, run_ra_thread_json
from flowforge.web.threads import load_threads_registry, resolve_thread_entry

_CHAT_IO_LOCK = threading.Lock()
_ATTACH_MARKER = "[用户附图，请使用 read_file 查看]"


def chats_root_for_config(config: FlowForgeConfig) -> Path:
    """Return isolated storage root (`runtime/chats`) for general chat sessions."""
    return (config.runs_dir.expanduser().resolve().parent / "chats").resolve()


def chats_registry_file(config: FlowForgeConfig) -> Path:
    return chats_root_for_config(config) / "chats.json"


def _chats_meta_file(config: FlowForgeConfig) -> Path:
    return chats_root_for_config(config) / "meta.json"


def _chats_harness_config_file(config: FlowForgeConfig) -> Path:
    return chats_root_for_config(config) / "harnesses.chat.json"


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


def derive_chat_title(prompt: str | None) -> str:
    """Derive a clean short display title from the user's first prompt."""
    src = str(prompt or "")
    idx = src.find(_ATTACH_MARKER)
    if idx != -1:
        src = src[:idx]
    cleaned = re.sub(r"\s+", " ", src).strip()
    if not cleaned:
        return "新对话"
    if len(cleaned) <= 24:
        return cleaned
    return cleaned[:24].rstrip() + "..."


def ensure_chat_harness_config(config: FlowForgeConfig) -> Path | None:
    """Ensure `harnesses.chat.json` + dirs exist under `runtime/chats/`, syncing profiles from Ra."""
    root = chats_root_for_config(config)
    ledgers_dir = root / "ledgers"
    workspaces_dir = root / "workspaces"
    chats_file = root / "chats.json"
    hcfg_path = _chats_harness_config_file(config)

    ra_data = load_ra_config_data(config)
    profiles: dict[str, Any] = {}
    default_harness = "agy"
    if isinstance(ra_data, dict):
        if isinstance(ra_data.get("profiles"), dict) and ra_data["profiles"]:
            profiles = dict(ra_data["profiles"])
        if isinstance(ra_data.get("default_harness"), str) and ra_data["default_harness"].strip():
            default_harness = ra_data["default_harness"].strip()

    if not profiles:
        profiles = {
            "agy": {
                "driver": "agy",
                "binary": config.agy_executable,
                "data_dir": str(config.agy_data_dir),
            }
        }

    payload = {
        "workspace_root": str(workspaces_dir),
        "ledgers_dir": str(ledgers_dir),
        "threads_file": str(chats_file),
        "default_harness": default_harness,
        "profiles": profiles,
    }

    with _CHAT_IO_LOCK:
        ledgers_dir.mkdir(parents=True, exist_ok=True)
        workspaces_dir.mkdir(parents=True, exist_ok=True)
        if not chats_file.is_file():
            _atomic_write_json(
                chats_file,
                {
                    "schema_version": 2,
                    "updated_at": datetime.now(config.timezone).isoformat(timespec="seconds"),
                    "threads": [],
                },
            )
        needs_write = True
        if hcfg_path.is_file():
            try:
                existing = json.loads(hcfg_path.read_text(encoding="utf-8"))
                if existing == payload:
                    needs_write = False
            except Exception:
                needs_write = True
        if needs_write:
            _atomic_write_json(hcfg_path, payload)

    return hcfg_path if hcfg_path.is_file() else None


def load_chat_meta_map(config: FlowForgeConfig) -> dict[str, dict[str, Any]]:
    meta_file = _chats_meta_file(config)
    if not meta_file.is_file():
        return {}
    with _CHAT_IO_LOCK:
        try:
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}
            return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except Exception:
            return {}


def save_chat_meta_map(config: FlowForgeConfig, meta_map: dict[str, dict[str, Any]]) -> None:
    meta_file = _chats_meta_file(config)
    with _CHAT_IO_LOCK:
        _atomic_write_json(meta_file, meta_map)


def _update_chat_meta_record(config: FlowForgeConfig, name: str, **fields: Any) -> None:
    path = _chats_meta_file(config)
    with _CHAT_IO_LOCK:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if not isinstance(data, dict):
            raise ValueError("会话元数据必须为对象。")
        data[name] = {**data.get(name, {}), **fields}
        _atomic_write_json(path, data)


def _read_raw_chats_doc(config: FlowForgeConfig) -> dict[str, Any]:
    path = chats_registry_file(config)
    if not path.is_file():
        return {
            "schema_version": 2,
            "updated_at": datetime.now(config.timezone).isoformat(timespec="seconds"),
            "threads": [],
        }
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"schema_version": 2, "updated_at": None, "threads": []}
    if not isinstance(data.get("threads"), list):
        data["threads"] = []
    return data


def load_chats_registry(config: FlowForgeConfig) -> list[dict[str, Any]]:
    """Load ordinary chat threads merged with UI metadata, sorted (pinned desc, updated_at desc)."""
    chats_file = chats_registry_file(config)
    reg = load_threads_registry(chats_file)
    meta_map = load_chat_meta_map(config)
    enriched: list[dict[str, Any]] = []
    for item in reg["threads"]:
        cid = item["name"]
        m = meta_map.get(cid, {})
        build = m.get("build")
        bindings = item.get("bindings") or {}
        active_h = str(item.get("active_harness") or "agy")
        session_pending = active_h == "agy" and not isinstance(bindings.get("agy"), dict)
        updated_at = str(m.get("updated_at") or item.get("created_at") or "")
        enriched.append(
            {
                **item,
                "registry": "build" if build else "chat",
                "thread_type": ("build_task" if build.get("worktree_id") else "build_main") if build else "chat",
                "group": build["project_name"] if build else None,
                "build": build,
                "title": str(m.get("title") or cid),
                "pinned": bool(m.get("pinned", False)),
                "archived": bool(m.get("archived", False)),
                "updated_at": updated_at,
                "custom_cwd": bool(m.get("custom_cwd", False)),
                "session_pending": session_pending,
            }
        )

    enriched.sort(
        key=lambda x: (
            0 if not x.get("archived") else 1,
            0 if x.get("pinned") else 1,
            "" if not x.get("updated_at") else x["updated_at"],
        ),
        reverse=False,
    )
    # Sort within each bucket cleanly by (archived asc, pinned desc, updated_at desc)
    active = [x for x in enriched if not x.get("archived")]
    archived = [x for x in enriched if x.get("archived")]
    active.sort(key=lambda x: (x.get("pinned", False), str(x.get("updated_at") or x.get("created_at") or "")), reverse=True)
    archived.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
    return [*active, *archived]


def load_all_threads(config: FlowForgeConfig) -> dict[str, Any]:
    """Load merged chat + Ra project threads with unified registry metadata."""
    ra_reg = load_threads_registry(config.threads_file)
    ra_threads = [
        {
            **item,
            "registry": "ra",
            "title": item["name"],
            "pinned": False,
            "archived": False,
            "updated_at": item.get("created_at"),
            "custom_cwd": False,
            "session_pending": False,
        }
        for item in ra_reg.get("threads", [])
    ]
    chat_threads = load_chats_registry(config)
    return {
        "path": ra_reg.get("path"),
        "exists": ra_reg.get("exists", False),
        "schema_version": ra_reg.get("schema_version", 2),
        "updated_at": ra_reg.get("updated_at"),
        "error": ra_reg.get("error"),
        "threads": [*chat_threads, *ra_threads],
        "chat_count": sum(t["registry"] == "chat" for t in chat_threads),
        "ra_count": len(ra_threads),
    }


def resolve_any_thread_entry(config: FlowForgeConfig, identifier: str) -> dict[str, Any] | None:
    """Resolve a thread across Ra registry first, then isolated General Chat registry."""
    if not identifier:
        return None
    ra_hit = resolve_thread_entry(config.threads_file, identifier)
    if ra_hit is not None:
        return {
            **ra_hit,
            "registry": "ra",
            "title": ra_hit["name"],
            "pinned": False,
            "archived": False,
            "updated_at": ra_hit.get("created_at"),
            "custom_cwd": False,
            "session_pending": False,
        }
    for item in load_chats_registry(config):
        if item["name"] == identifier or item["conversation_id"] == identifier:
            return item
        bindings = item.get("bindings") or {}
        if isinstance(bindings, dict):
            for b in bindings.values():
                if isinstance(b, dict) and b.get("session_id") == identifier:
                    return item
    return None


def create_chat_thread(
    config: FlowForgeConfig,
    *,
    title: str | None = None,
    first_prompt: str | None = None,
    harness: str | None = None,
    cwd: str | None = None,
    build: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a new isolated multi-harness General Chat thread."""
    now_dt = datetime.now(config.timezone)
    stamp = now_dt.strftime("%Y%m%d-%H%M%S")
    now_iso = now_dt.isoformat(timespec="seconds")
    chat_id = f"chat-{stamp}-{uuid4().hex[:6]}"

    eff_harness = (harness or "agy").strip().lower() or "agy"
    hcfg_path = ensure_chat_harness_config(config)
    root = chats_root_for_config(config)

    if isinstance(cwd, str) and cwd.strip():
        cwd_path = Path(cwd.strip()).expanduser().resolve()
        if not cwd_path.is_dir():
            raise ValueError(f"指定的本地目录不存在：{cwd_path}")
        custom_cwd = True
    else:
        cwd_path = (root / "workspaces" / chat_id).resolve()
        cwd_path.mkdir(parents=True, exist_ok=True)
        custom_cwd = False

    clean_title = str(title or "").strip() or derive_chat_title(first_prompt)
    ledger_path = (root / "ledgers" / f"{chat_id}.jsonl").resolve()

    # Write the classification before making the registry entry visible to other requests.
    _update_chat_meta_record(
        config, chat_id, title=clean_title, pinned=False, archived=False,
        updated_at=now_iso, custom_cwd=custom_cwd, **({"build": build} if build else {}),
    )
    if eff_harness != "agy" and (is_ra_enabled(config) or build) and hcfg_path is not None:
        run_ra_thread_json(
            config,
            ["init", chat_id, "--thread-type", "chat", "--harness", eff_harness, "--cwd", str(cwd_path)],
            harness_config_override=hcfg_path,
        )
    else:
        with _CHAT_IO_LOCK:
            doc = _read_raw_chats_doc(config)
            doc["schema_version"] = 2
            doc["updated_at"] = now_iso
            doc["threads"].append(
                {
                    "name": chat_id,
                    "thread_type": "chat",
                    "group": None,
                    "conversation_id": chat_id,
                    "cwd": str(cwd_path),
                    "plans_md": None,
                    "plans_js": None,
                    "created_at": now_iso,
                    "active_harness": eff_harness,
                    "ledger_file": str(ledger_path),
                    "bindings": {},
                }
            )
            _atomic_write_json(chats_registry_file(config), doc)

    created = resolve_any_thread_entry(config, chat_id)
    assert created is not None
    return created


def bind_initial_agy_session(
    config: FlowForgeConfig,
    chat_id: str,
    agy_session_id: str,
) -> dict[str, Any] | None:
    """Bind the real AGY UUID onto a newly materialized AGY general chat after Turn 1."""
    clean_sid = validate_conversation_id(agy_session_id)
    now_iso = datetime.now(config.timezone).isoformat(timespec="seconds")
    updated = False
    with _CHAT_IO_LOCK:
        doc = _read_raw_chats_doc(config)
        for item in doc.get("threads", []):
            if not isinstance(item, dict) or item.get("name") != chat_id:
                continue
            bindings = item.get("bindings")
            if not isinstance(bindings, dict):
                bindings = {}
                item["bindings"] = bindings
            bindings["agy"] = {
                "session_id": clean_sid,
                "native_path": "",
                "synced_up_to_seq": 0,
                "native_cursor": {},
                "injected_keys": [],
                "pending_delta_from_seq": None,
            }
            if item.get("active_harness", "agy") == "agy":
                item["conversation_id"] = clean_sid
            doc["updated_at"] = now_iso
            _atomic_write_json(chats_registry_file(config), doc)
            updated = True
            break
    if not updated:
        return None
    touch_chat_updated_at(config, chat_id)
    return resolve_any_thread_entry(config, chat_id)


def update_chat_meta(
    config: FlowForgeConfig,
    chat_id: str,
    *,
    title: str | None = None,
    pinned: bool | None = None,
    archived: bool | None = None,
) -> dict[str, Any]:
    """Update UI metadata (title/pinned/archived) for an existing General Chat."""
    entry = resolve_any_thread_entry(config, chat_id)
    if entry is None or entry.get("registry") != "chat":
        raise FileNotFoundError(f"找不到普通对话：{chat_id}")

    key = entry["name"]
    rec = {}
    if title is not None:
        cleaned = str(title).strip()
        if not cleaned:
            raise ValueError("对话标题不能为空。")
        rec["title"] = cleaned[:80]
    if pinned is not None:
        rec["pinned"] = bool(pinned)
    if archived is not None:
        rec["archived"] = bool(archived)
    _update_chat_meta_record(config, key, **rec)

    refreshed = resolve_any_thread_entry(config, key)
    assert refreshed is not None
    return refreshed


def touch_chat_updated_at(config: FlowForgeConfig, chat_id: str) -> None:
    """Bump `updated_at` timestamp for sorting recently active chats first."""
    _update_chat_meta_record(config, chat_id, updated_at=datetime.now(config.timezone).isoformat(timespec="seconds"))


def fork_chat_thread(
    config: FlowForgeConfig,
    source_chat_id: str,
    *,
    up_to_seq: int,
    title: str | None = None,
    cwd_mode: str = "auto",
) -> dict[str, Any]:
    """Fork an existing General Chat thread after `up_to_seq` into a brand-new General Chat."""
    from flowforge.ra_bridge import switch_thread as ra_switch_thread
    from flowforge.web.checkpoints import materialize_tree_to_dir
    from flowforge.web.traces import copy_traces_for_fork, traces_dir_for_config

    source = resolve_any_thread_entry(config, source_chat_id)
    if source is None or source.get("registry") != "chat":
        raise ValueError("仅支持对普通对话执行分叉。")

    ledger_raw = source.get("ledger_file")
    src_ledger = Path(ledger_raw) if isinstance(ledger_raw, str) and ledger_raw else None
    all_turns: list[dict[str, Any]] = []
    if src_ledger and src_ledger.is_file():
        for line in src_ledger.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                all_turns.append(json.loads(s))
            except json.JSONDecodeError:
                continue
    all_turns.sort(key=lambda t: int(t.get("seq", 0)))
    max_seq = int(all_turns[-1].get("seq", 0)) if all_turns else 0
    if up_to_seq < 1 or up_to_seq > max_seq:
        raise ValueError(f"分叉轮次 seq={up_to_seq} 超出有效范围 (1–{max_seq})。")

    kept_turns = [t for t in all_turns if int(t.get("seq", 0)) <= up_to_seq]

    now_dt = datetime.now(config.timezone)
    stamp = now_dt.strftime("%Y%m%d-%H%M%S")
    now_iso = now_dt.isoformat(timespec="seconds")
    new_chat_id = f"chat-{stamp}-{uuid4().hex[:6]}"

    root = chats_root_for_config(config)
    hcfg_path = ensure_chat_harness_config(config)
    src_cwd = Path(source["cwd"]).expanduser().resolve()

    if cwd_mode == "empty":
        dest_cwd = (root / "workspaces" / new_chat_id).resolve()
        dest_cwd.mkdir(parents=True, exist_ok=True)
        custom_cwd = False
    elif source.get("custom_cwd"):
        dest_cwd = src_cwd
        if not dest_cwd.is_dir():
            raise ValueError(f"源对话绑定的本地目录不存在：{dest_cwd}")
        custom_cwd = True
    else:
        dest_cwd = (root / "workspaces" / new_chat_id).resolve()
        custom_cwd = False
        materialize_tree_to_dir(config, source["name"], src_cwd, up_to_seq, dest_cwd)

    new_ledger = (root / "ledgers" / f"{new_chat_id}.jsonl").resolve()
    new_ledger.parent.mkdir(parents=True, exist_ok=True)
    new_ledger.write_text(
        "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in kept_turns),
        encoding="utf-8",
        newline="\n",
    )

    eff_harness = str(source.get("active_harness") or "agy").strip().lower() or "agy"
    src_title = str(source.get("title") or source["name"]).strip()
    clean_title = str(title or "").strip()[:80] or f"{src_title[:68]} (分支)"

    with _CHAT_IO_LOCK:
        doc = _read_raw_chats_doc(config)
        doc["schema_version"] = 2
        doc["updated_at"] = now_iso
        doc["threads"].append(
            {
                "name": new_chat_id,
                "thread_type": "chat",
                "group": None,
                "conversation_id": new_chat_id,
                "cwd": str(dest_cwd),
                "plans_md": None,
                "plans_js": None,
                "created_at": now_iso,
                "active_harness": eff_harness,
                "ledger_file": str(new_ledger),
                "bindings": {},
            }
        )
        _atomic_write_json(chats_registry_file(config), doc)

    if eff_harness != "agy" and is_ra_enabled(config) and hcfg_path is not None:
        ra_switch_thread(
            config,
            new_chat_id,
            eff_harness,
            eager=False,
            harness_config_override=hcfg_path,
        )

    try:
        copy_traces_for_fork(
            traces_dir_for_config(config),
            src_thread_name=source["name"],
            dst_thread_name=new_chat_id,
            kept_turns=kept_turns,
        )
    except Exception:
        pass

    try:
        from flowforge.skills import copy_session_skill_prefs

        copy_session_skill_prefs(config, f"thread:{source['name']}", f"thread:{new_chat_id}")
    except Exception:
        pass

    _update_chat_meta_record(
        config, new_chat_id, title=clean_title, pinned=False, archived=False, updated_at=now_iso,
        custom_cwd=custom_cwd, forked_from={"chat_id": source["name"], "seq": int(up_to_seq)},
    )

    created = resolve_any_thread_entry(config, new_chat_id)
    assert created is not None
    return created
