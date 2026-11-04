# Codex app-server probe

## Watch an existing thread

`app_server_watch.py` passively connects to the shared local app-server daemon through `codex app-server proxy`, establishes the WebSocket transport used by the daemon socket, and resumes an existing thread. It sends no prompt, does not start or interrupt a turn, and passes no thread configuration overrides. It records every JSON-RPC message to a new JSONL file. Pressing Ctrl+C unsubscribes this watcher and disconnects its proxy; it does not stop the daemon or interrupt the TUI's turn.

Check the daemon and socket first:

```bash
codex app-server daemon start
codex app-server daemon version
```

Start the watcher in terminal 1, using a dedicated test thread:

```bash
python3 experiments/app-server/app_server_watch.py --thread '<thread-id>'
```

If `daemon version` reports a different socket path, pass it explicitly with `--socket '<absolute-path>'`.

In terminal 2, resume that same thread through the same socket:

```bash
codex resume '<thread-id>' --remote unix:///home/lrk/.codex/app-server-control/app-server-control.sock
```

Send a harmless prompt from the TUI, then inspect the watcher's JSONL path for messages such as `turn/started`, `item/agentMessage/delta`, and `turn/completed`. Every raw protocol message is retained. When a turn completes, the watcher also appends a derived record whose `message.record_type` is `turn_transcript`; it combines the input, assistant output, status, thread ID, and turn ID. The console prints a short input/output preview. The source is marked `unknown` because these events do not identify which local client submitted the user message. The experiment is successful only if the watcher receives live events generated after `thread/resume`; the resume response alone only proves that the thread could be loaded.

Then test TUI interruption with a long, harmless response and Ctrl+C in the TUI. Check whether the watcher receives `turn/completed` with status `interrupted`. If it receives no completion event, do not infer interruption from silence; inspect the thread history/status separately. Keep the watcher running until after the TUI turn ends so it can capture the full event sequence.

This experiment records protocol traffic but cannot reliably classify turns as `tui` or `ff`; the transcript uses `source: "unknown"` unless a future protocol field can establish the origin. Use a dedicated test thread and do not send unrelated work to it during the experiment.

This small terminal client demonstrates the installed Codex CLI app-server protocol. It can start a new thread or resume an existing thread, submit one prompt, stream assistant text, record every JSON-RPC message, and request an explicit turn interruption with Ctrl+C. It does not add FlowForge metadata to the prompt. A local UUID is sent through the protocol's `clientUserMessageId` field and is recorded alongside the returned `threadId` and `turnId`.

The probe was built against the local `codex-cli 0.166.0` schema generated with `codex app-server generate-json-schema`. The app-server API is experimental; check the installed CLI help and regenerate the schema if an upgrade changes the protocol.

## Try it

From the FlowForge repository, send a short conversational prompt:

```bash
python3 experiments/app-server/app_server_probe.py \
  --prompt '只回复：app-server ready。'
```

The script prints the `thread_id`, `turn_id`, and local `request_id`. Start with a new thread for the first test. To continue a thread later, when no other Codex process is controlling it, pass its printed ID:

```bash
python3 experiments/app-server/app_server_probe.py \
  --thread '<thread-id>' \
  --prompt '继续回复：thread resumed。'
```

To try interruption, start a prompt that produces a long response, then press Ctrl+C in the probe terminal:

```bash
python3 experiments/app-server/app_server_probe.py \
  --prompt '从1开始逐个输出整数，一直数到100000，每行一个数字，不要省略。'
```

Ctrl+C is handled by sending `turn/interrupt` with the active `threadId` and `turnId`. The probe then waits up to 30 seconds for `turn/completed`. If no completion event arrives or the server exits, it reports the result as unknown instead of inferring an interruption.

The experiment uses the `read-only` sandbox and sets approval policy to `never`; use simple conversational prompts. It does not approve server requests, run an interactive TUI, or attach to a TUI session controlled through `codex queue`. Do not run it against a thread that is simultaneously open in an interactive Codex session; concurrent control of one thread has not been tested. Ctrl+C in this probe requests an app-server turn interruption. It cannot observe Ctrl+C pressed in a separate TUI.

## Records

Each run writes a `.jsonl` protocol log and an app-server stderr log under `experiments/app-server/events/`. Every JSON-RPC object is retained as received or sent, wrapped with a local timestamp and direction (`server` or `client`); this includes the prompt and response content. Completed turns also get a derived transcript record in the same file, so you can read the full input and output without joining the user-message content and assistant text deltas yourself. Raw protocol messages remain available for verification. This records protocol messages, not raw stdout bytes or a rendered transcript. The logs are local experiment output and are ignored by Git.

To print completed transcripts from a log file:

```bash
jq 'select(.direction == "derived") | .message' /path/to/run.jsonl
```

Return codes: `0` means the server reported `completed`; `1` means the turn ended as `interrupted` or `failed`; `2` means setup/protocol failure; `3` means the final status could not be confirmed; `127` means the Codex executable was not found.
