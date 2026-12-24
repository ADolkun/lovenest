#!/bin/sh
# Runs the contracts of backend/.importlinter. import-linter silently skips a
# directory without __init__.py, so one that holds Python fails here first.
set -eu
cd "$(dirname "$0")/../../backend"
unpackaged=$(find app mcp_server -name '*.py' | while read -r file; do
  # Every parent too: one unmarked directory hides the packages under it.
  directory=${file%/*}
  while :; do
    [ -f "$directory/__init__.py" ] || echo "$directory"
    # Parenthesized patterns: macOS sh cannot parse the bare form inside $(...).
    case $directory in (*/*) directory=${directory%/*} ;; (*) break ;; esac
  done
done | sort -u)
if [ -n "$unpackaged" ]; then
  printf 'No __init__.py, so no import contract sees these. Add one to each:\n%s\n' "$unpackaged" >&2
  exit 1
fi
unset VIRTUAL_ENV
exec uv run --locked --project ../tools lint-imports --config .importlinter --no-cache
