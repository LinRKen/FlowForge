# Antigravity CLI (`agy`) Phase 0 Probe

Real-machine protocol and disk-trace findings on WSL2 `Ubuntu-24.04` for FlowForge-agy (FFa).

## Environment

- `agy --version`: `1.5.22` (installed at `~/.local/bin/agy`, requires `PATH` fallback when invoked from non-login shells).
- Test model used: `gemini-4-hydrogen-low`.

## Key Empirical Findings

1. **Multi-turn `--conversation` Resume**:
   - `agy -p "..." --output-format stream-json` emits `init.conversation_id` and creates `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl` alongside `~/.gemini/antigravity-cli/conversations/<id>.db`.
   - Subsequent `agy -p "..." --conversation <id> --output-format stream-json` resumes the full prior context seamlessly.

2. **`stream-json` `step_index` vs `transcript.jsonl` Alignment**:
   - `step_update.step_index` matches `transcript.jsonl` `step_index` 1-to-1.
   - `transcript.jsonl` step records include: `step_index` (`int`), `source` (`"USER_EXPLICIT"` / `"MODEL"` / `"SYSTEM"`), `type` (`"USER_INPUT"` / `"PLANNER_RESPONSE"` / `"GENERIC"` / `"SYSTEM_MESSAGE"` / `"ERROR_MESSAGE"`), `status` (`"DONE"` / `"CANCELED"` / etc.), `created_at` (UTC ISO8601), plus `content`, `tool_calls`, `model`, `error`, etc.
   - `USER_INPUT.content` wraps the prompt in `<USER_REQUEST>...</USER_REQUEST>` plus `<ADDITIONAL_METADATA>`.

3. **Valid `--mode` Values**:
   - Accepted by `agy` v1.5.22: `accept-edits`, `auto`, `plan`. Passing `"default"` prints `warning: unrecognized --mode value "default"` and falls back.

4. **`SIGINT` Interruption Semantics**:
   - Sending `SIGINT` to `agy -p ... --output-format stream-json` exits with code `1` and emits a terminal `result` event with `status: "ERROR"`, `finished_reason: "interrupted"`, and `error: "interrupted"` or `"context canceled"`.

5. **Headless Soft-Deny Signature**:
   - When a tool lacks permission in headless mode (verified with `--settings '{"toolPermission":"strict"}'`), `agy -p` exits with `0` and `result.status == "SUCCESS"`, **but**:
     - `result.denied_actions` is a non-empty list (e.g. `[{"action": "command", "display_name": "Bash"}]`);
     - `stderr` emits `jetski: no output produced — a tool required the "..." permission that headless mode cannot prompt for, so it was auto-denied...`;
     - `transcript.jsonl` marks the corresponding tool `GENERIC` step as `status: "CANCELED"`.
   - FFa's runner MUST treat non-empty `result.denied_actions` or matching `stderr` notices as `failed` rather than `completed`.
