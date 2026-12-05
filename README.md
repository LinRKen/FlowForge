# FlowForge-agy (FFa)

FlowForge-agy (FFa) is a local workflow automation tool built around existing **Antigravity CLI (`agy`)** conversations, using a time-shared handoff model around the same `conversation_id` (native `agy` TUI for discussion & deep breakpoint review, headless `agy -p --output-format stream-json` for automated plan execution).

## Setup

Install Python dependencies (`PyYAML`) with `python3 -m pip install -r requirements.txt`, then optionally copy `config.example.yaml` to the ignored `config.yaml` and edit as needed.

## Layers

- `flowforge.config`: YAML configuration validation (`agy`, `paths`, `timezone`).
- `flowforge.agy`: Headless `agy -p --conversation <id> --output-format stream-json` single-turn runner, raw event logging, and soft-deny / `SIGINT` guard.
- `flowforge.interfaces`: Raw event log reader and dual-source (`transcript.jsonl` + FFa logs) turn attribution (`flowforge` / `tui` / `unknown`).
- `flowforge.scripts`: Single-turn prompt delivery CLI (`python3 -m flowforge.scripts.prompt`).
- `flowforge.executor`: Minimal sequential plan executor, `runtime/runs/<run_id>/` ledger, external breakpoints, soft pause (`pause.flag`), explicit resume, reality state snapshots, and bidirectional `PLANS.md ↔ plan.json` sync (`flowforge.executor.plan_sync`, `python3 -m flowforge.scripts.plan_sync`).

- `flowforge.web`: Local `aiohttp` Web console for visual plan editing, SSE run monitoring, breakpoints, and explicit resume (`python3 -m flowforge.web`).
