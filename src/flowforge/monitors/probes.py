"""Six zero-token probe evaluators + batched host execution for FFa Monitors."""

from __future__ import annotations

import asyncio
import glob as _glob
import os
import re
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import aiohttp

from .models import (
    HARD_MAX_COMMAND_TIMEOUT_SEC,
    MAX_DIGEST_BYTES,
    MAX_LOG_READ_BYTES,
    clip_digest,
    now_dt,
    parse_iso,
)
from .ssh_pool import SshProbePool


@dataclass
class ProbeOutcome:
    state: str  # "running" | "done" | "error" | "stalled" | "probe_error"
    reason: str
    digest: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    log_inode: int | None = None
    log_offset: int | None = None
    had_activity: bool = False
    alert_key: str | None = None


def _last_regex_match(pattern: str | None, text: str) -> re.Match[str] | None:
    if not pattern or not text:
        return None
    last: re.Match[str] | None = None
    for m in re.finditer(pattern, text, flags=re.IGNORECASE):
        last = m
    return last


def _local_read_process_log(mon: dict[str, Any]) -> dict[str, Any]:
    probe = mon["probe"]
    rt = mon.get("runtime") or {}
    pid = probe.get("pid")
    alive: bool | None = None
    ps_info = ""
    if isinstance(pid, int) and pid > 0:
        try:
            rp = subprocess.run(
                ["ps", "-p", str(pid), "-o", "pid=,stat=,etime="],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if rp.returncode == 0 and rp.stdout.strip():
                alive = True
                ps_info = rp.stdout.strip()
            else:
                alive = False
        except Exception as exc:
            alive = False
            ps_info = f"ps_err:{exc}"

    lp = probe.get("log_path")
    log_info: dict[str, Any] = {"exists": False}
    if lp:
        p = Path(lp).expanduser()
        if p.is_file():
            try:
                st = p.stat()
                inode = int(st.st_ino)
                size = int(st.st_size)
                mtime = float(st.st_mtime)
                prev_inode = rt.get("log_inode")
                prev_offset = int(rt.get("log_offset") or 0)
                if prev_inode != inode or prev_offset < 0 or prev_offset > size:
                    start_off = max(0, size - MAX_LOG_READ_BYTES)
                    reset = True
                else:
                    start_off = prev_offset
                    if (size - start_off) > MAX_LOG_READ_BYTES:
                        start_off = size - MAX_LOG_READ_BYTES
                    reset = False
                delta_text = ""
                if size > start_off:
                    with p.open("rb") as fh:
                        fh.seek(start_off)
                        chunk = fh.read(min(MAX_LOG_READ_BYTES, size - start_off))
                    delta_text = chunk.decode("utf-8", errors="replace")
                tail_lines = [ln for ln in delta_text.splitlines() if ln.strip()][-12:]
                log_info = {
                    "exists": True,
                    "inode": inode,
                    "offset": size,
                    "size": size,
                    "mtime": mtime,
                    "reset": reset,
                    "delta_bytes": max(0, size - start_off),
                    "delta_text": delta_text,
                    "tail_lines": tail_lines,
                }
            except OSError as exc:
                log_info = {"exists": True, "error": str(exc)[:200]}

    gpus_out: list[dict[str, Any]] = []
    gpu_err: str | None = None
    req_gpus = probe.get("gpus") or []
    if req_gpus:
        try:
            r = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=index,memory.used,memory.total,utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if r.returncode == 0:
                gmap: dict[int, dict[str, Any]] = {}
                for ln in r.stdout.strip().splitlines():
                    parts = [p.strip() for p in ln.split(",")]
                    if len(parts) >= 4 and parts[0].isdigit():
                        gmap[int(parts[0])] = {
                            "index": int(parts[0]),
                            "mem_used_mb": int(parts[1]) if parts[1].isdigit() else parts[1],
                            "mem_total_mb": int(parts[2]) if parts[2].isdigit() else parts[2],
                            "util_pct": int(parts[3]) if parts[3].isdigit() else parts[3],
                        }
                gpus_out = [gmap[g] for g in req_gpus if g in gmap]
            else:
                gpu_err = (r.stderr or r.stdout or f"rc={r.returncode}").strip()[:200]
        except Exception as exc:
            gpu_err = str(exc)[:200]

    return {
        "kind": "process_log",
        "alive": alive,
        "ps_info": ps_info,
        "log": log_info,
        "gpus": gpus_out,
        "gpu_err": gpu_err,
    }


def _evaluate_process_log(mon: dict[str, Any], raw: dict[str, Any]) -> ProbeOutcome:
    probe = mon["probe"]
    rt = mon.get("runtime") or {}
    alive = raw.get("alive")
    ps_info = str(raw.get("ps_info") or "").strip()
    log_info = raw.get("log") if isinstance(raw.get("log"), dict) else {}
    gpus = raw.get("gpus") if isinstance(raw.get("gpus"), list) else []

    delta_text = str(log_info.get("delta_text") or "")
    tail_lines = [str(ln) for ln in (log_info.get("tail_lines") or []) if str(ln).strip()]
    delta_bytes = int(log_info.get("delta_bytes") or 0)
    new_inode = log_info.get("inode")
    new_offset = log_info.get("offset")
    had_activity = delta_bytes > 0

    done_m = _last_regex_match(probe.get("done_regex"), delta_text)
    err_m = _last_regex_match(probe.get("error_regex"), delta_text)

    summary_parts: list[str] = []
    if probe.get("host"):
        summary_parts.append(f"host={probe['host']}")
    if probe.get("pid"):
        summary_parts.append(f"pid={probe['pid']}({'alive' if alive else 'exited'})")
        if ps_info and alive:
            summary_parts.append(f"ps=[{ps_info}]")
    if gpus:
        g_desc = ", ".join(
            f"GPU{g.get('index')}: {g.get('mem_used_mb')}/{g.get('mem_total_mb')}MiB ({g.get('util_pct')}%)"
            for g in gpus
        )
        summary_parts.append(g_desc)
    if probe.get("log_path"):
        if log_info.get("exists"):
            summary_parts.append(f"log=+{delta_bytes}B (total {log_info.get('size', 0)}B)")
        else:
            summary_parts.append("log=not_found")

    digest_lines = [" | ".join(summary_parts)] if summary_parts else []
    if tail_lines:
        digest_lines.append("--- 最新日志片段 ---")
        digest_lines.extend(tail_lines[-8:])
    digest = clip_digest("\n".join(digest_lines))

    metrics: dict[str, Any] = {
        "alive": alive,
        "delta_bytes": delta_bytes,
        "gpus": gpus,
    }

    # If both done and error appear in the same delta, the later match wins
    if done_m and (not err_m or done_m.end() >= err_m.end()):
        metrics["matched_done"] = done_m.group(0)
        return ProbeOutcome(
            state="done",
            reason=f"命中完赛标志 `{done_m.group(0)}`",
            digest=digest,
            metrics=metrics,
            log_inode=new_inode,
            log_offset=new_offset,
            had_activity=True,
            alert_key=f"done:{done_m.group(0)}",
        )

    if err_m:
        metrics["matched_error"] = err_m.group(0)
        return ProbeOutcome(
            state="error",
            reason=f"新增日志命中异常关键字 `{err_m.group(0)}`",
            digest=digest,
            metrics=metrics,
            log_inode=new_inode,
            log_offset=new_offset,
            had_activity=True,
            alert_key=f"err:{err_m.group(0).lower()}",
        )

    if alive is False:
        return ProbeOutcome(
            state="done",
            reason=f"进程 PID {probe.get('pid')} 已结束（未见异常关键字），请核验产物是否完整",
            digest=digest,
            metrics=metrics,
            log_inode=new_inode,
            log_offset=new_offset,
            had_activity=had_activity,
            alert_key=f"exit:{probe.get('pid')}",
        )

    # Check log stall timeout when running
    stall_sec = int(probe.get("stall_sec") or 0)
    if stall_sec > 0 and probe.get("log_path") and not had_activity:
        last_act = parse_iso(rt.get("last_activity_at")) or parse_iso(mon.get("created_at"))
        if last_act is not None:
            idle_for = (now_dt() - last_act).total_seconds()
            if idle_for >= stall_sec:
                return ProbeOutcome(
                    state="stalled",
                    reason=f"日志已连续 {int(idle_for)}s 无新输出（阈值 {stall_sec}s），疑似假死",
                    digest=digest,
                    metrics={**metrics, "idle_sec": int(idle_for)},
                    log_inode=new_inode,
                    log_offset=new_offset,
                    had_activity=False,
                    alert_key=f"stall:{int(idle_for // max(60, stall_sec))}",
                )

    return ProbeOutcome(
        state="running",
        reason="进程运行中" + (f"（新增 {delta_bytes}B 日志）" if delta_bytes > 0 else "（等待输出）"),
        digest=digest,
        metrics=metrics,
        log_inode=new_inode,
        log_offset=new_offset,
        had_activity=had_activity,
    )


def _local_read_artifact(mon: dict[str, Any]) -> dict[str, Any]:
    probe = mon["probe"]
    path_s = probe.get("path")
    dir_s = probe.get("dir")
    glob_pat = probe.get("glob") or "*"
    min_b = int(probe.get("min_bytes") or 0)
    if path_s:
        p = Path(path_s).expanduser()
        if p.exists():
            st = p.stat()
            return {
                "kind": "artifact",
                "exists": True,
                "count": 1 if st.st_size >= min_b else 0,
                "size": int(st.st_size),
                "mtime": float(st.st_mtime),
                "samples": [p.name],
            }
        return {"kind": "artifact", "exists": False, "count": 0, "size": 0, "mtime": None, "samples": []}
    base = Path(str(dir_s or "")).expanduser()
    if not base.is_dir():
        return {"kind": "artifact", "exists": False, "count": 0, "size": 0, "mtime": None, "samples": []}
    valid: list[str] = []
    total_size = 0
    latest_mtime: float | None = None
    for mpath in sorted(_glob.glob(str(base / glob_pat))):
        mp = Path(mpath)
        if mp.is_file():
            st = mp.stat()
            if st.st_size >= min_b:
                valid.append(mp.name)
                total_size += int(st.st_size)
                if latest_mtime is None or st.st_mtime > latest_mtime:
                    latest_mtime = float(st.st_mtime)
    return {
        "kind": "artifact",
        "exists": len(valid) > 0,
        "count": len(valid),
        "size": total_size,
        "mtime": latest_mtime,
        "samples": valid[-8:],
    }


def _evaluate_artifact(mon: dict[str, Any], raw: dict[str, Any]) -> ProbeOutcome:
    probe = mon["probe"]
    count = int(raw.get("count") or 0)
    size = int(raw.get("size") or 0)
    mtime = raw.get("mtime")
    samples = [str(s) for s in (raw.get("samples") or [])]
    min_count = int(probe.get("min_count") or 1)
    min_bytes = int(probe.get("min_bytes") or 0)
    stable_sec = int(probe.get("stable_sec") or 0)

    target_desc = probe.get("path") or f"{probe.get('dir')}/{probe.get('glob') or '*'}"
    if probe.get("host"):
        target_desc = f"{probe['host']}:{target_desc}"

    ready = count >= min_count and size >= min_bytes
    if ready and stable_sec > 0 and isinstance(mtime, (int, float)):
        if (time.time() - float(mtime)) < stable_sec:
            ready = False

    digest = clip_digest(
        f"artifact={target_desc} | count={count}/{min_count} | size={size}B"
        + (f"\nsamples: {', '.join(samples)}" if samples else "")
    )
    metrics = {"count": count, "min_count": min_count, "size": size, "samples": samples}
    if ready:
        return ProbeOutcome(
            state="done",
            reason=f"目标产物已就绪（{count}/{min_count}，{size} B）",
            digest=digest,
            metrics=metrics,
            had_activity=True,
            alert_key=f"artifact_ready:{count}",
        )
    return ProbeOutcome(
        state="running",
        reason=f"等待产物就绪（当前 {count}/{min_count}）",
        digest=digest,
        metrics=metrics,
        had_activity=count > 0,
    )


async def _run_http_probe(mon: dict[str, Any]) -> ProbeOutcome:
    probe = mon["probe"]
    url = str(probe["url"])
    method = str(probe.get("method") or "GET")
    expect_status = set(int(x) for x in (probe.get("expect_status") or [200]))
    expect_text = probe.get("expect_text")
    forbid_text = probe.get("forbid_text")
    tsec = float(probe.get("timeout_sec") or 10)
    t0 = time.monotonic()
    timeout = aiohttp.ClientTimeout(total=tsec)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(method, url, allow_redirects=True) as resp:
                status = resp.status
                body = ""
                if method != "HEAD":
                    chunk = await resp.content.read(8192)
                    body = chunk.decode("utf-8", errors="replace")
                ms = int((time.monotonic() - t0) * 1000)
    except Exception as exc:
        return ProbeOutcome(
            state="error",
            reason=f"HTTP 请求失败：{str(exc)[:180]}",
            digest=clip_digest(f"url={url}\nerror={str(exc)[:300]}"),
            metrics={"url": url, "http_status": None},
            alert_key=f"http_err:{type(exc).__name__}",
        )

    metrics = {"url": url, "http_status": status, "latency_ms": ms}
    digest = clip_digest(f"url={url} | status={status} | latency={ms}ms")
    if status not in expect_status:
        return ProbeOutcome(
            state="error",
            reason=f"HTTP 状态码异常：{status}（期望 {sorted(expect_status)}）",
            digest=digest,
            metrics=metrics,
            alert_key=f"http_status:{status}",
        )
    if expect_text and expect_text not in body:
        return ProbeOutcome(
            state="error",
            reason=f"HTTP 响应未包含期望关键字 `{expect_text}`",
            digest=digest,
            metrics=metrics,
            alert_key="http_missing_text",
        )
    if forbid_text and forbid_text in body:
        return ProbeOutcome(
            state="error",
            reason=f"HTTP 响应命中禁止关键字 `{forbid_text}`",
            digest=digest,
            metrics=metrics,
            alert_key="http_forbid_text",
        )
    return ProbeOutcome(
        state="running",
        reason=f"HTTP 健康（{status}，{ms}ms）",
        digest=digest,
        metrics=metrics,
        had_activity=True,
    )


async def _run_local_command_probe(mon: dict[str, Any]) -> dict[str, Any]:
    probe = mon["probe"]
    cmd = str(probe.get("command") or "")
    cwd = probe.get("cwd") or None
    tsec = min(HARD_MAX_COMMAND_TIMEOUT_SEC, max(2, int(probe.get("timeout_sec") or 15)))
    proc = await asyncio.create_subprocess_exec(
        "/bin/bash",
        "-lc",
        cmd,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=float(tsec))
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return {"kind": "command", "rc": 124, "stdout": "", "stderr": f"timeout after {tsec}s"}
    return {
        "kind": "command",
        "rc": proc.returncode if proc.returncode is not None else 1,
        "stdout": (out_b or b"")[:MAX_DIGEST_BYTES].decode("utf-8", errors="ignore"),
        "stderr": (err_b or b"")[:512].decode("utf-8", errors="ignore"),
    }


def _evaluate_command(mon: dict[str, Any], raw: dict[str, Any]) -> ProbeOutcome:
    rc = int(raw.get("rc") if raw.get("rc") is not None else 1)
    out = str(raw.get("stdout") or "").strip()
    err = str(raw.get("stderr") or "").strip()
    body = out if out else err
    digest = clip_digest(f"rc={rc}\n{body}" if body else f"rc={rc}")
    metrics = {"rc": rc}
    if rc == 0:
        return ProbeOutcome(state="running", reason="自定义探针正常（rc=0）", digest=digest, metrics=metrics, had_activity=True)
    if rc == 10:
        return ProbeOutcome(
            state="done",
            reason="自定义探针返回完赛（rc=10）",
            digest=digest,
            metrics=metrics,
            had_activity=True,
            alert_key="cmd_done",
        )
    if rc == 20:
        return ProbeOutcome(
            state="error",
            reason="自定义探针返回告警（rc=20）",
            digest=digest,
            metrics=metrics,
            had_activity=True,
            alert_key="cmd_alert",
        )
    return ProbeOutcome(
        state="probe_error",
        reason=f"自定义探针异常退出（rc={rc}）",
        digest=digest,
        metrics=metrics,
        alert_key=f"cmd_rc:{rc}",
    )


async def execute_probe_batch(
    monitors: list[dict[str, Any]],
    *,
    ssh_pool: SshProbePool,
    inspect_room_health: Callable[[str, int, int], dict[str, Any]] | None = None,
    manual: bool = False,
) -> dict[str, ProbeOutcome]:
    """Execute probes for a batch of due monitors, coalescing remote monitors by host."""
    outcomes: dict[str, ProbeOutcome] = {}
    remote_by_host: dict[str, list[dict[str, Any]]] = defaultdict(list)
    local_monitors: list[dict[str, Any]] = []

    for mon in monitors:
        probe = mon.get("probe") or {}
        kind = str(probe.get("kind") or "")
        host = probe.get("host")
        if host and kind in {"process_log", "artifact", "command"}:
            remote_by_host[str(host)].append(mon)
        else:
            local_monitors.append(mon)

    async def _run_host_batch(host: str, host_mons: list[dict[str, Any]]) -> None:
        jobs: list[dict[str, Any]] = []
        for m in host_mons:
            p = m["probe"]
            rt = m.get("runtime") or {}
            job: dict[str, Any] = {"id": m["id"], "kind": p["kind"]}
            if p["kind"] == "process_log":
                job.update(
                    {
                        "pid": p.get("pid"),
                        "log_path": p.get("log_path"),
                        "gpus": p.get("gpus") or [],
                        "prev_inode": rt.get("log_inode"),
                        "prev_offset": int(rt.get("log_offset") or 0),
                    }
                )
            elif p["kind"] == "artifact":
                job.update(
                    {
                        "path": p.get("path"),
                        "dir": p.get("dir"),
                        "glob": p.get("glob"),
                        "min_bytes": p.get("min_bytes") or 0,
                    }
                )
            elif p["kind"] == "command":
                job.update(
                    {
                        "command": p.get("command"),
                        "cwd": p.get("cwd"),
                        "timeout_sec": p.get("timeout_sec") or 15,
                    }
                )
            jobs.append(job)

        batch_res = await ssh_pool.run_batched_remote_probe(host, jobs, timeout_sec=15.0)
        ssh_err = batch_res.get("ssh_error")
        res_map = batch_res.get("results") if isinstance(batch_res.get("results"), dict) else {}
        for m in host_mons:
            mid = str(m["id"])
            if ssh_err:
                outcomes[mid] = ProbeOutcome(
                    state="probe_error",
                    reason=f"SSH 主机 {host} 探测失败：{ssh_err}",
                    digest=clip_digest(f"host={host}\nssh_error={ssh_err}"),
                    alert_key=f"ssh_err:{host}",
                )
                continue
            raw = res_map.get(mid)
            if not isinstance(raw, dict):
                outcomes[mid] = ProbeOutcome(
                    state="probe_error",
                    reason=f"远端探针未返回 {mid} 结果",
                    alert_key="remote_missing",
                )
                continue
            kind = m["probe"]["kind"]
            if kind == "process_log":
                outcomes[mid] = _evaluate_process_log(m, raw)
            elif kind == "artifact":
                outcomes[mid] = _evaluate_artifact(m, raw)
            elif kind == "command":
                outcomes[mid] = _evaluate_command(m, raw)

    async def _run_local(m: dict[str, Any]) -> None:
        mid = str(m["id"])
        p = m["probe"]
        kind = p["kind"]
        if kind == "process_log":
            raw = await asyncio.to_thread(_local_read_process_log, m)
            outcomes[mid] = _evaluate_process_log(m, raw)
        elif kind == "artifact":
            raw = await asyncio.to_thread(_local_read_artifact, m)
            outcomes[mid] = _evaluate_artifact(m, raw)
        elif kind == "http":
            outcomes[mid] = await _run_http_probe(m)
        elif kind == "command":
            raw = await _run_local_command_probe(m)
            outcomes[mid] = _evaluate_command(m, raw)
        elif kind == "timer":
            prompt_note = str(p.get("prompt") or m.get("note") or f"定时唤醒（{p.get('delay_sec')}s）").strip()
            outcomes[mid] = ProbeOutcome(
                state="done",
                reason=f"定时器到期（{p.get('delay_sec')}s）",
                digest=clip_digest(prompt_note),
                metrics={"delay_sec": p.get("delay_sec"), "repeat": bool(p.get("repeat"))},
                had_activity=True,
                alert_key=f"timer:{now_dt().strftime('%Y%m%d%H%M%S')}",
            )
        elif kind == "room_watchdog":
            if inspect_room_health is None:
                outcomes[mid] = ProbeOutcome(state="running", reason="未绑定作战群检查回调")
                return
            info = inspect_room_health(
                str(p["room_id"]),
                int(p.get("member_stall_sec") or 600),
                int(p.get("waiting_user_sec") or 1800),
            )
            st = str(info.get("state") or "running")
            outcomes[mid] = ProbeOutcome(
                state=st,
                reason=str(info.get("reason") or "作战群运行正常"),
                digest=clip_digest(str(info.get("digest") or "")),
                metrics=info.get("metrics") if isinstance(info.get("metrics"), dict) else {},
                had_activity=(st == "running"),
                alert_key=str(info.get("alert_key") or st),
            )
        else:
            outcomes[mid] = ProbeOutcome(state="probe_error", reason=f"未知探针类型：{kind}")

    tasks = [_run_host_batch(h, ms) for h, ms in remote_by_host.items()]
    tasks.extend(_run_local(m) for m in local_monitors)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=False)
    return outcomes
