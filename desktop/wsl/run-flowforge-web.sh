#!/usr/bin/env bash
set -euo pipefail

# Load interactive bashrc environment (provider keys, proxy, PATH)
exec /bin/bash -ic 'cd /home/lrk/FlowForge-v2 && export PYTHONPATH=/home/lrk/FlowForge-v2/src && exec /usr/bin/python3 -m flowforge.web --config /home/lrk/.flowforge-v2-preview/config.yaml --no-reload'
