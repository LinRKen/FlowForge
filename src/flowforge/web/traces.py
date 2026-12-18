"""Persistent per-turn process trace aggregator and hydrator for FlowForge-agy (Plan B)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from flowforge.config import FlowForgeConfig

_TRACE_IO_LOCK = threading.Lock()
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_CMD_CHARS = 2000
_MAX_THOUGHT_CHARS = 4000
_MAX_SCALAR_CHARS = 240
_KEEP_PARAM_KEYS = (
    "Path",
    "TargetFile",
    "AbsolutePath",
    "FilePath",
    "SearchPath",
    "DirectoryPath",
    "file_path",
    "path",
    "StartLine",
    "EndLine",
    "offset",
    "limit",
    "Query",
    "Pattern",
    "pattern",
    "query",
    "toolSummary",
    "description",
    "CommandLine",
    "command",
)


def traces_dir_for_config(config: FlowForgeConfig) -> Path:
    """Return directory path storing per-thread persistent turn traces."""
    return (config.runs_dir.expanduser().resolve().parent / "traces").resolve()


def _trace_file_path(traces_dir: Path, key: str) -> Path:
    safe = _SAFE_KEY_RE.sub("_", str(key or "")).strip("._-") or "unknown"
    return traces_dir / f"{safe}.jsonl"


def _count_lines(s: Any) -> int:
    if s is None or s == "":
        return 0
    return len(str(s).splitlines()) or 1


def compute_diff_counts(params: dict[str, Any]) -> tuple[int, int] | None:
    """Compute (added_lines, deleted_lines) from normalized or raw tool parameters."""
    if not isinstance(params, dict):
        return None
    if params.get("DiffAdd") is not None or params.get("DiffDel") is not None:
        try:
            add = int(params.get("DiffAdd") or 0)
            delete = int(params.get("DiffDel") or 0)
            return (max(0, add), max(0, delete))
        except (TypeError, ValueError):
            pass

    edits = params.get("Edits")
    if isinstance(edits, list) and edits:
        add = 0
        delete = 0
        for ed in edits:
            if not isinstance(ed, dict):
                continue
            add += _count_lines(ed.get("Replacement"))
            delete += _count_lines(ed.get("Target"))
        return (add, delete)

    for r_key, t_key in (
        ("Replacement", "Target"),
        ("ReplacementContent", "TargetContent"),
        ("new_string", "old_string"),
    ):
        if isinstance(params.get(r_key), str) or isinstance(params.get(t_key), str):
            return (_count_lines(params.get(r_key)), _count_lines(params.get(t_key)))

    if isinstance(params.get("Content"), str) and not params.get("Target"):
        return (_count_lines(params.get("Content")), 0)
    if isinstance(params.get("content"), str) and not params.get("old_string"):
        return (_count_lines(params.get("content")), 0)
    return None


def compact_tool_params(tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Keep compact metadata and precomputed diff counts, stripping large code payloads."""
    if not isinstance(params, dict):
        return {}
    out: dict[str, Any] = {}
    for k in _KEEP_PARAM_KEYS:
        val = params.get(k)
        if val is None or val == "":
            continue
        if k in ("CommandLine", "command"):
            out[k] = str(val)[:_MAX_CMD_CHARS]
        elif isinstance(val, (str, int, float, bool)):
            out[k] = val if not isinstance(val, str) else val[:400]

    diff = compute_diff_counts(params)
    if diff is not None:
        out["DiffAdd"], out["DiffDel"] = diff

    if not out:
        kept = 0
        for k, v in params.items():
            if k in ("Target", "Replacement", "TargetContent", "ReplacementContent", "Content", "Edits", "old_string", "new_string", "content", "edits"):
                continue
            if isinstance(v, (str, int, float, bool)):
                out[str(k)] = v[:_MAX_SCALAR_CHARS] if isinstance(v, str) else v
                kept += 1
                if kept >= 8:
                    break
    return out


def normalize_checklist(raw_steps: Any) -> list[dict[str, str]]:
    """Normalize checklist steps from AGY update_steps, Claude TodoWrite, or Codex todo_list."""
    if not isinstance(raw_steps, list):
        return []
    status_map = {
        "done": "done",
        "completed": "done",
        "in_progress": "in_progress",
        "active": "in_progress",
        "pending": "pending",
        "failed": "failed",
        "error": "failed",
        "skipped": "skipped",
    }
    items: list[dict[str, str]] = []
    for raw in raw_steps:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or raw.get("content") or raw.get("step") or raw.get("text") or raw.get("activeForm") or "").strip()
        if not title:
            continue
        if raw.get("completed") is True:
            st = "done"
        else:
            st = status_map.get(str(raw.get("status") or "pending").strip().lower(), "pending")
        items.append({"title": title, "status": st})
    return items


class TurnTraceCollector:
    """Collect normalized checklist, focus, thought, and tool steps during one turn."""

    def __init__(
        self,
        *,
        trace_id: str,
        conversation_id: str,
        harness: str,
        prompt: str,
        thread_name: str | None = None,
        started_at: str | None = None,
    ) -> None:
        self.trace_id = trace_id
        self.conversation_id = conversation_id
        self.harness = harness
        self.prompt = prompt
        self.thread_name = thread_name
        self.started_at = started_at
        self.checklist: list[dict[str, str]] = []
        self.focus: str | None = None
        self.steps: list[dict[str, Any]] = []
        self._step_pos: dict[str, int] = {}
        self.raw_events: list[dict[str, Any]] = []
        self._ssh_seen: bool = False

    def _upsert_step(self, key: str, payload: dict[str, Any]) -> None:
        pos = self._step_pos.get(key)
        if pos is None:
            self._step_pos[key] = len(self.steps)
            self.steps.append(payload)
            return
        cur = self.steps[pos]
        merged = {**cur, **payload}
        if cur.get("kind") == "tool" and payload.get("kind") == "tool":
            prev_params = cur.get("params") if isinstance(cur.get("params"), dict) else {}
            new_params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            if prev_params and not new_params:
                merged["params"] = prev_params
            elif prev_params and new_params:
                merged["params"] = {**prev_params, **new_params}
        self.steps[pos] = merged

    def ingest_event(self, ev: dict[str, Any]) -> None:
        """Ingest one inner runner event (`{\"event\": \"step_update\", ...}`)."""
        if not isinstance(ev, dict):
            return
        self.raw_events.append(ev)
        if ev.get("event") != "step_update":
            return
        su = ev.get("step_update")
        if not isinstance(su, dict):
            return
        st = su.get("step_type")

        if st == "checklist":
            normalized = normalize_checklist(su.get("steps"))
            if normalized or isinstance(su.get("steps"), list):
                self.checklist = normalized
            return

        if st == "focus":
            foc = str(su.get("focus") or "").strip()
            if foc:
                self.focus = foc
            return

        if st == "commentary":
            raw_txt = su.get("text")
            txt = str(raw_txt).strip()[:2000] if isinstance(raw_txt, str) and raw_txt.strip() else ""
            if txt:
                raw_idx = su.get("step_index")
                key = f"commentary:{raw_idx if raw_idx is not None else len(self.steps)}"
                self._upsert_step(
                    key,
                    {
                        "kind": "commentary",
                        "step_index": raw_idx,
                        "text": txt,
                    },
                )
            return

        if st == "thought":
            raw_idx = su.get("step_index")
            key = f"thought:{raw_idx if raw_idx is not None else len(self.steps)}"
            raw_txt = su.get("text")
            txt = str(raw_txt).strip()[:_MAX_THOUGHT_CHARS] if isinstance(raw_txt, str) and raw_txt.strip() else None
            dur_val = su.get("duration_seconds")
            dur = round(float(dur_val), 2) if isinstance(dur_val, (int, float)) else None
            ttok_val = su.get("thinking_tokens")
            ttok = int(ttok_val) if isinstance(ttok_val, (int, float)) else None
            self._upsert_step(
                key,
                {
                    "kind": "thought",
                    "step_index": raw_idx,
                    "duration_seconds": dur,
                    "text": txt,
                    "thinking_tokens": ttok,
                },
            )
            return

        if st == "agent_response":
            if su.get("state") == "DONE":
                usage = su.get("usage") if isinstance(su.get("usage"), dict) else {}
                ttok = usage.get("thinking_tokens")
                dur_val = su.get("duration_seconds")
                if isinstance(ttok, (int, float)) and ttok > 0:
                    sidx = su.get("step_index") if su.get("step_index") is not None else len(self.steps)
                    dur = round(float(dur_val), 2) if isinstance(dur_val, (int, float)) else None
                    self._upsert_step(
                        f"ag-thought:{sidx}",
                        {
                            "kind": "thought",
                            "step_index": f"ag-thought-{sidx}",
                            "duration_seconds": dur,
                            "text": None,
                            "thinking_tokens": int(ttok),
                        },
                    )
            return

        if st == "tool":
            tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            tname = str(su.get("tool_name") or tool_info.get("name") or "tool").strip()
            raw_params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
            norm_name = tname.lower()

            if norm_name == "update_steps":
                normalized = normalize_checklist(raw_params.get("steps"))
                if normalized or isinstance(raw_params.get("steps"), list):
                    self.checklist = normalized
                return

            if norm_name == "update_focus":
                foc = str(raw_params.get("focus") or "").strip()
                if foc:
                    self.focus = foc
                return

            raw_idx = su.get("step_index")
            key = f"tool:{raw_idx if raw_idx is not None else len(self.steps)}"
            dur_val = su.get("duration_seconds")
            dur = round(float(dur_val), 2) if isinstance(dur_val, (int, float)) else None
            compacted = compact_tool_params(tname, raw_params)
            for ck in ("CommandLine", "command"):
                cv = compacted.get(ck)
                if isinstance(cv, str) and re.search(r"\b(?:ssh|scp|rsync)\b", cv, re.IGNORECASE):
                    self._ssh_seen = True
            self._upsert_step(
                key,
                {
                    "kind": "tool",
                    "step_index": raw_idx,
                    "tool_name": tname,
                    "state": str(su.get("state") or "ACTIVE"),
                    "duration_seconds": dur,
                    "params": compacted,
                    "error": str(tool_info.get("error") or su.get("error") or "").strip()[:500] or None,
                    "exit_code": tool_info.get("exit_code") if tool_info.get("exit_code") is not None else su.get("exit_code"),
                },
            )

    def contains_ssh(self) -> bool:
        return bool(self._ssh_seen)

    def extract_tool_evidence(self) -> list[dict[str, Any]]:
        """Extract compact D2 structured evidence: changed files (+a/-d) and commands (exit/error tail)."""
        out: list[dict[str, Any]] = []
        seen_files: dict[str, dict[str, Any]] = {}
        for step in self.steps:
            if step.get("kind") != "tool":
                continue
            tname = str(step.get("tool_name") or "").lower()
            params = step.get("params") if isinstance(step.get("params"), dict) else {}
            if tname in ("edit_file", "write_file", "edit", "multiedit", "write", "replace_file_content", "multi_replace_file_content"):
                fpath = str(params.get("Path") or params.get("TargetFile") or params.get("file_path") or params.get("path") or "").strip()
                if fpath:
                    entry = seen_files.get(fpath)
                    add_n = int(params.get("DiffAdd") or 0)
                    del_n = int(params.get("DiffDel") or 0)
                    if entry is None:
                        entry = {"kind": "file_change", "path": fpath, "added": add_n, "deleted": del_n}
                        seen_files[fpath] = entry
                        out.append(entry)
                    else:
                        entry["added"] += add_n
                        entry["deleted"] += del_n
            elif tname in ("run_command", "bash", "command_execution", "local_shell_call"):
                cmd = str(params.get("CommandLine") or params.get("command") or "").strip()
                if cmd:
                    out.append(
                        {
                            "kind": "command",
                            "command": cmd[:200],
                            "state": str(step.get("state") or "DONE"),
                            "exit_code": step.get("exit_code"),
                            "error_tail": str(step.get("error") or "").strip()[:400] or None,
                        }
                    )
        return out

    def summarize_tools(self) -> str:
        parts: list[str] = []
        for step in self.steps:
            if step.get("kind") != "tool":
                continue
            tname = str(step.get("tool_name") or "tool")
            params = step.get("params") if isinstance(step.get("params"), dict) else {}
            target = params.get("Path") or params.get("CommandLine") or params.get("Query") or ""
            label = f"{tname}:{str(target)[:48]}" if target else tname
            if label not in parts:
                parts.append(label)
            if len(parts) >= 8:
                break
        return "; ".join(parts)

    def build_record(
        self,
        *,
        response_text: str = "",
        completed_at: str | None = None,
        duration_seconds: float | None = None,
        outcome: str = "completed",
    ) -> dict[str, Any] | None:
        if not self.steps and not self.checklist and not self.focus:
            return None

        final_steps: list[dict[str, Any]] = []
        for s in self.steps:
            item = dict(s)
            if outcome == "completed" and item.get("kind") == "tool" and item.get("state") == "ACTIVE":
                item["state"] = "DONE"
            final_steps.append(item)

        p_norm = self.prompt.strip()
        r_norm = str(response_text or "").strip()
        prompt_hash = hashlib.sha256(p_norm.encode("utf-8")).hexdigest()[:16]
        response_hash = hashlib.sha256(r_norm.encode("utf-8")).hexdigest()[:16] if r_norm else None

        eff_dur: float | None = round(float(duration_seconds), 2) if isinstance(duration_seconds, (int, float)) else None
        t_start = _parse_iso_ts(self.started_at)
        t_end = _parse_iso_ts(completed_at)
        if t_start is not None and t_end is not None and t_end >= t_start:
            wall_dur = round(t_end - t_start, 2)
            if eff_dur is None or eff_dur > wall_dur + 60.0:
                eff_dur = wall_dur

        return {
            "schema_version": 2,
            "trace_id": self.trace_id,
            "thread_name": self.thread_name,
            "conversation_id": self.conversation_id,
            "harness": self.harness,
            "started_at": self.started_at,
            "completed_at": completed_at,
            "duration_seconds": eff_dur,
            "outcome": outcome,
            "prompt_hash": prompt_hash,
            "prompt_preview": p_norm[:120],
            "response_hash": response_hash,
            "focus": self.focus,
            "checklist": list(self.checklist),
            "steps": final_steps,
            "tool_evidence": self.extract_tool_evidence(),
            "ssh_detected": self.contains_ssh(),
            "has_raw_archive": bool(self.raw_events),
        }


def append_raw_trace_archive(traces_dir: Path, trace_id: str, raw_events: list[dict[str, Any]]) -> Path | None:
    """Persist full unclipped sidecar trace archive for D2 zero-loss forensic inspection."""
    if not raw_events:
        return None
    safe_id = _SAFE_KEY_RE.sub("_", str(trace_id or "")).strip("._-") or "unknown"
    raw_dir = traces_dir / "raw"
    target = raw_dir / f"{safe_id}.jsonl"
    with _TRACE_IO_LOCK:
        raw_dir.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as fp:
            for item in raw_events:
                fp.write(json.dumps(item, ensure_ascii=False) + "\n")
    return target


def load_raw_trace_archive(traces_dir: Path, trace_id: str) -> list[dict[str, Any]]:
    """Load full sidecar raw trace archive by trace_id."""
    safe_id = _SAFE_KEY_RE.sub("_", str(trace_id or "")).strip("._-") or "unknown"
    target = traces_dir / "raw" / f"{safe_id}.jsonl"
    if not target.is_file():
        return []
    out: list[dict[str, Any]] = []
    with _TRACE_IO_LOCK:
        for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    out.append(obj)
            except json.JSONDecodeError:
                continue
    return out


def append_trace_record(traces_dir: Path, record: dict[str, Any]) -> Path:
    """Append a serialized trace record to `<traces_dir>/<thread_or_conv>.jsonl`."""
    key = str(record.get("thread_name") or record.get("conversation_id") or "unknown")
    path = _trace_file_path(traces_dir, key)
    line = json.dumps(record, ensure_ascii=False)
    with _TRACE_IO_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    return path


def load_trace_records(
    traces_dir: Path,
    *,
    thread_name: str | None,
    conversation_id: str,
) -> list[dict[str, Any]]:
    """Load persisted trace records for a thread or conversation, deduplicated by trace_id."""
    if not traces_dir.is_dir():
        return []
    candidates: list[Path] = []
    if thread_name:
        candidates.append(_trace_file_path(traces_dir, thread_name))
    conv_path = _trace_file_path(traces_dir, conversation_id)
    if conv_path not in candidates:
        candidates.append(conv_path)

    seen_ids: set[str] = set()
    records: list[dict[str, Any]] = []
    with _TRACE_IO_LOCK:
        for p in candidates:
            if not p.is_file():
                continue
            for raw_line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                s = raw_line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                tid = str(rec.get("trace_id") or "")
                if tid and tid in seen_ids:
                    continue
                if tid:
                    seen_ids.add(tid)
                records.append(rec)
    return records


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _turn_prompt_and_response_hashes(turn: dict[str, Any]) -> tuple[str | None, str | None]:
    inputs = turn.get("inputs") or []
    u_parts = [str(i.get("text") or i.get("raw_content") or "") for i in inputs if isinstance(i, dict)]
    u_text = "\n\n".join(p for p in u_parts if p).strip()

    outputs = turn.get("outputs") or []
    r_parts = [
        str(o.get("text") or "")
        for o in outputs
        if isinstance(o, dict) and o.get("text") and o.get("step_type") in (None, "PLANNER_RESPONSE", "ERROR_MESSAGE")
    ]
    r_text = "\n\n".join(p for p in r_parts if p).strip()

    p_hash = hashlib.sha256(u_text.encode("utf-8")).hexdigest()[:16] if u_text else None
    r_hash = hashlib.sha256(r_text.encode("utf-8")).hexdigest()[:16] if r_text else None
    return p_hash, r_hash


def _public_trace_view(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "trace_id": rec.get("trace_id"),
        "harness": rec.get("harness"),
        "duration_seconds": rec.get("duration_seconds"),
        "focus": rec.get("focus"),
        "checklist": rec.get("checklist") or [],
        "steps": rec.get("steps") or [],
    }


def attach_traces_to_turns(
    turns: list[dict[str, Any]],
    *,
    traces_dir: Path,
    thread_name: str | None,
    conversation_id: str,
) -> list[dict[str, Any]]:
    """Attach persisted `trace` objects onto matching turn dicts without mutating input list."""
    records = load_trace_records(traces_dir, thread_name=thread_name, conversation_id=conversation_id)
    if not records or not turns:
        return turns

    used_idx: set[int] = set()
    by_id: dict[str, int] = {}
    for idx, rec in enumerate(records):
        tid = str(rec.get("trace_id") or "")
        if tid:
            by_id[tid] = idx

    turn_meta: list[tuple[str | None, str | None, float | None]] = []
    out_turns: list[dict[str, Any]] = []
    matched_for_turn: dict[int, int] = {}

    for t_idx, turn in enumerate(turns):
        t_copy = dict(turn)
        out_turns.append(t_copy)
        p_hash, r_hash = _turn_prompt_and_response_hashes(t_copy)
        t_ts = _parse_iso_ts(t_copy.get("completed_at")) or _parse_iso_ts(t_copy.get("started_at"))
        turn_meta.append((p_hash, r_hash, t_ts))

        # Tier 1: exact trace_id match against invocation_id or turn_id
        for key in (t_copy.get("invocation_id"), t_copy.get("turn_id")):
            if key and str(key) in by_id:
                rec_idx = by_id[str(key)]
                if rec_idx not in used_idx:
                    used_idx.add(rec_idx)
                    matched_for_turn[t_idx] = rec_idx
                    break

    # Tier 2: prompt_hash + response_hash match (pick closest timestamp)
    for t_idx, _t in enumerate(out_turns):
        if t_idx in matched_for_turn:
            continue
        p_hash, r_hash, t_ts = turn_meta[t_idx]
        if not p_hash or not r_hash:
            continue
        best_idx: int | None = None
        best_diff = float("inf")
        for idx, rec in enumerate(records):
            if idx in used_idx:
                continue
            if rec.get("prompt_hash") == p_hash and rec.get("response_hash") == r_hash:
                r_ts = _parse_iso_ts(rec.get("completed_at")) or _parse_iso_ts(rec.get("started_at"))
                diff = abs(t_ts - r_ts) if (t_ts is not None and r_ts is not None) else 0.0
                if diff < best_diff:
                    best_diff = diff
                    best_idx = idx
        if best_idx is not None:
            used_idx.add(best_idx)
            matched_for_turn[t_idx] = best_idx

    # Tier 3: prompt_hash fallback within +-600s or closest unused match
    for t_idx, t in enumerate(out_turns):
        if t_idx in matched_for_turn:
            continue
        p_hash, _r_hash, t_ts = turn_meta[t_idx]
        if not p_hash:
            continue
        t_harness = str(t.get("origin_harness") or t.get("source") or "").lower()
        best_idx = None
        best_diff = float("inf")
        for idx, rec in enumerate(records):
            if idx in used_idx or rec.get("prompt_hash") != p_hash:
                continue
            r_ts = _parse_iso_ts(rec.get("completed_at")) or _parse_iso_ts(rec.get("started_at"))
            if t_ts is not None and r_ts is not None:
                diff = abs(t_ts - r_ts)
                if diff <= 600.0 and diff < best_diff:
                    best_diff = diff
                    best_idx = idx
            elif str(rec.get("harness") or "").lower() == t_harness and best_idx is None:
                best_idx = idx
                best_diff = 0.0
        if best_idx is not None:
            used_idx.add(best_idx)
            matched_for_turn[t_idx] = best_idx

    for t_idx, rec_idx in matched_for_turn.items():
        out_turns[t_idx]["trace"] = _public_trace_view(records[rec_idx])

    return out_turns


def _atomic_rewrite_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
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


def _ledger_turn_hashes(t: dict[str, Any]) -> tuple[str | None, str | None]:
    u = str(t.get("user_text") or "").strip()
    a = str(t.get("assistant_text") or "").strip()
    ph = hashlib.sha256(u.encode("utf-8")).hexdigest()[:16] if u else None
    rh = hashlib.sha256(a.encode("utf-8")).hexdigest()[:16] if a else None
    return ph, rh


def filter_traces_for_turns(
    traces_dir: Path,
    *,
    thread_name: str,
    target_turns: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return persisted trace records matching any turn in `target_turns`."""
    path = _trace_file_path(traces_dir, thread_name)
    if not path.is_file() or not target_turns:
        return []
    with _TRACE_IO_LOCK:
        records = []
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                records.append(rec)

    tids = {str(t.get("turn_id")) for t in target_turns if t.get("turn_id")}
    pair_hashes = {_ledger_turn_hashes(t) for t in target_turns}
    prompt_hashes = {ph for ph, _ in pair_hashes if ph}
    matched: list[dict[str, Any]] = []
    for rec in records:
        rid = str(rec.get("trace_id") or "")
        ph = rec.get("prompt_hash")
        rh = rec.get("response_hash")
        if rid and rid in tids:
            matched.append(rec)
        elif (ph, rh) in pair_hashes:
            matched.append(rec)
        elif ph and ph in prompt_hashes:
            matched.append(rec)
    return matched


def prune_traces_for_dropped_turns(
    traces_dir: Path,
    *,
    thread_name: str,
    dropped_turns: list[dict[str, Any]],
    kept_turns: list[dict[str, Any]],
) -> int:
    """Remove trace records corresponding to dropped turns after chat rewind."""
    path = _trace_file_path(traces_dir, thread_name)
    if not path.is_file() or not dropped_turns:
        return 0

    dropped_ids = {str(t.get("turn_id")) for t in dropped_turns if t.get("turn_id")}
    kept_ids = {str(t.get("turn_id")) for t in kept_turns if t.get("turn_id")}
    dropped_pairs = {_ledger_turn_hashes(t) for t in dropped_turns}
    kept_pairs = {_ledger_turn_hashes(t) for t in kept_turns}
    dropped_prompts = {ph for ph, _ in dropped_pairs if ph}

    dropped_ts_vals = [ts for ts in (_parse_iso_ts(t.get("ts")) for t in dropped_turns) if ts is not None]
    earliest_dropped_ts = min(dropped_ts_vals) if dropped_ts_vals else None

    with _TRACE_IO_LOCK:
        if not path.is_file():
            return 0
        kept_recs: list[dict[str, Any]] = []
        removed = 0
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rid = str(rec.get("trace_id") or "")
            ph = rec.get("prompt_hash")
            rh = rec.get("response_hash")
            is_drop = False
            if rid and rid in dropped_ids and rid not in kept_ids:
                is_drop = True
            elif (ph, rh) in dropped_pairs and (ph, rh) not in kept_pairs:
                is_drop = True
            elif ph and ph in dropped_prompts and (ph, rh) not in kept_pairs:
                r_ts = _parse_iso_ts(rec.get("completed_at")) or _parse_iso_ts(rec.get("started_at"))
                if earliest_dropped_ts is not None and r_ts is not None and r_ts >= earliest_dropped_ts - 5.0:
                    is_drop = True
            if is_drop:
                removed += 1
            else:
                kept_recs.append(rec)
        if removed:
            _atomic_rewrite_jsonl(path, kept_recs)
        return removed


def copy_traces_for_fork(
    traces_dir: Path,
    *,
    src_thread_name: str,
    dst_thread_name: str,
    kept_turns: list[dict[str, Any]],
) -> int:
    """Copy trace records belonging to `kept_turns` into a forked chat trace file."""
    matched = filter_traces_for_turns(traces_dir, thread_name=src_thread_name, target_turns=kept_turns)
    if not matched:
        return 0
    copied: list[dict[str, Any]] = []
    for rec in matched:
        clone = dict(rec)
        clone["thread_name"] = dst_thread_name
        copied.append(clone)
    dst_path = _trace_file_path(traces_dir, dst_thread_name)
    with _TRACE_IO_LOCK:
        _atomic_rewrite_jsonl(dst_path, copied)
    return len(copied)
