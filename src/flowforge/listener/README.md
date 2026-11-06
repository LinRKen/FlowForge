# App-server listener

The listener passively subscribes to one existing Codex thread through the shared local app-server daemon. It does not send prompts, approve server requests, interrupt turns, or combine protocol events into transcripts.

Start the shared daemon with codex app-server daemon start, then run from the repository root:

~~~bash
PYTHONPATH=src python3 -m flowforge.listener.app_server --thread '<thread-id>'
~~~

The listener reads the app-server socket, Codex executable, protocol-log directory, and timezone from config.yaml when present; otherwise it uses built-in defaults. Command-line options override configuration, and --config selects another YAML file. Relative paths in YAML are rooted at the FlowForge repository. Protocol messages are appended to logs/YYYY-MM-DD/<thread-id>.jsonl using the configured timezone. Each line contains recorded_at, direction (client or server), and the raw JSON-RPC message. A separate per-run .stderr.log file captures diagnostics from the Codex proxy.

Pressing Ctrl+C stops this listener, asks app-server to unsubscribe this client, and closes its proxy process. It does not stop the shared daemon or interrupt a turn in the TUI.

Run the focused tests from the repository root:

~~~bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
~~~
