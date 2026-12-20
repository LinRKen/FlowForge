#!/usr/bin/env bash
set -euo pipefail
if (( $# != 0 )) && { (( $# != 2 )) || [[ "$1" != --windows-evidence ]]; }; then
  echo 'Usage: check-ea-release.sh [--windows-evidence /path/to/report.json]' >&2; exit 2
fi
evidence=""
if (( $# )); then evidence=$(realpath -e -- "$2"); fi
cd -- "$(dirname -- "$0")/.."
version=$(cat VERSION)
branch=$(git branch --show-current)
commit=$(git rev-parse HEAD)
if [[ ! "$version" =~ ^0\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc\.[1-9][0-9]*)?$ ||
      ! "$branch" =~ ^(release|hotfix)/ || "${branch#*/}" != "${version%-rc.*}" ]]; then
  echo 'Run from a release or hotfix worktree with matching VERSION.' >&2; exit 2
fi
if [[ -n $(git status --porcelain) ]]; then
  echo 'Commit the candidate before collecting release evidence.' >&2; exit 2
fi
if [[ -n "$evidence" ]]; then
  python3 scripts/validate-windows-evidence.py "$evidence" "$version" "$commit"
fi
printf 'FlowForge %s: %s (%s)
' "$version" "$branch" "$commit"
PYTHONPATH=src python3 -m unittest discover -s tests
for script in desktop/src/*.js src/flowforge/web/static/wb_{build,git_graph}.js; do node --check "$script"; done
for script in desktop/wsl/*.sh scripts/*.sh scripts/git-hooks/pre-push; do bash -n "$script"; done
git diff --check HEAD
if [[ "$(git rev-parse HEAD)" != "$commit" || -n $(git status --porcelain) ]]; then
  echo 'Candidate changed during release checks.' >&2; exit 2
fi
if [[ -n "$evidence" ]]; then
  echo 'Release gate passed: local regression and Windows Stable + Beta smoke.'
else
  echo 'Local regression passed. The Windows Stable + Beta release gate is separate.'
fi
