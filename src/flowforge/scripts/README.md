# Scripts

Send one prompt turn to an existing Antigravity CLI (`agy`) conversation from the repository root:

~~~bash
PYTHONPATH=src python3 -m flowforge.scripts.prompt \
  --conversation '<conversation-id>' \
  --cwd /path/to/project \
  --message '只回复 ok。'
~~~

Or pipe stdin:

~~~bash
python3 template/scripts/render_template.py commit_feat | \
  PYTHONPATH=src python3 -m flowforge.scripts.prompt --conversation '<conversation-id>' --cwd /path/to/project
~~~

Options come from `config.yaml` when present and can be overridden on the command line (`--config`, `--agy`, `--mode`, `--model`, `--dangerously-skip-permissions`, `--timeout`, `--log-dir`, `--json`).

Every invocation logs raw `stream-json` events and exact `step_index` sets under `logs/YYYY-MM-DD/<conversation-id>.jsonl` without injecting any tracking markers into the prompt. Headless soft-denies (`denied_actions` or stderr permission notices) and tool errors are explicitly flagged as `failed` instead of silently succeeding.
