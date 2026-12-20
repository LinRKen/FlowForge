#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( $# < 1 || $# > 2 )) || { (( $# == 2 )) && [[ "$2" != --start ]]; }; then
  echo 'Usage: install-service.sh {stable|beta|rc} [--start]' >&2; exit 2
fi
channel="$1"
case "$channel" in
  stable) unit=flowforge-web.service; state="${FLOWFORGE_STABLE_STATE_DIR:-$HOME/.flowforge}"; port=8765 ;;
  beta) unit=flowforge-beta.service; state="$HOME/.flowforge-beta"; port=8766 ;;
  rc) unit=flowforge-rc.service; state="$HOME/.flowforge-rc"; port=8767 ;;
  *) echo "Unknown FlowForge channel: $channel" >&2; exit 2 ;;
esac
repo="$(cd -- "$(dirname -- "$0")/../.." && pwd -P)"
unit_dir="$HOME/.config/systemd/user"
if [[ -n "${XDG_CONFIG_HOME:-}" ]]; then unit_dir="$XDG_CONFIG_HOME/systemd/user"; fi
if systemctl --user is-active --quiet "$unit"; then
  echo "$unit is active; stop that instance before changing its installation." >&2
  exit 1
fi
if [[ "$state" != /* ]]; then echo 'Instance data path must be absolute.' >&2; exit 1; fi
if [[ -L "$state" ]]; then echo "Instance data directory must not be a symlink: $state" >&2; exit 1; fi
state=$(realpath -m -- "$state")
if [[ "$channel" == stable ]]; then
  for other in "$HOME/.flowforge-beta" "$HOME/.flowforge-rc"; do
    other=$(realpath -m -- "$other")
    if [[ "$state/" == "$other/"* || "$other/" == "$state/"* ]]; then
      echo 'Stable data directory overlaps another instance.' >&2; exit 1
    fi
  done
fi
mkdir -p -- "$unit_dir" "$state"
/usr/bin/python3 - "$repo" "$channel" "$state" "$port" "$unit_dir/$unit" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

repo, channel, state, port, destination = sys.argv[1:]
root = Path(state)
config = root / 'config.yaml'
try:
    with config.open('x', encoding='utf-8') as stream:
        # JSON is valid YAML. Paths are per instance; CLI defaults are shared.
        json.dump({'paths': {'protocol_logs': str(root / 'logs'), 'runs': str(root / 'runs'),
                             'plans': str(root / 'plans'), 'threads_file': str(root / 'threads.json')},
                   'web': {'host': '127.0.0.1', 'port': int(port)}}, stream, indent=2)
        stream.write(chr(10))
except FileExistsError:
    pass

def unit_value(value):
    if any(ord(c) < 32 for c in value):
        raise ValueError('systemd paths must not contain control characters')
    return json.dumps(value.replace('%', '%%').replace('$', '$$'), ensure_ascii=False)

launcher = unit_value(repo + '/desktop/wsl/run-flowforge-web.sh')
unit = f'''[Unit]
Description=FlowForge Web Backend ({channel})

[Service]
Type=simple
ExecStart=/bin/bash {launcher} {channel} {unit_value(str(config))}
Restart=on-failure
RestartSec=2
KillMode=mixed
TimeoutStopSec=15
UMask=0077

[Install]
WantedBy=default.target
'''
destination = Path(destination)
with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=destination.parent, delete=False) as stream:
    stream.write(unit)
os.replace(stream.name, destination)
PY
systemctl --user daemon-reload
if (( $# == 2 )); then systemctl --user start "$unit"; fi
printf '%s: http://127.0.0.1:%s (config: %s/config.yaml)
' "$unit" "$port" "$state"
