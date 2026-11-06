# Scripts

The scripts layer exposes executable operations for later workflow logic. The
first integrated script sends one prompt to an existing Codex thread through
codex queue.

Run the canonical module entry point from the repository root:

    PYTHONPATH=src python3 -m flowforge.scripts.prompt \
      --thread '<thread-id>' \
      --file '/path/to/prompt.md'

The script accepts --message, --file, --codex, --history-dir, and --config. It records
the input and queue delivery result in the established daily history format,
then returns the queue exit code. The history writer remains shared with the
existing notify receiver. Codex executable and history-directory defaults come
from config.yaml when present; command-line options override those values.
When using a non-default config with Codex notify, pass the same --config path
in the notify command configured for Codex. The script does not wait for a
Codex turn or infer which later output belongs to this request.

operation.prompt remains available as a backward-compatible entry point and
forwards to this implementation.
