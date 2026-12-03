#!/usr/bin/env python3
"""Phase 0 probe for Antigravity CLI (agy) protocol, transcript, SIGINT, and soft-deny."""
from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

AGY = str(Path.home() / ".local" / "bin" / "agy")
DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"
MODEL = "gemini-4-hydrogen-low"
SAMPLES_DIR = Path(__file__).resolve().parent / "samples"


def run_agy(args: list[str], cwd: str, timeout: int = 60) -> dict:
    cmd = [AGY, *args]
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    events = []
    for line in proc.stdout.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        try:
            events.append(json.loads(line_s))
        except json.JSONDecodeError:
            events.append({"_raw": line_s})
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "stdout_lines": proc.stdout.splitlines(),
        "stderr": proc.stderr,
        "events": events,
    }


def main() -> int:
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    probe_cwd = tempfile.mkdtemp(prefix="ffa-probe-")
    created_conv_ids: list[str] = []
    report: dict = {"probe_cwd": probe_cwd}
    try:
        # 1. Version
        ver = subprocess.run([AGY, "--version"], capture_output=True, text=True)
        report["version"] = ver.stdout.strip()

        # 2. Turn 1 + Turn 2 resume
        t1 = run_agy(
            [
                "-p",
                "Remember token FFA_PROBE_42 and reply ONLY OK.",
                "--model",
                MODEL,
                "--output-format",
                "stream-json",
            ],
            cwd=probe_cwd,
        )
        conv_id = None
        for ev in t1["events"]:
            if ev.get("event") == "init":
                conv_id = ev.get("conversation_id")
                break
        if conv_id:
            created_conv_ids.append(conv_id)
        report["turn1"] = {
            "returncode": t1["returncode"],
            "conv_id": conv_id,
            "stderr": t1["stderr"],
            "events": t1["events"],
        }

        if conv_id:
            t2 = run_agy(
                [
                    "-p",
                    "What token did I ask you to remember? Reply ONLY the token.",
                    "--conversation",
                    conv_id,
                    "--model",
                    MODEL,
                    "--output-format",
                    "stream-json",
                ],
                cwd=probe_cwd,
            )
            report["turn2"] = {
                "returncode": t2["returncode"],
                "stderr": t2["stderr"],
                "events": t2["events"],
            }

            # 3. Check brain/<id> and conversations/<id>.db
            brain_dir = DATA_DIR / "brain" / conv_id
            brain_files = (
                [str(p.relative_to(brain_dir)) for p in brain_dir.rglob("*") if p.is_file()]
                if brain_dir.exists()
                else []
            )
            transcript_path = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
            transcript_lines = []
            if transcript_path.exists():
                for ln in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        transcript_lines.append(json.loads(ln))
                    except Exception:
                        transcript_lines.append({"_raw": ln})

            db_path = DATA_DIR / "conversations" / f"{conv_id}.db"
            db_summary = {}
            if db_path.exists():
                con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                cur = con.cursor()
                for tbl in [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]:
                    cnt = cur.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    db_summary[tbl] = cnt
                if "steps" in db_summary and db_summary["steps"] > 0:
                    rows = cur.execute("SELECT idx, step_type, status, step_format FROM steps ORDER BY idx").fetchall()
                    db_summary["steps_rows"] = rows
                con.close()

            report["disk_check"] = {
                "brain_dir_exists": brain_dir.exists(),
                "brain_files": brain_files,
                "transcript_exists": transcript_path.exists(),
                "transcript_count": len(transcript_lines),
                "transcript_sample": transcript_lines[:6],
                "db_exists": db_path.exists(),
                "db_summary": db_summary,
            }

        # 4. SIGINT test
        proc = subprocess.Popen(
            [
                AGY,
                "-p",
                "Write a detailed 500-word essay about Linux Unix sockets.",
                "--model",
                MODEL,
                "--output-format",
                "stream-json",
            ],
            cwd=probe_cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(1.5)
        proc.send_signal(signal.SIGINT)
        out, err = proc.communicate(timeout=20)
        sig_events = []
        sig_conv = None
        for ln in out.splitlines():
            ln_s = ln.strip()
            if not ln_s:
                continue
            try:
                obj = json.loads(ln_s)
                sig_events.append(obj)
                if obj.get("event") == "init":
                    sig_conv = obj.get("conversation_id")
            except json.JSONDecodeError:
                sig_events.append({"_raw": ln_s})
        if sig_conv:
            created_conv_ids.append(sig_conv)
        report["sigint_test"] = {
            "returncode": proc.returncode,
            "stderr": err,
            "events": sig_events,
            "conv_id": sig_conv,
        }

        # 5. Soft-deny test (mode=default, no dangerously-skip-permissions, ask to run a shell command)
        sd = run_agy(
            [
                "-p",
                "Use run_command to execute `echo soft_deny_probe` in the current directory and report its output.",
                "--mode",
                "default",
                "--model",
                MODEL,
                "--output-format",
                "stream-json",
            ],
            cwd=probe_cwd,
            timeout=60,
        )
        sd_conv = None
        for ev in sd["events"]:
            if ev.get("event") == "init":
                sd_conv = ev.get("conversation_id")
                break
        if sd_conv:
            created_conv_ids.append(sd_conv)
        report["soft_deny_test"] = {
            "returncode": sd["returncode"],
            "stderr": sd["stderr"],
            "events": sd["events"],
            "conv_id": sd_conv,
        }

        (SAMPLES_DIR / "probe_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("PROBE_DONE_OK")
        print("version:", report["version"])
        print("turn1 rc:", report["turn1"]["returncode"], "conv_id:", conv_id)
        if conv_id:
            print("turn2 rc:", report["turn2"]["returncode"])
            print("turn2 result:", [e for e in report["turn2"]["events"] if e.get("event") == "result"])
            print("disk_check:", json.dumps(report["disk_check"], ensure_ascii=False))
        print("sigint rc:", report["sigint_test"]["returncode"], "events_count:", len(sig_events))
        print("sigint last events:", sig_events[-2:] if sig_events else [])
        print("soft_deny rc:", report["soft_deny_test"]["returncode"])
        print("soft_deny stderr:", repr(report["soft_deny_test"]["stderr"]))
        print("soft_deny tool/result events:", [e for e in sd["events"] if e.get("event") == "result" or (e.get("event") == "step_update" and e.get("step_update", {}).get("step_type") == "tool")])
    finally:
        shutil.rmtree(probe_cwd, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
