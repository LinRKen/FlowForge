# Interfaces

The interface layer provides two complementary views without injecting tracking markers into prompts:

1. **Raw FFa event logs** (`flowforge.interfaces.logs`): reads `logs/YYYY-MM-DD/<conversation-id>.jsonl` written by `flowforge.agy.runner`.
2. **Dual-source conversation turns** (`flowforge.interfaces.turns`): reads `agy`'s native `~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/transcript.jsonl` as the complete ground truth of all turns (covering both FFa headless runs and native `agy` TUI discussions), and aligns each turn against exact `step_index` records in FFa's event logs to label `source` as `"flowforge"`, `"tui"`, or `"unknown"` (never guessed when evidence is missing or ambiguous).

## Usage

Read raw FFa invocation/stream events:

~~~bash
PYTHONPATH=src python3 -m flowforge.interfaces.logs --conversation '<conversation-id>'
~~~

Inspect source-attributed conversation turns:

~~~bash
PYTHONPATH=src python3 -m flowforge.interfaces.turns --conversation '<conversation-id>'
~~~
