#!/usr/bin/env python3
"""Save each Codex notify invocation beside this script for inspection."""

import json
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4


def main() -> int:
    received_at = datetime.now().astimezone()
    raw_argument = sys.argv[1] if len(sys.argv) > 1 else None
    payload = None
    parse_error = None

    if raw_argument is None:
        parse_error = "Missing notify JSON argument."
    else:
        try:
            payload = json.loads(raw_argument)
        except json.JSONDecodeError as exc:
            parse_error = str(exc)

    record = {
        "received_at": received_at.isoformat(timespec="microseconds"),
        "raw_argument": raw_argument,
        "payload": payload,
        "parse_error": parse_error,
    }
    events_dir = Path(__file__).resolve().parent / "events"
    filename = f"{received_at:%Y%m%dT%H%M%S_%f%z}_{uuid4().hex}.json"

    try:
        events_dir.mkdir(parents=True, exist_ok=True)
        with (events_dir / filename).open("x", encoding="utf-8") as output:
            json.dump(record, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except OSError as exc:
        print(f"notify_probe: could not save event: {exc}", file=sys.stderr)
        return 1

    if parse_error is not None:
        print(f"notify_probe: {parse_error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
