"""Unit tests for normalized multi-harness runner events and persistent trace store (Plan B)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from flowforge.runners.claude import _make_claude_line_handler
from flowforge.runners.codex import _make_codex_line_handler
from flowforge.runners.kimi import _make_kimi_line_handler
from flowforge.web.traces import (
    TurnTraceCollector,
    append_trace_record,
    attach_traces_to_turns,
    load_trace_records,
)


class TracesAndRunnersTests(unittest.TestCase):
    def test_collector_agy_stream_and_compaction(self) -> None:
        c = TurnTraceCollector(
            trace_id="chat-20261208-abc123",
            conversation_id="11111111-1111-4111-8111-111111111111",
            harness="agy",
            prompt="检查代码并修复 bug",
            thread_name="FFa",
            started_at="2026-12-08T17:00:00+08:00",
        )

        c.ingest_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "step_index": 1,
                    "tool_name": "update_steps",
                    "state": "ACTIVE",
                    "tool_info": {
                        "name": "update_steps",
                        "parameters": {
                            "steps": [
                                {"title": "Read file", "status": "in_progress"},
                                {"title": "Apply fix", "status": "pending"},
                            ]
                        },
                    },
                },
            }
        )
        c.ingest_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "step_index": 2,
                    "tool_name": "update_focus",
                    "state": "ACTIVE",
                    "tool_info": {"name": "update_focus", "parameters": {"focus": "Reading server.py"}},
                },
            }
        )
        c.ingest_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "step_index": 3,
                    "tool_name": "read_file",
                    "state": "ACTIVE",
                    "tool_info": {
                        "name": "read_file",
                        "parameters": {"Path": "/repo/src/server.py", "StartLine": 10, "EndLine": 45},
                    },
                },
            }
        )
        # DONE update omits tool_info -> must preserve Path/StartLine/EndLine from ACTIVE
        c.ingest_event(
            {
                "event": "step_update",
                "step_update": {"step_type": "tool", "step_index": 3, "tool_name": "read_file", "state": "DONE", "duration_seconds": 0.4},
            }
        )
        c.ingest_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "step_index": 4,
                    "state": "DONE",
                    "duration_seconds": 7.8,
                    "usage": {"thinking_tokens": 215, "output_tokens": 90},
                },
            }
        )
        c.ingest_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "step_index": 5,
                    "tool_name": "edit_file",
                    "state": "DONE",
                    "tool_info": {
                        "name": "edit_file",
                        "parameters": {
                            "Path": "/repo/src/server.py",
                            "Edits": [
                                {"Target": "a = 1", "Replacement": "a = 2\nb = 3"},
                                {"Target": "old1\nold2", "Replacement": "new1"},
                            ],
                        },
                    },
                },
            }
        )

        rec = c.build_record(
            response_text="已完成修复。",
            completed_at="2026-12-08T17:00:10+08:00",
            duration_seconds=286343.69,
            outcome="completed",
        )
        assert rec is not None
        # Cumulative AGY duration (286343.69s) must be clamped to wall-clock duration (10.0s)
        self.assertEqual(rec["duration_seconds"], 10.0)
        self.assertEqual(rec["focus"], "Reading server.py")
        self.assertEqual(
            rec["checklist"],
            [
                {"title": "Read file", "status": "in_progress"},
                {"title": "Apply fix", "status": "pending"},
            ],
        )
        self.assertEqual(len(rec["steps"]), 3)
        self.assertEqual(rec["steps"][0]["kind"], "tool")
        self.assertEqual(rec["steps"][0]["tool_name"], "read_file")
        self.assertEqual(rec["steps"][0]["params"], {"Path": "/repo/src/server.py", "StartLine": 10, "EndLine": 45})
        self.assertEqual(
            rec["steps"][1],
            {
                "kind": "thought",
                "step_index": "ag-thought-4",
                "duration_seconds": 7.8,
                "text": None,
                "thinking_tokens": 215,
            },
        )
        self.assertEqual(rec["steps"][2]["kind"], "tool")
        self.assertEqual(rec["steps"][2]["params"]["DiffAdd"], 3)
        self.assertEqual(rec["steps"][2]["params"]["DiffDel"], 3)
        self.assertNotIn("Edits", rec["steps"][2]["params"])

    def test_claude_line_handler_emits_thinking_checklist_and_tool_results(self) -> None:
        events: list[dict] = []
        state = {"response_text": "", "error": None, "usage": None, "step_idx": 0}
        on_line = _make_claude_line_handler(state, events.append)

        lines = [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "thinking", "thinking": "Let me inspect app.py first."},
                            {
                                "type": "tool_use",
                                "id": "tu-1",
                                "name": "TodoWrite",
                                "input": {
                                    "todos": [
                                        {"content": "Inspect app.py", "status": "in_progress", "activeForm": "Inspecting app.py"},
                                        {"content": "Run pytest", "status": "pending"},
                                    ]
                                },
                            },
                            {
                                "type": "tool_use",
                                "id": "tu-2",
                                "name": "Read",
                                "input": {"file_path": "/repo/app.py", "offset": 5, "limit": 20},
                            },
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-2", "is_error": False}]},
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu-3",
                                "name": "Edit",
                                "input": {"file_path": "/repo/app.py", "old_string": "x = 1", "new_string": "x = 2\ny = 3"},
                            },
                            {"type": "text", "text": "Done updating app.py."},
                        ]
                    },
                }
            ),
            json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-3"}]}}),
        ]
        for ln in lines:
            on_line(ln)

        c = TurnTraceCollector(
            trace_id="cc-1",
            conversation_id="conv-1",
            harness="claude",
            prompt="update app.py",
        )
        for ev in events:
            c.ingest_event(ev)
        rec = c.build_record(response_text=state["response_text"], duration_seconds=4.2, outcome="completed")
        assert rec is not None
        self.assertEqual(
            rec["checklist"],
            [
                {"title": "Inspect app.py", "status": "in_progress"},
                {"title": "Run pytest", "status": "pending"},
            ],
        )
        self.assertEqual(rec["focus"], "Inspecting app.py")
        self.assertEqual([s["kind"] for s in rec["steps"]], ["thought", "tool", "tool"])
        self.assertEqual(rec["steps"][0]["text"], "Let me inspect app.py first.")
        read_step = rec["steps"][1]
        self.assertEqual(read_step["state"], "DONE")
        self.assertEqual(read_step["params"]["Path"], "/repo/app.py")
        self.assertEqual(read_step["params"]["StartLine"], 5)
        self.assertEqual(read_step["params"]["EndLine"], 24)
        edit_step = rec["steps"][2]
        self.assertEqual(edit_step["state"], "DONE")
        self.assertEqual(edit_step["params"]["DiffAdd"], 2)
        self.assertEqual(edit_step["params"]["DiffDel"], 1)

    def test_codex_line_handler_no_duplicates_with_reasoning_todolist_and_file_change(self) -> None:
        events: list[dict] = []
        state = {"response_text": "", "error": None, "usage": None, "step_idx": 0}
        on_line = _make_codex_line_handler(state, events.append)

        lines = [
            json.dumps({"type": "item.started", "item": {"id": "rs-1", "type": "reasoning", "text": ""}}),
            json.dumps({"type": "item.completed", "item": {"id": "rs-1", "type": "reasoning", "text": "Planning verification"}}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "td-1",
                        "type": "todo_list",
                        "items": [
                            {"text": "Run unit tests", "completed": True},
                            {"text": "Update README", "completed": False},
                        ],
                    },
                }
            ),
            json.dumps({"type": "item.started", "item": {"id": "cmd-1", "type": "command_execution", "command": "pytest -q"}}),
            json.dumps({"type": "item.completed", "item": {"id": "cmd-1", "type": "command_execution", "command": "pytest -q", "exit_code": 0}}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "fc-1",
                        "type": "file_change",
                        "changes": [
                            {"path": "/repo/a.py", "kind": "update", "diff": "--- a.py\n+++ a.py\n@@ -1,2 +1,3 @@\n-old\n+new1\n+new2"},
                            {"path": "/repo/b.py", "kind": "add", "diff": "+hello"},
                        ],
                    },
                }
            ),
            json.dumps({"type": "item.completed", "item": {"id": "msg-1", "type": "agent_message", "text": "All good."}}),
        ]
        for ln in lines:
            on_line(ln)

        c = TurnTraceCollector(trace_id="cx-1", conversation_id="conv-cx", harness="codex", prompt="verify")
        for ev in events:
            c.ingest_event(ev)
        rec = c.build_record(response_text=state["response_text"], duration_seconds=6.1, outcome="completed")
        assert rec is not None
        self.assertEqual(
            rec["checklist"],
            [
                {"title": "Run unit tests", "status": "done"},
                {"title": "Update README", "status": "pending"},
            ],
        )
        # Exact 4 steps: 1 thought + 1 command_execution (deduplicated!) + 2 file_change files
        self.assertEqual(len(rec["steps"]), 4)
        self.assertEqual(rec["steps"][0]["kind"], "thought")
        self.assertEqual(rec["steps"][0]["text"], "Planning verification")
        self.assertEqual(rec["steps"][1]["tool_name"], "run_command")
        self.assertEqual(rec["steps"][1]["state"], "DONE")
        self.assertEqual(rec["steps"][2]["tool_name"], "edit_file")
        self.assertEqual(rec["steps"][2]["params"]["DiffAdd"], 2)
        self.assertEqual(rec["steps"][2]["params"]["DiffDel"], 1)
        self.assertEqual(rec["steps"][3]["tool_name"], "write_file")
        self.assertEqual(rec["steps"][3]["params"]["DiffAdd"], 1)
        self.assertEqual(rec["steps"][3]["params"]["DiffDel"], 0)

    def test_codex_nonfatal_service_tier_warning_does_not_fail_turn(self) -> None:
        events: list[dict] = []
        state: dict = {"response_text": "", "error": None, "warnings": [], "turn_failed": False, "usage": None, "step_idx": 0}
        on_line = _make_codex_line_handler(state, events.append)

        warning_msg = (
            "Configured service tier `priority` is not advertised as supported for model "
            "`yundu/gpt-6.2-sol` and will be omitted from requests."
        )
        for ln in (
            json.dumps({"type": "item.completed", "item": {"id": "err-0", "type": "error", "message": warning_msg}}),
            json.dumps({"type": "item.completed", "item": {"id": "msg-0", "type": "agent_message", "phase": "commentary", "text": "Explicit commentary."}}),
            json.dumps({"type": "item.completed", "item": {"id": "msg-1", "type": "agent_message", "text": "Checking status."}}),
            json.dumps({"type": "item.started", "item": {"id": "cmd-c1", "type": "command_execution", "command": "echo hi"}}),
            json.dumps({"type": "item.completed", "item": {"id": "cmd-c1", "type": "command_execution", "command": "echo hi", "exit_code": 0}}),
            json.dumps({"type": "item.completed", "item": {"id": "msg-2", "type": "agent_message", "text": "All tasks complete."}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
        ):
            on_line(ln)

        self.assertIsNone(state["error"])
        self.assertEqual(state["warnings"], [warning_msg])
        self.assertEqual(state["response_text"], "All tasks complete.")
        commentaries = [
            ev["step_update"]["text"]
            for ev in events
            if ev.get("event") == "step_update" and ev["step_update"].get("step_type") == "commentary"
        ]
        self.assertEqual(commentaries, ["Explicit commentary.", "Checking status."])
        deltas = [
            ev["step_update"]["text_delta"]
            for ev in events
            if ev.get("event") == "step_update" and ev["step_update"].get("step_type") == "agent_response"
        ]
        self.assertEqual(deltas, ["All tasks complete."])

        # Trace collector must preserve commentary steps
        c = TurnTraceCollector(trace_id="cx-cm", conversation_id="conv-cm", harness="codex", prompt="status")
        for ev in events:
            c.ingest_event(ev)
        rec = c.build_record(response_text=state["response_text"], duration_seconds=3.0, outcome="completed")
        assert rec is not None
        self.assertEqual([s["kind"] for s in rec["steps"]], ["commentary", "commentary", "tool"])

        # Real turn.failed must still record error
        on_line(json.dumps({"type": "turn.failed", "error": {"message": "rate limit exceeded"}}))
        self.assertTrue(state["turn_failed"])
        self.assertEqual(state["error"], "rate limit exceeded")

    def test_codex_line_handler_custom_tool_call_and_dynamic_tool_error(self) -> None:
        events: list[dict] = []
        state: dict = {"response_text": "", "error": None, "warnings": [], "turn_failed": False, "usage": None, "step_idx": 0}
        on_line = _make_codex_line_handler(state, events.append)

        for ln in (
            json.dumps(
                {
                    "type": "item.started",
                    "item": {
                        "id": "ctc-1",
                        "type": "custom_tool_call",
                        "name": "exec",
                        "input": "const res = await tools.exec_command({cmd: 'ssh 955 ls'})\nconsole.log(res)",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "ctc-1",
                        "type": "custom_tool_call",
                        "name": "exec",
                        "input": "const res = await tools.exec_command({cmd: 'ssh 955 ls'})\nconsole.log(res)",
                        "status": "completed",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "dt-1",
                        "type": "dynamic_tool_call",
                        "name": "lookup_metric",
                        "arguments": json.dumps({"Query": "o-lora nav"}),
                        "status": "failed",
                    },
                }
            ),
        ):
            on_line(ln)

        tool_updates = [
            ev["step_update"]
            for ev in events
            if ev.get("event") == "step_update" and ev["step_update"].get("step_type") == "tool"
        ]
        self.assertEqual(len(tool_updates), 3)
        self.assertEqual(tool_updates[0]["tool_name"], "exec")
        self.assertEqual(tool_updates[0]["state"], "ACTIVE")
        self.assertIn("ssh 955 ls", tool_updates[0]["tool_info"]["parameters"]["CommandLine"])
        self.assertEqual(tool_updates[1]["tool_name"], "exec")
        self.assertEqual(tool_updates[1]["state"], "DONE")
        self.assertEqual(tool_updates[2]["tool_name"], "lookup_metric")
        self.assertEqual(tool_updates[2]["state"], "ERROR")
        self.assertEqual(tool_updates[2]["tool_info"]["parameters"]["Query"], "o-lora nav")

    def test_kimi_line_handler_think_and_tools(self) -> None:
        events: list[dict] = []
        state = {"response_text": "", "error": None, "usage": None, "step_idx": 0}
        on_line = _make_kimi_line_handler(state, events.append)

        on_line(
            json.dumps(
                {
                    "role": "assistant",
                    "content": [{"type": "think", "think": "Need to run tests"}],
                    "tool_calls": [
                        {"id": "call_1", "function": {"name": "run_command", "arguments": '{"CommandLine": "pytest"}'}}
                    ],
                }
            )
        )
        on_line(json.dumps({"role": "tool", "tool_call_id": "call_1", "content": "ok"}))
        on_line(json.dumps({"role": "assistant", "content": [{"type": "text", "text": "Passed."}]}))

        c = TurnTraceCollector(trace_id="km-1", conversation_id="conv-km", harness="kimi", prompt="test")
        for ev in events:
            c.ingest_event(ev)
        rec = c.build_record(response_text=state["response_text"], outcome="completed")
        assert rec is not None
        self.assertEqual(len(rec["steps"]), 2)
        self.assertEqual(rec["steps"][0]["kind"], "thought")
        self.assertEqual(rec["steps"][0]["text"], "Need to run tests")
        self.assertEqual(rec["steps"][1]["tool_name"], "run_command")
        self.assertEqual(rec["steps"][1]["state"], "DONE")

    def test_persist_and_attach_traces_to_turns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            traces_dir = Path(td) / "traces"
            p_hash_1 = hashlib.sha256("First question".encode("utf-8")).hexdigest()[:16]
            r_hash_1 = hashlib.sha256("First answer".encode("utf-8")).hexdigest()[:16]
            p_hash_dup = hashlib.sha256("Same prompt".encode("utf-8")).hexdigest()[:16]
            r_hash_dup = hashlib.sha256("Same reply".encode("utf-8")).hexdigest()[:16]

            recs = [
                {
                    "schema_version": 1,
                    "trace_id": "t-exact",
                    "thread_name": "ProjX",
                    "conversation_id": "conv-x",
                    "harness": "agy",
                    "started_at": "2026-12-08T10:00:00+08:00",
                    "completed_at": "2026-12-08T10:00:12+08:00",
                    "duration_seconds": 12.0,
                    "prompt_hash": "0000",
                    "response_hash": "1111",
                    "checklist": [{"title": "Step A", "status": "done"}],
                    "steps": [],
                },
                {
                    "schema_version": 1,
                    "trace_id": "t-hash",
                    "thread_name": "ProjX",
                    "conversation_id": "conv-x",
                    "harness": "claude",
                    "started_at": "2026-12-08T10:05:00+08:00",
                    "completed_at": "2026-12-08T10:05:08+08:00",
                    "duration_seconds": 8.0,
                    "prompt_hash": p_hash_1,
                    "response_hash": r_hash_1,
                    "checklist": [],
                    "steps": [{"kind": "thought", "duration_seconds": 2.0, "text": "hmm"}],
                },
                {
                    "schema_version": 1,
                    "trace_id": "t-dup-1",
                    "thread_name": "ProjX",
                    "conversation_id": "conv-x",
                    "harness": "codex",
                    "started_at": "2026-12-08T11:00:00+08:00",
                    "completed_at": "2026-12-08T11:00:05+08:00",
                    "duration_seconds": 5.0,
                    "prompt_hash": p_hash_dup,
                    "response_hash": r_hash_dup,
                    "checklist": [],
                    "steps": [{"kind": "tool", "tool_name": "run_command", "state": "DONE", "params": {"CommandLine": "ls"}}],
                },
            ]
            for r in recs:
                append_trace_record(traces_dir, r)

            loaded = load_trace_records(traces_dir, thread_name="ProjX", conversation_id="conv-x")
            self.assertEqual(len(loaded), 3)

            turns = [
                {
                    "turn_id": "t-exact",
                    "invocation_id": "t-exact",
                    "inputs": [{"text": "Other"}],
                    "outputs": [{"step_type": "PLANNER_RESPONSE", "text": "Other"}],
                },
                {
                    "turn_id": "ledger-2",
                    "invocation_id": "ledger-2",
                    "started_at": "2026-12-08T10:05:08+08:00",
                    "completed_at": "2026-12-08T10:05:08+08:00",
                    "inputs": [{"text": "First question"}],
                    "outputs": [{"step_type": "PLANNER_RESPONSE", "text": "First answer"}],
                },
                {
                    "turn_id": "ledger-3",
                    "invocation_id": "ledger-3",
                    "started_at": "2026-12-08T11:00:05+08:00",
                    "completed_at": "2026-12-08T11:00:05+08:00",
                    "inputs": [{"text": "Same prompt"}],
                    "outputs": [{"step_type": "PLANNER_RESPONSE", "text": "Same reply"}],
                },
                {
                    "turn_id": "ledger-4",
                    "invocation_id": "ledger-4",
                    "started_at": "2026-12-08T12:00:00+08:00",
                    "completed_at": "2026-12-08T12:00:00+08:00",
                    "inputs": [{"text": "Same prompt"}],
                    "outputs": [{"step_type": "PLANNER_RESPONSE", "text": "Same reply"}],
                },
            ]

            hydrated = attach_traces_to_turns(turns, traces_dir=traces_dir, thread_name="ProjX", conversation_id="conv-x")
            self.assertEqual(hydrated[0]["trace"]["trace_id"], "t-exact")
            self.assertEqual(hydrated[1]["trace"]["trace_id"], "t-hash")
            self.assertEqual(hydrated[2]["trace"]["trace_id"], "t-dup-1")
            # t-dup-1 was already consumed, so turn 4 must NOT get a duplicate trace
            self.assertNotIn("trace", hydrated[3])
