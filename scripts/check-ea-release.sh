#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
version=$(cat VERSION)
branch=$(git branch --show-current)
if [[ ! "$version" =~ ^0\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc\.[1-9][0-9]*)?$ ||
      ! "$branch" =~ ^(release|hotfix)/ || "${branch#*/}" != "${version%-rc.*}" ]]; then
  echo 'Run from a release or hotfix worktree with matching VERSION.' >&2; exit 2
fi
if [[ -n $(git status --porcelain) ]]; then
  echo 'Commit the candidate before collecting release evidence.' >&2; exit 2
fi
printf 'FlowForge %s: %s (%s)
' "$version" "$branch" "$(git rev-parse HEAD)"
PYTHONPATH=src python3 -m unittest discover -s tests
for script in desktop/src/*.js src/flowforge/web/static/wb_build.js; do node --check "$script"; done
for script in desktop/wsl/*.sh scripts/*.sh scripts/git-hooks/pre-push; do bash -n "$script"; done
git diff --check HEAD
printf '%s
' 'Local regression passed. The Windows Stable + Beta release gate is separate.'
