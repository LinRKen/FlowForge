#!/usr/bin/env python3
"""Minimal interactive probe for the local Codex app-server JSON-RPC protocol."""

from __future__ import annotations

import argparse
import json
import os
import select
import signal
import subprocess
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

DEFAULT_EVENTS_DIR = Path(__file__).resolve().parent / "events"


class ProtocolError(RuntimeError):
    pass


class AppServerProbe:
    def __init__(self, process: subprocess.Popen[bytes], event_file: Path) -> None:
        assert process.stdin is not None
        assert process.stdout is not None
        self.process = process
        self.stdin = process.stdin
        self.stdout = process.stdout
        self.event_file = event_file
        self.buffer = bytearray()
        self.lines: deque[bytes] = deque()
        self.next_id = 1
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.interrupt_requested = False
        self.interrupt_sent = False
        self.completion: dict[str, Any] | None = None

    def record(self, direction: str, message: Any) -> None:
        entry = {
            "recorded_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "direction": direction,
            "message": message,
        }
        with self.event_file.open("a", encoding="utf-8") as output:
            output.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())

    def send(self, message: dict[str, Any]) -> None:
        self.record("client", message)
        self.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        self.stdin.flush()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        request_id = self.next_id
        self.next_id += 1
        request: dict[str, Any] = {"method": method, "id": request_id}
        if params is not None:
            request["params"] = params
        self.send(request)

        while True:
            message = self.receive(timeout=0.25)
            if message is None:
                if self.process.poll() is not None:
                    raise ProtocolError(
                        f"app-server exited with code {self.process.returncode} before replying to {method}"
                    )
                continue
            if message.get("id") == request_id:
                if "error" in message:
                    raise ProtocolError(f"{method} failed: {message['error']}")
                result = message.get("result")
                if not isinstance(result, dict):
                    raise ProtocolError(f"{method} returned an invalid result: {result!r}")
                return result
            self.handle_unsolicited(message)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        notification: dict[str, Any] = {"method": method}
        if params is not None:
            notification["params"] = params
        self.send(notification)

    def receive(self, timeout: float) -> dict[str, Any] | None:
        if not self.lines:
            ready, _, _ = select.select([self.stdout], [], [], timeout)
            if not ready:
                return None
            chunk = os.read(self.stdout.fileno(), 65536)
            if not chunk:
                return None
            self.buffer.extend(chunk)
            while b"\n" in self.buffer:
                line, _, remainder = self.buffer.partition(b"\n")
                self.buffer = bytearray(remainder)
                if line.strip():
                    self.lines.append(line)
            if not self.lines:
                return None

        raw_line = self.lines.popleft()
        try:
            message = json.loads(raw_line)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.record("server_invalid", raw_line.decode("utf-8", errors="replace"))
            raise ProtocolError(f"invalid JSON-RPC line from app-server: {exc}") from exc
        if not isinstance(message, dict):
            self.record("server_invalid", message)
            raise ProtocolError(f"expected a JSON-RPC object, received {type(message).__name__}")
        self.record("server", message)
        return message

    def handle_unsolicited(self, message: dict[str, Any]) -> None:
        # Server requests need a response. This probe intentionally does not
        # approve actions; its threads use a read-only sandbox.
        if "id" in message and isinstance(message.get("method"), str):
            self.send({
                "id": message["id"],
                "error": {"code": -32601, "message": "This probe does not handle server requests."},
            })
            print(f"app-server request not handled: {message['method']}", file=sys.stderr)
            return

        method = message.get("method")
        params = message.get("params")
        if method == "turn/started" and isinstance(params, dict):
            turn = params.get("turn")
            if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                self.turn_id = turn["id"]
        elif method == "turn/completed" and isinstance(params, dict):
            turn = params.get("turn")
            if isinstance(turn, dict) and turn.get("id") == self.turn_id:
                self.completion = params
                status = turn.get("status", "unknown")
                print(f"\nTurn finished: {status}")
        elif method == "item/agentMessage/delta" and isinstance(params, dict):
            delta = params.get("delta")
            if isinstance(delta, str):
                print(delta, end="", flush=True)

    def run_turn(self, completion_timeout: float) -> dict[str, Any] | None:
        old_handler = signal.getsignal(signal.SIGINT)
        interrupt_deadline: float | None = None

        def request_interrupt(_signum: int, _frame: Any) -> None:
            self.interrupt_requested = True

        signal.signal(signal.SIGINT, request_interrupt)
        try:
            while self.completion is None:
                if self.interrupt_requested and not self.interrupt_sent:
                    if self.thread_id is None or self.turn_id is None:
                        print("Interrupt requested; waiting for the turn ID...", file=sys.stderr)
                    else:
                        self.interrupt_sent = True
                        print("\nSending turn/interrupt...", file=sys.stderr)
                        self.request("turn/interrupt", {
                            "threadId": self.thread_id,
                            "turnId": self.turn_id,
                        })
                        interrupt_deadline = time.monotonic() + completion_timeout

                if interrupt_deadline is not None and time.monotonic() >= interrupt_deadline:
                    print("No turn/completed event after interrupt; final status is unknown.", file=sys.stderr)
                    return None

                message = self.receive(timeout=0.25)
                if message is not None:
                    self.handle_unsolicited(message)
                elif self.process.poll() is not None:
                    print("app-server exited before turn/completed; final status is unknown.", file=sys.stderr)
                    return None
            return self.completion
        finally:
            signal.signal(signal.SIGINT, old_handler)


def read_prompt(args: argparse.Namespace) -> str:
    if args.prompt is not None:
        prompt = args.prompt
    elif args.prompt_file is not None:
        prompt = args.prompt_file.read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        prompt = sys.stdin.read()
    else:
        raise ValueError("Provide --prompt, --prompt-file, or pipe prompt text on stdin.")
    if not prompt.strip():
        raise ValueError("Prompt must not be empty.")
    return prompt


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Start or resume a Codex app-server thread, stream its events, and record the protocol."
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--prompt", help="Prompt text to send as one turn.")
    source.add_argument("--prompt-file", type=Path, help="Read the prompt from a UTF-8 file.")
    parser.add_argument("--thread", help="Resume an existing thread ID instead of starting a new thread.")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Thread working directory (default: current directory).")
    parser.add_argument("--codex", default="codex", help="Codex executable (default: codex from PATH).")
    parser.add_argument("--events-dir", type=Path, default=DEFAULT_EVENTS_DIR, help="Directory for JSONL protocol records.")
    parser.add_argument("--interrupt-timeout", type=float, default=30.0, help="Seconds to wait for turn/completed after Ctrl+C (default: 30).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = create_parser().parse_args(argv)
    try:
        prompt = read_prompt(args)
        cwd = args.cwd.expanduser().resolve(strict=True)
        if not cwd.is_dir():
            raise ValueError(f"--cwd is not a directory: {cwd}")
        if args.interrupt_timeout <= 0:
            raise ValueError("--interrupt-timeout must be greater than zero.")
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    args.events_dir.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now().astimezone()
    run_id = uuid4().hex
    stem = f"{started_at:%Y%m%dT%H%M%S_%f%z}_{run_id}"
    event_file = args.events_dir / f"{stem}.jsonl"
    stderr_file = args.events_dir / f"{stem}.stderr.log"
    request_id = str(uuid4())

    try:
        with stderr_file.open("xb") as server_stderr:
            process = subprocess.Popen(
                [args.codex, "app-server", "--stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=server_stderr,
                cwd=cwd,
                # The terminal's Ctrl+C should reach this client so it can
                # send turn/interrupt, not kill the app-server process directly.
                start_new_session=True,
            )
            probe = AppServerProbe(process, event_file)
            try:
                probe.request("initialize", {
                    "clientInfo": {
                        "name": "flowforge-app-server-probe",
                        "title": "FlowForge app-server experiment",
                        "version": "0.1.0",
                    },
                    "capabilities": {"experimentalApi": False},
                })
                probe.notify("initialized")

                thread_params: dict[str, Any] = {
                    "approvalPolicy": "never",
                    "cwd": str(cwd),
                    "sandbox": "read-only",
                }
                if args.thread:
                    thread_params["threadId"] = args.thread
                    thread_result = probe.request("thread/resume", thread_params)
                else:
                    thread_result = probe.request("thread/start", thread_params)
                thread = thread_result.get("thread")
                if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
                    raise ProtocolError(f"thread method returned no thread ID: {thread_result!r}")
                probe.thread_id = thread["id"]

                turn_result = probe.request("turn/start", {
                    "threadId": probe.thread_id,
                    "clientUserMessageId": request_id,
                    "input": [{"type": "text", "text": prompt}],
                })
                turn = turn_result.get("turn")
                if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
                    raise ProtocolError(f"turn/start returned no turn ID: {turn_result!r}")
                probe.turn_id = turn["id"]

                print(f"Thread ID: {probe.thread_id}", flush=True)
                print(f"Turn ID:   {probe.turn_id}", flush=True)
                print(f"Request ID: {request_id}", flush=True)
                print(f"Protocol log: {event_file}", flush=True)
                if turn.get("status") in {"completed", "interrupted", "failed"}:
                    probe.completion = {"threadId": probe.thread_id, "turn": turn}
                    print(f"Turn finished: {turn['status']}")
                else:
                    print("Turn running. Press Ctrl+C to request turn/interrupt.\n", flush=True)
                    probe.run_turn(args.interrupt_timeout)

                if probe.completion is not None:
                    final_turn = probe.completion.get("turn", {})
                    return 0 if final_turn.get("status") == "completed" else 1
                return 3
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
    except FileNotFoundError:
        print(f"Error: Codex executable not found: {args.codex}", file=sys.stderr)
        return 127
    except (OSError, ProtocolError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        print(f"Protocol log (if created): {event_file}", file=sys.stderr)
        print(f"app-server stderr: {stderr_file}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted before the turn was fully tracked; inspect the protocol log.", file=sys.stderr)
        print(f"Protocol log: {event_file}", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
