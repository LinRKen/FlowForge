#!/usr/bin/env python3
"""Passively watch one thread through the shared local Codex app-server daemon."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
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
DEFAULT_SOCKET = Path.home() / ".codex/app-server-control/app-server-control.sock"


class WatchError(RuntimeError):
    pass


class ThreadWatcher:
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
        self.stop_requested = False
        self.fragment_opcode: int | None = None
        self.fragment_payload = bytearray()
        self.turns: dict[str, dict[str, Any]] = {}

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

    def _read_more(self, timeout: float) -> bool:
        if self.process.poll() is not None:
            raise WatchError(f"app-server proxy exited with code {self.process.returncode}")
        ready, _, _ = select.select([self.stdout], [], [], max(0.0, timeout))
        if not ready:
            return False
        chunk = os.read(self.stdout.fileno(), 65536)
        if not chunk:
            raise WatchError("app-server proxy closed its output")
        self.buffer.extend(chunk)
        return True

    def websocket_handshake(self, timeout: float = 10.0) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request = (
            "GET / HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.stdin.write(request.encode("ascii"))
        self.stdin.flush()

        deadline = time.monotonic() + timeout
        marker = b"\r\n\r\n"
        while marker not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._read_more(remaining):
                raise WatchError("timed out waiting for WebSocket upgrade response from app-server proxy")
        header, _, remaining_bytes = self.buffer.partition(marker)
        self.buffer = bytearray(remaining_bytes)
        lines = header.decode("ascii", errors="replace").split("\r\n")
        if not lines or " 101 " not in f" {lines[0]} ":
            raise WatchError(f"app-server socket rejected WebSocket upgrade: {lines[0] if lines else header!r}")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, separator, value = line.partition(":")
            if separator:
                headers[name.strip().lower()] = value.strip()
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected_accept:
            raise WatchError("app-server socket returned an invalid WebSocket accept key")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        first = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header = first + bytes([0x80 | length])
        elif length <= 0xFFFF:
            header = first + bytes([0x80 | 126]) + length.to_bytes(2, "big")
        else:
            header = first + bytes([0x80 | 127]) + length.to_bytes(8, "big")
        mask = secrets.token_bytes(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.stdin.write(header + mask + masked)
        self.stdin.flush()

    def send(self, message: dict[str, Any]) -> None:
        self.record("client", message)
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_frame(0x1, payload)

    def _read_frame(self, deadline: float) -> tuple[bool, int, bytes] | None:
        while len(self.buffer) < 2:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._read_more(remaining):
                return None

        first, second = self.buffer[0], self.buffer[1]
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        header_length = 2
        if length == 126:
            header_length += 2
        elif length == 127:
            header_length += 8
        if masked:
            header_length += 4

        while len(self.buffer) < header_length:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._read_more(remaining):
                return None
        if length == 126:
            length = int.from_bytes(self.buffer[2:4], "big")
        elif length == 127:
            length = int.from_bytes(self.buffer[2:10], "big")
        if length > 64 * 1024 * 1024:
            raise WatchError(f"app-server WebSocket frame is unexpectedly large: {length} bytes")

        frame_length = header_length + length
        while len(self.buffer) < frame_length:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._read_more(remaining):
                return None
        mask_offset = header_length - 4 if masked else 0
        payload = bytes(self.buffer[header_length:frame_length])
        if masked:
            mask = self.buffer[mask_offset:header_length]
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        del self.buffer[:frame_length]
        return fin, opcode, payload

    def receive(self, timeout: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while True:
            frame = self._read_frame(deadline)
            if frame is None:
                return None
            fin, opcode, payload = frame

            if opcode == 0x8:
                raise WatchError("app-server closed the WebSocket connection")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                if self.fragment_opcode is not None:
                    raise WatchError("received a new WebSocket message before the previous fragmented message ended")
                if not fin:
                    self.fragment_opcode = opcode
                    self.fragment_payload = bytearray(payload)
                    continue
                message_payload = payload
            elif opcode == 0x0:
                if self.fragment_opcode is None:
                    raise WatchError("received an unexpected WebSocket continuation frame")
                self.fragment_payload.extend(payload)
                if not fin:
                    continue
                message_payload = bytes(self.fragment_payload)
                opcode = self.fragment_opcode
                self.fragment_opcode = None
                self.fragment_payload.clear()
            else:
                raise WatchError(f"received unsupported WebSocket opcode: {opcode}")

            if opcode != 0x1:
                continue
            try:
                message = json.loads(message_payload)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self.record("server_invalid", message_payload.decode("utf-8", errors="replace"))
                raise WatchError(f"invalid JSON-RPC WebSocket message: {exc}") from exc
            if not isinstance(message, dict):
                self.record("server_invalid", message)
                raise WatchError(f"expected a JSON-RPC object, received {type(message).__name__}")
            self.record("server", message)
            return message

    def request(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        request_id = self.next_id
        self.next_id += 1
        self.send({"method": method, "id": request_id, "params": params})
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise WatchError(
                    f"app-server proxy exited with code {self.process.returncode} before replying to {method}"
                )
            message = self.receive(timeout=min(0.25, max(0.0, deadline - time.monotonic())))
            if message is None:
                continue
            if message.get("id") == request_id:
                if "error" in message:
                    raise WatchError(f"{method} failed: {message['error']}")
                result = message.get("result")
                if not isinstance(result, dict):
                    raise WatchError(f"{method} returned an invalid result: {result!r}")
                return result
            self.describe_event(message)

        raise WatchError(f"timed out waiting for {method} response")

    def describe_event(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params")
        if not isinstance(method, str) or not isinstance(params, dict):
            return

        transcript = self.capture_turn_event(method, params)

        # Leave server-originated requests unanswered. The watcher is passive
        # and must not take over approvals intended for the interactive TUI.
        if "id" in message:
            print(f"[server request left unanswered] {method}", file=sys.stderr, flush=True)
            return

        if method in {"turn/started", "turn/completed", "item/started", "item/completed"}:
            turn = params.get("turn")
            turn_id = params.get("turnId")
            status = None
            if isinstance(turn, dict):
                turn_id = turn.get("id", turn_id)
                status = turn.get("status")
            item = params.get("item")
            item_type = item.get("type") if isinstance(item, dict) else None
            fields = [f"thread={params.get('threadId', self.thread_id)}"]
            if turn_id:
                fields.append(f"turn={turn_id}")
            if status:
                fields.append(f"status={status}")
            if item_type:
                fields.append(f"item={item_type}")
            print(f"[event] {method} {' '.join(fields)}", flush=True)

        if transcript is not None:
            input_preview = self.preview(transcript["input"])
            output_preview = self.preview(transcript["output"])
            print(
                f"[turn transcript] status={transcript['status']} "
                f"input={input_preview!r} output={output_preview!r}",
                flush=True,
            )

    @staticmethod
    def content_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(ThreadWatcher.content_text(part) for part in content)
        if isinstance(content, dict):
            text = content.get("text")
            if isinstance(text, str):
                return text
            return ThreadWatcher.content_text(content.get("content", []))
        return ""

    @staticmethod
    def preview(text: str, limit: int = 160) -> str:
        compact = " ".join(text.split())
        return compact if len(compact) <= limit else compact[: limit - 1] + "…"

    def capture_turn_event(
        self, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        turn = params.get("turn")
        turn_id = params.get("turnId")
        if isinstance(turn, dict):
            turn_id = turn.get("id", turn_id)
        if not isinstance(turn_id, str):
            return None

        state = self.turns.setdefault(
            turn_id,
            {
                "thread_id": params.get("threadId", self.thread_id),
                "turn_id": turn_id,
                "source": "unknown",
                "status": "unknown",
                "inputs": {},
                "outputs": {},
            },
        )
        if method == "turn/started":
            state["status"] = (
                turn.get("status", "inProgress") if isinstance(turn, dict) else "inProgress"
            )
        elif method in {"item/started", "item/completed"}:
            item = params.get("item")
            if isinstance(item, dict):
                item_id = str(item.get("id", "unknown-item"))
                if item.get("type") == "userMessage":
                    content = item.get("content", [])
                    state["inputs"][item_id] = {
                        "item_id": item_id,
                        "text": self.content_text(content),
                        "content": content,
                    }
                elif item.get("type") == "agentMessage":
                    output = state["outputs"].setdefault(
                        item_id, {"item_id": item_id, "text": ""}
                    )
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        output["text"] = text
        elif method == "item/agentMessage/delta":
            item_id = params.get("itemId")
            delta = params.get("delta")
            if isinstance(item_id, str) and isinstance(delta, str):
                output = state["outputs"].setdefault(
                    item_id, {"item_id": item_id, "text": ""}
                )
                output["text"] += delta
        elif method == "turn/completed":
            if isinstance(turn, dict):
                state["status"] = turn.get("status", state["status"])
            inputs = list(state["inputs"].values())
            outputs = list(state["outputs"].values())
            transcript = {
                "record_type": "turn_transcript",
                "thread_id": state["thread_id"],
                "turn_id": turn_id,
                "source": state["source"],
                "status": state["status"],
                "input": "\n".join(entry["text"] for entry in inputs),
                "input_items": inputs,
                "output": "\n".join(entry["text"] for entry in outputs),
                "output_items": outputs,
            }
            self.record("derived", transcript)
            self.turns.pop(turn_id, None)
            return transcript
        return None

    def watch(self) -> None:
        while not self.stop_requested:
            if self.process.poll() is not None:
                raise WatchError(f"app-server proxy exited with code {self.process.returncode}")
            message = self.receive(timeout=0.5)
            if message is not None:
                self.describe_event(message)

    def unsubscribe(self) -> None:
        if self.thread_id is None or self.process.poll() is not None:
            return
        try:
            self.request("thread/unsubscribe", {"threadId": self.thread_id}, timeout=3.0)
            print("Stopped watching the thread.", flush=True)
        except (OSError, WatchError) as exc:
            print(f"Could not confirm thread unsubscribe: {exc}", file=sys.stderr, flush=True)


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Passively record app-server messages for an existing Codex thread."
    )
    parser.add_argument("--thread", required=True, help="Existing Codex thread UUID to watch.")
    parser.add_argument(
        "--socket",
        type=Path,
        default=DEFAULT_SOCKET,
        help=f"Shared app-server daemon socket (default: {DEFAULT_SOCKET}).",
    )
    parser.add_argument("--codex", default="codex", help="Codex executable (default: codex from PATH).")
    parser.add_argument("--events-dir", type=Path, default=DEFAULT_EVENTS_DIR, help="Directory for JSONL protocol records.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = create_parser().parse_args(argv)
    socket_path = args.socket.expanduser()
    if not socket_path.is_absolute():
        print("Error: --socket must be an absolute path.", file=sys.stderr)
        return 2
    if not socket_path.exists():
        print(f"Error: app-server socket does not exist: {socket_path}", file=sys.stderr)
        print("Start the daemon with: codex app-server daemon start", file=sys.stderr)
        return 2

    args.events_dir.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now().astimezone()
    stem = f"{started_at:%Y%m%dT%H%M%S_%f%z}_{uuid4().hex}"
    event_file = args.events_dir / f"{stem}.jsonl"
    stderr_file = args.events_dir / f"{stem}.stderr.log"

    try:
        with stderr_file.open("xb") as server_stderr:
            process = subprocess.Popen(
                [args.codex, "app-server", "proxy", "--sock", str(socket_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=server_stderr,
                start_new_session=True,
            )
            watcher = ThreadWatcher(process, event_file)
            try:
                watcher.websocket_handshake()
                watcher.request("initialize", {
                    "clientInfo": {
                        "name": "flowforge-thread-watch",
                        "title": "FlowForge thread watch experiment",
                        "version": "0.1.0",
                    },
                    "capabilities": {"experimentalApi": False},
                })
                watcher.send({"method": "initialized"})

                # Pass only the ID: resuming should not change the thread's
                # cwd, sandbox, model, or approval policy for this experiment.
                result = watcher.request("thread/resume", {
                    "threadId": args.thread,
                    "excludeTurns": True,
                })
                thread = result.get("thread")
                if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
                    raise WatchError(f"thread/resume returned no thread ID: {result!r}")
                watcher.thread_id = thread["id"]
                if watcher.thread_id != args.thread:
                    raise WatchError(
                        f"resumed thread ID {watcher.thread_id} does not match requested ID {args.thread}"
                    )

                print(f"Watching thread: {watcher.thread_id}", flush=True)
                print(f"Protocol log: {event_file}", flush=True)
                print("This process will not send prompts or approve requests. Press Ctrl+C to stop watching.\n", flush=True)

                def stop_watching(_signum: int, _frame: Any) -> None:
                    watcher.stop_requested = True

                old_handler = signal.signal(signal.SIGINT, stop_watching)
                try:
                    watcher.watch()
                finally:
                    signal.signal(signal.SIGINT, old_handler)
                    watcher.unsubscribe()
                return 0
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
    except (OSError, WatchError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        print(f"Protocol log (if created): {event_file}", file=sys.stderr)
        print(f"app-server proxy stderr: {stderr_file}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
