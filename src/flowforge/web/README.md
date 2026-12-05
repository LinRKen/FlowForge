# FlowForge-agy Web UI

Local zero-build web console built on `aiohttp` + native ES Modules.

## Start

```bash
cd /home/lrk/FlowForge-agy
PYTHONPATH=src python3 -m flowforge.web
```

Then open `http://127.0.0.1:8765` in your Windows browser (override via `--host`, `--port`, or `web` in `config.yaml`).

## Security Notes

- Binds to loopback `127.0.0.1` by default; do not expose directly to untrusted networks.
- Editing an existing run's `plan_snapshot.json` via `PUT /api/runs/<run_id>/plan` is strictly restricted to stopped runs (`pending`, `paused`, `failed`, `interrupted`) and rejects any change to already-executed units (`index <= last_unit_index`).
