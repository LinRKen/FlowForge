#!/usr/bin/env python3
"""One-time conversion of FlowForge's old event files into output history."""

from __future__ import annotations

import fcntl
import json
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from operation.notify import output_entry, save_output_history


def migrate(storage_root: Path) -> dict:
    history_dir = storage_root / "history"
    converted = 0
    removed = 0
    appended = 0
    for path in sorted(history_dir.rglob("*.jsonl")):
        with path.open("r+b") as output:
            fcntl.flock(output.fileno(), fcntl.LOCK_EX)
            original = output.read()
            rows = original.splitlines(keepends=True)
            if any(not row.endswith(b"\n") for row in rows):
                raise ValueError(f"历史末行不完整，未迁移：{path}")
            changes = 0
            updated = []
            for row in rows:
                record = json.loads(row)
                if record.get("type") == "output" and "event_file" in record:
                    event_path = Path(record["event_file"])
                    envelope = json.loads(event_path.read_text(encoding="utf-8"))
                    thread_id, details = output_entry(envelope)
                    if thread_id != record["thread_id"]:
                        raise ValueError(f"线程不匹配，未迁移：{path}")
                    if record.get("message") != details["message"]:
                        raise ValueError(f"回复不匹配，未迁移：{path}")
                    record.pop("event_file")
                    record.update(details)
                    row = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
                    changes += 1
                updated.append(row)
            if changes:
                rewritten = b"".join(updated)
                try:
                    output.seek(0)
                    output.write(rewritten)
                    output.truncate()
                    output.flush()
                    os.fsync(output.fileno())
                    output.seek(0)
                    if output.read() != rewritten:
                        raise OSError(f"迁移写入校验失败：{path}")
                except BaseException:
                    output.seek(0)
                    output.write(original)
                    output.truncate()
                    output.flush()
                    os.fsync(output.fileno())
                    raise
                converted += changes

    # Delete only after checking that the whole original envelope is in history.
    for event_path in sorted((storage_root / "events").glob("*.json")):
        envelope = json.loads(event_path.read_text(encoding="utf-8"))
        thread_id, _ = output_entry(envelope)
        directory = history_dir / (thread_id if thread_id is not None else "_unassigned")
        found = False
        for history_path in directory.glob("*.jsonl"):
            with history_path.open(encoding="utf-8") as source:
                fcntl.flock(source.fileno(), fcntl.LOCK_SH)
                if any(json.loads(row).get("notify") == envelope for row in source):
                    found = True
                    break
        if not found:
            path = save_output_history(envelope, history_dir)
            with path.open(encoding="utf-8") as source:
                fcntl.flock(source.fileno(), fcntl.LOCK_SH)
                if not any(json.loads(row).get("notify") == envelope for row in source):
                    raise OSError(f"未找到迁移后的原始信息，保留事件文件：{event_path}")
            appended += 1
        event_path.unlink()
        removed += 1
    events_dir = storage_root / "events"
    if events_dir.exists() and not any(events_dir.iterdir()):
        events_dir.rmdir()
    return {"storage_root": str(storage_root), "converted_outputs": converted,
            "appended_outputs": appended, "removed_event_files": removed}


if __name__ == "__main__":
    for root in (ROOT / "runtime", ROOT / "experiments/operation"):
        print(json.dumps(migrate(root), ensure_ascii=False))
