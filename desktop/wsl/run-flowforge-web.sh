#!/usr/bin/env bash
set -euo pipefail

# Load interactive bashrc environment (nvm, codex provider keys, proxy, PATH)
exec /bin/bash -ic 'cd /home/lrk/FlowForge-agy && export PYTHONPATH=/home/lrk/FlowForge-agy/src && exec /usr/bin/python3 -m flowforge.web'
