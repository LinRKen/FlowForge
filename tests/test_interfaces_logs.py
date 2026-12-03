from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flowforge.agy.log import EventLog
from flowforge.interfaces.logs import InterfaceError, iter_records


class EventLogInterfaceTests(unittest.TestCase):
    def test_reads_across_days_and_filters_without_mutating_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir) / "logs"
            tz = ZoneInfo("Asia/Shanghai")
            elog = EventLog("conv-1", log_dir=log_dir, timezone=tz)
            day1 = datetime(2026, 12, 1, 23, 59, tzinfo=tz)
            day2 = datetime(2026, 12, 2, 0, 1, tzinfo=tz)
            raw_ev = {"event": "step_update", "step_update": {"step_index": 4, "state": "DONE"}}
            elog.record("invocation_start", {"prompt": "hi"}, invocation_id="inv-1", recorded_at=day1)
            elog.record("stream_event", raw_ev, invocation_id="inv-1", recorded_at=day2)

            all_recs = list(iter_records("conv-1", log_dir=log_dir))
            self.assertEqual(len(all_recs), 2)
            self.assertEqual(all_recs[1].event_type, "step_update")
            self.assertEqual(all_recs[1].step_index, 4)
            self.assertEqual(all_recs[1].payload, raw_ev)

            day1_only = list(iter_records("conv-1", log_dir=log_dir, day=date(2026, 12, 1)))
            self.assertEqual(len(day1_only), 1)
            self.assertEqual(day1_only[0].kind, "invocation_start")

            filtered = list(iter_records("conv-1", log_dir=log_dir, event_type="step_update"))
            self.assertEqual(len(filtered), 1)

    def test_rejects_malformed_line_with_path_and_line_number(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir) / "logs"
            bad_file = log_dir / "2026-12-02" / "conv-bad.jsonl"
            bad_file.parent.mkdir(parents=True)
            bad_file.write_text("{not-json}\n", encoding="utf-8")
            with self.assertRaises(InterfaceError) as ctx:
                list(iter_records("conv-bad", log_dir=log_dir))
            self.assertIn("1", str(ctx.exception))
