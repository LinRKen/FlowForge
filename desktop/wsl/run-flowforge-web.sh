#!/usr/bin/env bash
set -euo pipefail

repo="$(cd -- "$(dirname -- "$0")/../.." && pwd -P)"
channel="$1"
config="$2"
case "$channel" in
  stable) port=8765 ;;
  beta) port=8766 ;;
  rc) port=8767 ;;
  *) echo "Unknown FlowForge channel: $channel" >&2; exit 2 ;;
esac

# Use the same login environment for external CLI tools, while scoping FF itself.
exec /bin/bash -ic '
  cd -- "$1" || exit
  export PYTHONPATH="$1/src" FLOWFORGE_CHANNEL="$2"
  exec /usr/bin/python3 -m flowforge.web --config "$3" --host 127.0.0.1 --port "$4" --no-reload
' flowforge "$repo" "$channel" "$config" "$port"
