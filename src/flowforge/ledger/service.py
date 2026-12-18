"""In-process execution wrapper for the absorbed FlowForge Canonical Ledger CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
import threading
from pathlib import Path
from typing import Any

from . import cli as ledger_cli

_INPROC_LOCK = threading.Lock()


def run_ledger_json_inprocess(
    args: list[str],
    *,
    harness_config: Path | None = None,
    env_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute a ledger CLI subcommand in-process and parse its JSON output (zero subprocess overhead)."""
    argv: list[str] = []
    if harness_config is not None and harness_config.is_file():
        argv.extend(["--config", str(harness_config)])
    argv.append("--json")
    argv.extend(args)

    out_buf = io.StringIO()
    err_buf = io.StringIO()

    with _INPROC_LOCK:
        saved_env: dict[str, str | None] = {}
        if env_overrides:
            for k, v in env_overrides.items():
                saved_env[k] = os.environ.get(k)
                os.environ[k] = v
        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc = ledger_cli.main(argv)
        except SystemExit as exc:
            rc = int(exc.code) if isinstance(exc.code, int) else 1
        finally:
            for k, prev in saved_env.items():
                if prev is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prev

    stdout_text = out_buf.getvalue()
    stderr_text = err_buf.getvalue()
    if rc != 0:
        detail = (stderr_text or stdout_text).strip()
        raise RuntimeError(f"flowforge.ledger {' '.join(args)} 失败 (rc={rc}): {detail[:400]}")

    for line in reversed(stdout_text.strip().splitlines()):
        s = line.strip()
        if s.startswith("{"):
            return json.loads(s)
    raise RuntimeError(f"flowforge.ledger 未返回合法 JSON 输出: {stdout_text[:300]}")
