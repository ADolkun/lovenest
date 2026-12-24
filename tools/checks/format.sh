#!/bin/sh
# usage: format.sh [FILE...]
# Checks the formatting of the Python files only this fork has: those the upstream mirror, origin/main, lacks.
# Upstream's files keep upstream's layout, and migrations that have run are history.
set -eu
cd "$(git rev-parse --show-toplevel)"
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
git ls-tree -r --name-only origin/main > "$dir/upstream"
if [ $# -eq 0 ]; then
  git ls-files --cached --others --exclude-standard -- '*.py' '*.pyi' > "$dir/files"
else
  printf '%s\n' "$@" > "$dir/files"
fi
grep -vxF -f "$dir/upstream" "$dir/files" > "$dir/new" || [ $? -eq 1 ]
grep -v -e '^backend/alembic/versions/' -e '^\.standards/' "$dir/new" > "$dir/ours" || [ $? -eq 1 ]
if [ ! -s "$dir/ours" ]; then
  [ $# -gt 0 ] && exit 0
  echo "format.sh: found no files of our own to check" >&2
  exit 2
fi
xargs uv run --locked --project tools ruff format --check < "$dir/ours"
