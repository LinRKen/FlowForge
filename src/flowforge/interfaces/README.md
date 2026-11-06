# Interfaces

The interface layer reads the raw JSONL files written by the app-server listener and exposes them to later scripts. It does not send prompts or subscribe to app-server. A log contains the protocol messages the listener observed; it is not a retroactive export of the complete Codex thread, and gaps around listener startup or disconnection remain gaps. The default protocol-log directory and follow-mode timezone come from config.yaml when present. CLI --log-dir overrides the configured directory, and --config selects another configuration file.

## Raw protocol records

Each ProtocolRecord preserves the listener record shape:

~~~json
{
  "recorded_at": "2026-11-04T15:22:52.809+08:00",
  "direction": "server",
  "message": {
    "method": "turn/completed",
    "params": {}
  }
}
~~~

Read all records for a thread across its daily logs:

~~~python
from flowforge.interfaces import iter_records

for record in iter_records("<thread-id>"):
    print(record.method, record.message)
~~~

The record provides read-only accessors for method, params, thread_id, turn_id, and item_type. Use day, direction, method, or turn_id to narrow the results. The accessors support filtering while message remains unchanged.

follow_records waits for new lines in today's log and rolls over to the next Asia/Shanghai day. By default it starts at the current end of the file; pass from_beginning=True to consume existing lines too.

## Turn input/output view

Turn records provide a derived view grouped by app-server threadId and turnId:

~~~python
from flowforge.interfaces import iter_records, iter_turns

for turn in iter_turns(iter_records("<thread-id>")):
    print(turn.turn_id, turn.status, turn.inputs, turn.outputs)
~~~

The view groups userMessage items as inputs and agentMessage items as outputs. It emits a turn when turn/completed arrives and retains the reported status, including interrupted or failed. Assistant output includes its item phase and whether the item itself completed. The source remains unknown because app-server events do not reliably distinguish TUI from FlowForge submissions.

start_observed indicates whether the listener log contains turn/started for that turn. If the listener attached late or disconnected, missing input or output events cannot be reconstructed with certainty; consumers should inspect start_observed and the actual items before treating a turn as complete evidence.

Follow newly completed turns from the command line:

~~~bash
PYTHONPATH=src python3 -m flowforge.interfaces.turns \
  --thread '<thread-id>' \
  --follow
~~~

Add --from-beginning to process records already present in today's log. For one-time output, omit --follow and optionally supply --day YYYY-MM-DD. The command prints one JSON object per completed turn. Ctrl+C exits with 130; malformed records return 2.
