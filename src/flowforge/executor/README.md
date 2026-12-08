# Executor

Minimal sequential plan executor for FlowForge-agy (`plan.json` 8-key `units`), storing per-run ledgers under `runtime/runs/<run_id>/`.

## Commands

Start a run with breakpoints after units `1` and `3`:

~~~bash
PYTHONPATH=src python3 -m flowforge.executor start \
  --plan /path/to/plan.json \
  --project /path/to/project \
  --conversation '<conversation-id>' \
  --pause-after 1,3
~~~

Optional runtime overrides on `start` / `resume`: `--config`, `--agy`, `--mode` (`accept-edits` / `auto` / `plan`), `--model`, `--dangerously-skip-permissions`, `--timeout`.

Inspect breakpoint or failure evidence (read-only; never releases the breakpoint):

~~~bash
PYTHONPATH=src python3 -m flowforge.executor inspect --run '<run_id>' [--unit <id>] [--json]
~~~

Request soft pause (stop cleanly after the active unit completes):

~~~bash
PYTHONPATH=src python3 -m flowforge.executor pause --run '<run_id>'
~~~

Explicitly resume after review (or after confirming repository reality with `--confirm-state` when recovering from `failed` / `interrupted`):

~~~bash
PYTHONPATH=src python3 -m flowforge.executor resume --run '<run_id>' --next
PYTHONPATH=src python3 -m flowforge.executor resume --run '<run_id>' --rerun --confirm-state
PYTHONPATH=src python3 -m flowforge.executor resume --run '<run_id>' --goto 2 --confirm-state
~~~

List, check status, or abort runs:

~~~bash
PYTHONPATH=src python3 -m flowforge.executor list [--project /path/to/project] [--status paused]
PYTHONPATH=src python3 -m flowforge.executor status --run '<run_id>'
PYTHONPATH=src python3 -m flowforge.executor abort --run '<run_id>'
~~~
