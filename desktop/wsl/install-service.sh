#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_NAME="flowforge-web.service"
SERVICE_SRC="$SCRIPT_DIR/$UNIT_NAME"
SERVICE_DST="$UNIT_DIR/$UNIT_NAME"

chmod +x "$SCRIPT_DIR/run-flowforge-web.sh" "$SCRIPT_DIR/install-service.sh"
mkdir -p "$UNIT_DIR"
ln -sfn "$SERVICE_SRC" "$SERVICE_DST"

systemctl --user daemon-reload
systemctl --user enable "$UNIT_NAME"

# Guard against interrupting active tasks
ACTIVE_TASKS="$(python3 - <<'PY'
import json, urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:8765/api/meta", timeout=2) as r:
        data = json.loads(r.read().decode("utf-8"))
    print(int((data.get("runtime") or {}).get("active_tasks") or 0))
except Exception:
    print(0)
PY
)"
if [ "$ACTIVE_TASKS" -gt 0 ]; then
  echo "ERROR: FlowForge-agy currently has $ACTIVE_TASKS active task(s); refusing to restart." >&2
  exit 1
fi

# Stop any legacy manual `python3 -m flowforge.web` processes outside systemd
MAIN_PID="$(systemctl --user show -p MainPID --value "$UNIT_NAME" 2>/dev/null || echo 0)"
LEGACY_PIDS="$(python3 - "$MAIN_PID" <<'PY'
import os, subprocess, sys
main_pid = int(sys.argv[1] or 0)
my_pid = os.getpid()
out = subprocess.check_output(["ps", "-eo", "pid,ppid,args"], text=True)
rows = []
for line in out.splitlines()[1:]:
    parts = line.strip().split(None, 2)
    if len(parts) < 3:
        continue
    pid, ppid, args = int(parts[0]), int(parts[1]), parts[2]
    if pid == my_pid:
        continue
    if "flowforge.web" in args and "python" in args:
        if main_pid and (pid == main_pid or ppid == main_pid):
            continue
        rows.append((pid, ppid, args))
# Terminate supervisors first, then children
rows.sort(key=lambda r: ("--no-reload" in r[2], r[0]))
print(" ".join(str(r[0]) for r in rows))
PY
)"

if [ -n "$LEGACY_PIDS" ]; then
  echo "Stopping legacy flowforge.web PIDs: $LEGACY_PIDS"
  for p in $LEGACY_PIDS; do
    kill -TERM "$p" 2>/dev/null || true
  done
  for _ in $(seq 1 25); do
    if ! python3 - <<'PY'
import socket, sys
s = socket.socket()
s.settimeout(0.2)
try:
    s.connect(("127.0.0.1", 8765))
    sys.exit(0)
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
    then
      break
    fi
    sleep 0.2
  done
fi

systemctl --user restart "$UNIT_NAME"

# Wait for HTTP /api/meta readiness
for _ in $(seq 1 50); do
  if python3 - <<'PY'
import json, sys, urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:8765/api/meta", timeout=1.5) as r:
        if r.status == 200:
            data = json.loads(r.read().decode("utf-8"))
            print(f"OK: {data.get('runtime')}")
            sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
  then
    exit 0
  fi
  sleep 0.25
done

echo "ERROR: $UNIT_NAME did not become healthy within 12.5s" >&2
journalctl --user -u "$UNIT_NAME" -n 40 --no-pager >&2 || true
exit 1
