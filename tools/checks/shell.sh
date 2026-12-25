#!/bin/sh
# usage: shell.sh [file ...]; without files, every shell script that is ours.
set -eu
if [ $# -eq 0 ]; then
  files=$(git ls-files --cached --others --exclude-standard -- 'tools/*.sh' scripts/upgrade-postgres.sh)
  [ -n "$files" ] || {
    echo "shell.sh: no shell scripts found" >&2; exit 1
  }
  IFS='
'
  set -f
  # shellcheck disable=SC2086
  set -- $files
fi
uv run --locked --project tools shellcheck -x -S warning "$@"
uv run --locked --project tools shfmt -d -i 2 -ci "$@"
