"""Bridge between FlowForge-agy Chat Workbench and remote-agy-admin (`ra-thread`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from flowforge.config import FlowForgeConfig

CODEX_SUPPORTED_EFFORTS = ["low", "medium", "high", "xhigh"]


def resolve_ra_paths(config: FlowForgeConfig) -> tuple[Path | None, Path | None]:
    """Return (harnesses_config_path, ra_thread_bin_path) via explicit config or auto-discovery."""
    hcfg = config.ra_harness_config
    tbin = config.ra_thread_bin
    if config.threads_file is not None:
        admin_root = Path(config.threads_file).expanduser().resolve().parent
        if hcfg is None:
            for cand in (admin_root / "harnesses.json", admin_root / "harnesses.example.json"):
                if cand.is_file():
                    hcfg = cand
                    break
        if tbin is None:
            cand_bin = admin_root / "scripts" / "ra-thread"
            if cand_bin.is_file():
                tbin = cand_bin
    return hcfg, tbin


def load_ra_config_data(config: FlowForgeConfig) -> dict[str, Any] | None:
    hcfg, _ = resolve_ra_paths(config)
    if hcfg is None or not hcfg.is_file():
        return None
    try:
        data = json.loads(hcfg.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _is_custom_stub_ra_bin(tbin: Path | None) -> bool:
    """Detect if tests explicitly supplied a mock ra-thread script (otherwise run absorbed ledger in-process)."""
    if tbin is None or not tbin.is_file():
        return False
    try:
        head = tbin.read_text(encoding="utf-8", errors="ignore")[:512]
        # The real production ra-thread delegates straight to ra_thread.cli.main
        if "ra_thread.cli" in head or "flowforge.ledger" in head:
            return False
        return True
    except OSError:
        return False


def is_ra_enabled(config: FlowForgeConfig) -> bool:
    hcfg, _tbin = resolve_ra_paths(config)
    return bool(hcfg and hcfg.is_file())


def available_harnesses(config: FlowForgeConfig) -> list[str]:
    data = load_ra_config_data(config)
    if data and isinstance(data.get("profiles"), dict):
        return list(data["profiles"].keys())
    return ["agy"]


def _ra_subprocess_env(config: FlowForgeConfig) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin:{env.get('PATH', '')}"
    data = load_ra_config_data(config)
    if data and isinstance(data.get("profiles"), dict):
        cx = data["profiles"].get("codex")
        if isinstance(cx, dict) and cx.get("codex_home") and "CODEX_HOME" not in env:
            env["CODEX_HOME"] = str(Path(str(cx["codex_home"])).expanduser().resolve())
    return env


def run_ra_thread_json(
    config: FlowForgeConfig,
    args: list[str],
    *,
    timeout: float = 120.0,
    harness_config_override: Path | None = None,
) -> dict[str, Any]:
    hcfg, tbin = resolve_ra_paths(config)
    if harness_config_override is not None:
        hcfg = Path(harness_config_override).expanduser().resolve()

    # Stage 2: run absorbed flowforge.ledger in-process (zero subprocess overhead) unless a test overrides with a stub
    if not _is_custom_stub_ra_bin(tbin):
        from flowforge.ledger.service import run_ledger_json_inprocess

        env_ov: dict[str, str] = {}
        data = load_ra_config_data(config)
        if data and isinstance(data.get("profiles"), dict):
            cx = data["profiles"].get("codex")
            if isinstance(cx, dict) and cx.get("codex_home") and "CODEX_HOME" not in os.environ:
                env_ov["CODEX_HOME"] = str(Path(str(cx["codex_home"])).expanduser().resolve())
        return run_ledger_json_inprocess(args, harness_config=hcfg, env_overrides=env_ov or None)

    assert tbin is not None
    cmd = [sys.executable, str(tbin)]
    if hcfg is not None and hcfg.is_file():
        cmd.extend(["--config", str(hcfg)])
    cmd.append("--json")
    cmd.extend(args)

    res = subprocess.run(
        cmd,
        env=_ra_subprocess_env(config),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"ra-thread {' '.join(args)} 失败 (rc={res.returncode}): {detail[:400]}")
    out = res.stdout.strip().splitlines()
    for line in reversed(out):
        s = line.strip()
        if s.startswith("{"):
            return json.loads(s)
    raise RuntimeError(f"ra-thread 未返回合法 JSON 输出: {(res.stdout or '')[:300]}")


def switch_thread(
    config: FlowForgeConfig,
    thread_name: str,
    target_harness: str,
    *,
    eager: bool = False,
    harness_config_override: Path | None = None,
) -> dict[str, Any]:
    args = ["switch", thread_name, target_harness]
    if eager:
        args.append("--eager")
    return run_ra_thread_json(config, args, harness_config_override=harness_config_override)


def sync_thread(
    config: FlowForgeConfig,
    thread_name: str,
    *,
    from_harness: str | None = None,
    harness_config_override: Path | None = None,
) -> dict[str, Any]:
    args = ["sync", thread_name]
    if from_harness:
        args.extend(["--from", from_harness])
    return run_ra_thread_json(config, args, harness_config_override=harness_config_override)


def append_thread_summary(
    config: AppConfig,
    project: str,
    *,
    title: str,
    summary: str | None = None,
    summary_file: str | Path | None = None,
    origin_harness: str = "teamwork-archive",
    eager: bool = False,
    no_push: bool = False,
    harness_config_override: str | Path | None = None,
) -> dict[str, Any]:
    """Append a War Room squash-merge summary turn into a main thread ledger."""
    args: list[str] = ["append-summary", project, "--title", title, "--origin-harness", origin_harness]
    if summary_file is not None and str(summary_file).strip():
        args.extend(["--summary-file", str(summary_file)])
    elif summary is not None and str(summary).strip():
        args.extend(["--summary", str(summary)])
    else:
        raise ValueError("summary or summary_file is required")
    if eager:
        args.append("--eager")
    if no_push:
        args.append("--no-push")
    return run_ra_thread_json(config, args, harness_config_override=harness_config_override)


def rewind_thread(
    config: FlowForgeConfig,
    thread_name: str,
    to_seq: int,
    *,
    eager: bool = False,
    harness_config_override: Path | None = None,
) -> dict[str, Any]:
    args = ["rewind", thread_name, "--to-seq", str(int(to_seq))]
    if eager:
        args.append("--eager")
    return run_ra_thread_json(config, args, harness_config_override=harness_config_override)


def get_open_tui_command(
    config: FlowForgeConfig,
    thread_entry: dict[str, Any] | None,
    *,
    conversation_id: str,
    harness: str | None = None,
    harness_config_override: Path | None = None,
) -> dict[str, Any]:
    if thread_entry and is_ra_enabled(config):
        target = harness or str(thread_entry.get("active_harness") or "agy")
        if thread_entry.get("session_pending") and target == "agy":
            cwd = thread_entry.get("cwd") or "."
            _, tbin = resolve_ra_paths(config)
            hcfg_flag = (
                f"--config {harness_config_override} "
                if harness_config_override is not None
                else ""
            )
            open_cmd = f"{tbin} {hcfg_flag}open {thread_entry['name']} agy".strip() if tbin else ""
            return {
                "command": open_cmd or f"cd {cwd} && agy",
                "open_command": open_cmd,
                "native_tui_command": f"cd {cwd} && agy",
                "harness": "agy",
                "note": "当前 AGY 处于待激活状态，发一条消息即自动注入历史并激活；或直接运行此命令立即同步历史并打开 TUI。",
            }
        res = run_ra_thread_json(
            config,
            ["open", thread_entry["name"], target, "--dry-run"],
            timeout=15.0,
            harness_config_override=harness_config_override,
        )
        return {
            "command": res.get("open_command") or res.get("native_tui_command") or "",
            "open_command": res.get("open_command") or "",
            "native_tui_command": res.get("native_tui_command") or "",
            "harness": target,
        }
    cwd = (thread_entry or {}).get("cwd") or "."
    return {
        "command": f"cd {cwd} && agy --conversation {conversation_id}",
        "open_command": "",
        "native_tui_command": f"cd {cwd} && agy --conversation {conversation_id}",
        "harness": "agy",
    }


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, str] = {}
    for ln in lines[1:end_idx]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            meta[k.strip()] = v.strip().strip("\"'")
    return meta, "\n".join(lines[end_idx + 1 :]).lstrip("\n")


def collect_r1_instructions_for_cwd(
    config: FlowForgeConfig,
    cwd: Path,
    *,
    allow_workspace_fallback: bool = True,
) -> str:
    """Resolve enclosing .agents/rules/ from cwd upward and join trigger=always_on bodies."""
    cur = cwd.expanduser().resolve()
    if cur.is_file():
        cur = cur.parent
    rules_root: Path | None = None
    for candidate in (cur, *cur.parents):
        if (candidate / ".agents" / "rules").is_dir():
            rules_root = candidate
            break
        if (candidate / ".git").exists():
            break
    if rules_root is None and allow_workspace_fallback:
        data = load_ra_config_data(config)
        if data and data.get("workspace_root"):
            base = Path(str((resolve_ra_paths(config)[0] or Path(".")).parent))
            ws = Path(os.path.expanduser(str(data["workspace_root"])))
            rules_root = ws if ws.is_absolute() else (base / ws).resolve()
    if rules_root is None or not (rules_root / ".agents" / "rules").is_dir():
        return ""
    blocks: list[str] = []
    for rf in sorted((rules_root / ".agents" / "rules").glob("*.md")):
        meta, body = _parse_frontmatter(rf.read_text(encoding="utf-8"))
        if meta.get("trigger") == "always_on" and body.strip():
            blocks.append(f"<!-- always_on rule: {rf.name} -->\n{body.strip()}")
    return "\n\n".join(blocks)


def _read_ledger_turns(ledger_file: Path) -> list[dict[str, Any]]:
    if not ledger_file.is_file():
        return []
    turns: list[dict[str, Any]] = []
    for line in ledger_file.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            turns.append(json.loads(s))
        except json.JSONDecodeError:
            continue
    turns.sort(key=lambda t: int(t.get("seq", 0)))
    return turns


def append_turn_outcome_to_ledger(
    ledger_file: Path,
    *,
    origin_harness: str,
    user_text: str,
    assistant_text: str = "",
    status: str = "interrupted",
    error: str | None = None,
    tool_summary: str = "",
    tool_evidence: list[dict[str, Any]] | None = None,
    turn_id: str | None = None,
    token_usage: dict[str, Any] | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    """Atomically append an interrupted or failed turn into CanonicalLedger without polluting assistant_text (D1)."""
    from datetime import datetime, timezone
    import fcntl
    from uuid import uuid4

    ledger_path = Path(ledger_file).expanduser().resolve()
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = ledger_path.parent / ".locks" / f"{ledger_path.stem}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        existing = _read_ledger_turns(ledger_path)
        next_seq = (int(existing[-1].get("seq", 0)) if existing else 0) + 1
        rec: dict[str, Any] = {
            "seq": next_seq,
            "turn_id": str(turn_id or uuid4()),
            "origin_harness": str(origin_harness or "unknown"),
            "ts": str(ts or datetime.now(timezone.utc).isoformat(timespec="seconds")),
            "user_text": str(user_text or "").strip(),
            "assistant_text": str(assistant_text or "").strip(),
            "status": str(status or "interrupted"),
            "error": str(error).strip() if error else None,
            "tool_summary": str(tool_summary or "").strip(),
            "tool_evidence": list(tool_evidence or []),
            "token_usage": dict(token_usage) if isinstance(token_usage, dict) else None,
            "native_refs": {},
        }
        with open(ledger_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return rec
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def format_tool_evidence_lines(evidence: list[dict[str, Any]] | None) -> list[str]:
    """Render structured D2 key evidence (changed files + command exit codes / error tails)."""
    if not isinstance(evidence, list) or not evidence:
        return []
    lines: list[str] = []
    for ev in evidence[:20]:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        if kind == "file_change":
            path = str(ev.get("path") or "")
            add_n = ev.get("added")
            del_n = ev.get("deleted")
            delta = f" (+{add_n}/-{del_n})" if (add_n is not None or del_n is not None) else ""
            lines.append(f"  - 文件改动: {path}{delta}")
        elif kind == "command":
            cmd = str(ev.get("command") or "")[:160]
            rc = ev.get("exit_code")
            rc_str = f"exit={rc}" if rc is not None else str(ev.get("state") or "done")
            tail = str(ev.get("error_tail") or "").strip()
            line = f"  - 命令: `{cmd}` ({rc_str})"
            if tail:
                line += f" | 尾部输出: {tail[:300]}"
            lines.append(line)
    return lines


def load_canonical_turns_as_ffa(ledger_file: Path, conversation_id: str) -> list[dict[str, Any]]:
    """Map Ra CanonicalLedger records into FFa ConversationTurn-compatible dicts for chat_workbench.js."""
    raw_turns = _read_ledger_turns(ledger_file)
    items: list[dict[str, Any]] = []
    for idx, t in enumerate(raw_turns):
        seq = int(t.get("seq", idx + 1))
        origin = str(t.get("origin_harness") or "unknown")
        ts = str(t.get("ts") or "")
        u_text = str(t.get("user_text") or "")
        a_text = str(t.get("assistant_text") or "")
        turn_status = str(t.get("status") or "completed").strip().lower()
        turn_error = str(t.get("error") or "").strip() or None
        tool_sum = str(t.get("tool_summary") or "").strip()
        tool_evidence = t.get("tool_evidence") if isinstance(t.get("tool_evidence"), list) else []
        tool_calls = (
            [{"name": part.strip(), "summary": part.strip()} for part in tool_sum.split(";") if part.strip()]
            if tool_sum
            else []
        )
        ui_status = (
            "INTERRUPTED"
            if turn_status in ("interrupted", "interrupted_or_unknown")
            else ("ERROR" if turn_status == "failed" else "DONE")
        )
        ui_outcome = (
            "interrupted"
            if turn_status in ("interrupted", "interrupted_or_unknown")
            else ("failed" if turn_status == "failed" else "ok")
        )
        items.append(
            {
                "conversation_id": conversation_id,
                "turn_index": idx,
                "seq": seq,
                "turn_id": str(t.get("turn_id") or f"seq-{seq}"),
                "source": origin,
                "origin_harness": origin,
                "invocation_id": str(t.get("turn_id") or ""),
                "invocation_outcome": ui_outcome,
                "status": ui_status,
                "turn_status": turn_status,
                "error": turn_error,
                "started_at": ts,
                "completed_at": ts,
                "step_indices": [seq],
                "tool_summary": tool_sum,
                "tool_evidence": tool_evidence,
                "token_usage": t.get("token_usage") if isinstance(t.get("token_usage"), dict) else None,
                "inputs": [
                    {
                        "step_index": seq,
                        "transcript_source": origin,
                        "text": u_text,
                        "raw_content": u_text,
                        "created_at": ts,
                    }
                ],
                "outputs": [
                    {
                        "step_index": seq,
                        "step_type": "PLANNER_RESPONSE",
                        "status": ui_status,
                        "text": a_text,
                        "model": origin,
                        "tool_calls": tool_calls,
                        "error": turn_error,
                        "created_at": ts,
                    }
                ],
            }
        )
    return items


def build_pending_agy_prompt(ledger_file: Path, pending_from_seq: int, user_prompt: str) -> str:
    """Prepend <synced-history-delta> for lazy AGY synchronization with D1 status & D2 key evidence."""
    turns = [t for t in _read_ledger_turns(ledger_file) if int(t.get("seq", 0)) >= int(pending_from_seq)]
    if not turns:
        return user_prompt

    # D3: High-cap verbatim first; when oversized, preserve Turn 1 + recent 12 turns verbatim
    total_chars = sum(len(str(t.get("user_text", ""))) + len(str(t.get("assistant_text", ""))) for t in turns)
    if len(turns) > 30 or total_chars > 120_000:
        first_turn = turns[0]
        keep_tail = 12
        if len(turns) > keep_tail + 1:
            middle = turns[1:-keep_tail]
            tail = turns[-keep_tail:]
            bullets = []
            for t in middle:
                st_tag = f" [{t.get('status')}]" if t.get("status") not in (None, "", "completed") else ""
                bullets.append(
                    f"- [seq {t.get('seq')}{st_tag}] U: {str(t.get('user_text', '')).replace(chr(10), ' ')[:140]} -> "
                    f"A: {str(t.get('assistant_text', '')).replace(chr(10), ' ')[:180]}"
                )
            summary_rec = {
                "seq": f"{middle[0].get('seq')}–{middle[-1].get('seq')}",
                "origin_harness": "summary",
                "status": "completed",
                "user_text": f"（中段跨平台历史结构化摘要；如需原文细节可按需只读查阅账本 {ledger_file}）",
                "assistant_text": "\n".join(bullets),
                "tool_summary": "",
                "tool_evidence": [],
            }
            turns = [first_turn, summary_rec, *tail]

    lines = ["<synced-history-delta>"]
    for t in turns:
        st = str(t.get("status") or "completed").strip().lower()
        st_note = ""
        if st in ("interrupted", "interrupted_or_unknown"):
            st_note = " [状态: 未完成/已中断，仅供参考和收拾残局]"
        elif st == "failed":
            err_snip = str(t.get("error") or "").replace("\n", " ")[:180]
            st_note = f" [状态: 执行失败{f'; 原因: {err_snip}' if err_snip else ''}]"
        lines.append(f"### Turn {t.get('seq')} ({t.get('origin_harness', 'unknown')}){st_note}")
        lines.append(f"User: {str(t.get('user_text', '')).strip()}")
        a_body = str(t.get("assistant_text", "")).strip()
        ev_lines = format_tool_evidence_lines(t.get("tool_evidence"))
        if ev_lines:
            ev_block = "[关键行动证据]\n" + "\n".join(ev_lines)
            a_body = f"{a_body}\n{ev_block}" if a_body else ev_block
        else:
            tsum = str(t.get("tool_summary", "")).strip()
            if tsum:
                a_body = f"{a_body}\n[执行摘要: {tsum}]" if a_body else f"[执行摘要: {tsum}]"
        if not a_body and st != "completed":
            a_body = "(该轮在生成最终回复前被中断或失败)"
        lines.append(f"Assistant: {a_body}")
    lines.append("</synced-history-delta>")
    return "\n".join(lines) + "\n\n" + user_prompt


def list_models_for_harness(config: FlowForgeConfig, harness: str) -> dict[str, Any]:
    h = (harness or "agy").strip().lower()
    if h == "agy":
        from flowforge.web.agy_info import list_models as list_agy_models

        res = list_agy_models(config)
        res["harness"] = "agy"
        res["supported_efforts"] = []
        return res

    data = load_ra_config_data(config) or {}
    profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
    prof = profiles.get(h) if isinstance(profiles.get(h), dict) else {}

    if h == "codex" or prof.get("driver") == "codex":
        codex_home = Path(
            os.environ.get("CODEX_HOME") or os.path.expanduser(str(prof.get("codex_home", "~/.codex")))
        ).resolve()
        cfg_file = codex_home / "config.toml"
        default_model = prof.get("default_model")
        if not default_model and cfg_file.is_file():
            try:
                parsed = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(parsed.get("model"), str):
                    default_model = parsed["model"]
            except Exception:
                pass

        items: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        catalog_path = codex_home / "opencodex-catalog.json"
        if not catalog_path.is_file() and cfg_file.is_file():
            try:
                parsed = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
                mcj = parsed.get("model_catalog_json")
                if isinstance(mcj, str) and mcj:
                    cand = Path(mcj)
                    catalog_path = cand if cand.is_absolute() else codex_home / cand
            except Exception:
                pass
        if catalog_path.is_file():
            try:
                cat = json.loads(catalog_path.read_text(encoding="utf-8"))
                raw_models = cat.get("models") if isinstance(cat, dict) else cat
                if isinstance(raw_models, list):
                    for m in raw_models:
                        if not isinstance(m, dict):
                            continue
                        slug = m.get("slug") or m.get("id")
                        if not isinstance(slug, str) or not slug or slug in seen_ids:
                            continue
                        seen_ids.add(slug)
                        label = str(m.get("display_name") or slug)
                        items.append(
                            {
                                "slug": slug,
                                "id": slug,
                                "label": label if label != slug else slug,
                            }
                        )
            except Exception:
                pass
        if default_model and default_model not in seen_ids:
            items.insert(0, {"slug": str(default_model), "id": str(default_model), "label": str(default_model)})
        return {
            "harness": h,
            "items": items,
            "default_model": default_model,
            "supported_efforts": list(CODEX_SUPPORTED_EFFORTS),
            "error": None,
        }

    # Claude / Kimi / DeepSeek / generic
    default_model = prof.get("default_model")
    items = (
        [{"slug": str(default_model), "id": str(default_model), "label": str(default_model)}]
        if default_model
        else []
    )
    return {
        "harness": h,
        "items": items,
        "default_model": default_model,
        "supported_efforts": [],
        "free_text": True,
        "error": None,
    }
