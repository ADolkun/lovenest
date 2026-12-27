#!/bin/sh
# usage: shell.sh [FILE...]
# Lint and format check of the shell scripts only this fork has: those the upstream it has merged lacks.
set -eu
[ "${1-}" != -- ] || shift
cd "$(git rev-parse --show-toplevel)"
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
if ! git rev-parse -q --verify origin/main >/dev/null; then
  echo "shell.sh: no origin/main; get it with: git fetch https://github.com/ADolkun/lovenest.git main:refs/remotes/origin/main" >&2
  exit 2
fi
merging=$(git rev-parse -q --verify MERGE_HEAD) || merging=
base=$(git merge-base origin/main HEAD ${merging:+"$merging"})
git ls-tree -r -z --name-only "$base" >"$dir/upstream.z"
tr '\0' '\n' <"$dir/upstream.z" >"$dir/upstream"
if [ $# -eq 0 ]; then
  git ls-files -z --cached --others --exclude-standard -- '*.sh' '*.bash' '*.envsh' >"$dir/files.z"
  tr '\0' '\n' <"$dir/files.z" >"$dir/files"
else
  printf '%s\n' "$@" >"$dir/files"
fi
grep -vxF -f "$dir/upstream" "$dir/files" >"$dir/new" || [ $? -eq 1 ]
# .standards/ is a shared copy, checked where it comes from; .lefthook/ links to it.
# `stack-intel init` writes .stack-intel/mcp.sh as one-line commands that neither tool passes.
grep -E -v -e '^\.standards/' -e '^\.lefthook/' -e '^\.stack-intel/mcp\.sh$' "$dir/new" >"$dir/ours" || [ $? -eq 1 ]
if [ ! -s "$dir/ours" ]; then
  [ $# -gt 0 ] && exit 0
  echo "shell.sh: found no shell scripts of our own to check" >&2
  exit 2
fi
tr '\n' '\0' <"$dir/ours" >"$dir/ours.z"
status=0
xargs -0 uv run --locked --project tools shellcheck -x -S warning -- <"$dir/ours.z" || status=1
xargs -0 uv run --locked --project tools shfmt -d -i 2 -ci -- <"$dir/ours.z" || status=1
exit $status
