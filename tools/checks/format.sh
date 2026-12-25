#!/bin/sh
# usage: format.sh [FILE...]
# Checks the formatting of the Python files only this fork has: those the upstream it has merged lacks.
# Upstream's files keep upstream's layout. So do migrations up to 193: those up to 140 have run,
# and 141 to 193 are upstream's under this repository's numbers.
set -eu
[ "${1-}" != -- ] || shift
cd "$(git rev-parse --show-toplevel)"
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
if ! git rev-parse -q --verify origin/main >/dev/null; then
  echo "format.sh: no origin/main; get it with: git fetch https://github.com/ADolkun/lovenest.git main:refs/remotes/origin/main" >&2
  exit 2
fi
# The merge base, not the mirror's tip: a file upstream has since renamed or deleted is still theirs.
merging=$(git rev-parse -q --verify MERGE_HEAD) || merging=
base=$(git merge-base origin/main HEAD ${merging:+"$merging"})
# -z keeps git from quoting a name; no file name here holds a newline.
git ls-tree -r -z --name-only "$base" >"$dir/upstream.z"
tr '\0' '\n' <"$dir/upstream.z" >"$dir/upstream"
if [ $# -eq 0 ]; then
  git ls-files -z --cached --others --exclude-standard -- '*.py' '*.pyi' >"$dir/files.z"
  tr '\0' '\n' <"$dir/files.z" >"$dir/files"
else
  printf '%s\n' "$@" >"$dir/files"
fi
grep -vxF -f "$dir/upstream" "$dir/files" >"$dir/new" || [ $? -eq 1 ]
grep -E -v -e '^backend/alembic/versions/(0[0-9]{2}|1[0-8][0-9]|19[0-3])_' -e '^\.standards/' "$dir/new" >"$dir/ours" || [ $? -eq 1 ]
if [ ! -s "$dir/ours" ]; then
  [ $# -gt 0 ] && exit 0
  echo "format.sh: found no files of our own to check" >&2
  exit 2
fi
tr '\n' '\0' <"$dir/ours" | xargs -0 uv run --locked --project tools ruff format --check --
