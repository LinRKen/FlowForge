#!/usr/bin/env bash
set -euo pipefail
repo="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
if git -C "$repo" config --get core.hooksPath >/dev/null; then
  echo 'core.hooksPath is configured; integrate scripts/git-hooks/pre-push into your existing hooks.' >&2
  exit 1
fi
common="$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir)"
target="$common/hooks/pre-push"
source_hook="$repo/scripts/git-hooks/pre-push"
if [[ -e "$target" || -L "$target" ]]; then
  cmp -s -- "$source_hook" "$target" && [[ -x "$target" ]] && exit 0
  echo "Will not overwrite an existing hook: $target" >&2
  exit 1
fi
install -D -m 755 -- "$source_hook" "$target"
printf 'Installed %s
' "$target"
