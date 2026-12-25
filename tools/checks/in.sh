#!/bin/sh
# Runs a check inside backend/ or frontend/, and fails rather than pass when that
# tree's dependencies are not installed: `uv run` would install them silently and a
# missing eslint could come from PATH or the network.
#
# Usage: tools/checks/in.sh <backend|frontend> <command> [<argument>...]
set -eu
tree=$1
shift
cd "$(dirname "$0")/../../$tree"
case $tree in
  backend) installed=.venv/bin/ruff ;;
  frontend) installed=node_modules/.bin/eslint ;;
  *)
    echo "in.sh: unknown tree $tree" >&2; exit 2
    ;;
esac
if [ ! -x "$installed" ]; then
  echo "$tree dependencies are not installed in this checkout. Run: tools/dev/sync-deps.sh" >&2
  exit 1
fi
unset VIRTUAL_ENV
case $tree in
  backend) exec uv run --locked "$@" ;;
  frontend) PATH="$PWD/node_modules/.bin:$PATH" exec "$@" ;;
esac
