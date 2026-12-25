#!/bin/sh
# A script and not `run:`: lefthook skips a `run:` pre-push job when the branch equals its upstream, so a push of another
# branch or a tag went unchecked. The LEFTHOOK variables could drop a job and still exit 0, and a linked worktree's hooks
# export GIT_*, which a job that runs git elsewhere must not inherit.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE LEFTHOOK LEFTHOOK_EXCLUDE LEFTHOOK_CONFIG

# The remote's name, or its URL when the push names one, which has no tracking refs: then only HEAD counts as checked.
remote=$1

# Git names each pushed ref on stdin: local ref and object, remote ref and object. An all-zero local object deletes.
# The checks read the files checked out here, so a new commit that is not HEAD would go out unchecked.
set -f
head=$(git rev-parse --verify -q HEAD)
refs=0
deletions=0
elsewhere=
uncheckable=
while read -r line; do
  # The local ref can hold spaces (`HEAD@{1 day ago}`), so the fields are counted from the right.
  # shellcheck disable=SC2086 # split into fields; globbing is off
  set -- $line
  shift $(($# - 3))
  refs=$((refs + 1))
  case $1 in
    *[!0]*) ;;
    *)
      deletions=$((deletions + 1))
      continue
      ;;
  esac
  if ! commit=$(git rev-parse --verify -q "$1^{commit}"); then
    uncheckable="$uncheckable $2"
    continue
  fi
  [ "$commit" = "$head" ] && continue
  # A commit this remote already has, such as a tag on a landed one, sends no new code.
  # An empty name would match every remote; without one, nothing counts as sent.
  unsent=$commit
  if [ -n "$remote" ]; then
    unsent=$(git rev-list -1 "$commit" --not --remotes="$remote") || unsent=$commit
  fi
  [ -n "$unsent" ] && elsewhere="$elsewhere $2"
done

# A push that only deletes branches sends no code. With no line at all, check anyway.
if [ "$refs" -gt 0 ] && [ "$refs" -eq "$deletions" ]; then
  exit 0
fi
if [ -n "$uncheckable" ]; then
  echo "pre-push: no commit, so no check can read it:$uncheckable." >&2
  echo "Push a branch, or a tag on a commit." >&2
  exit 1
fi
if [ -n "$elsewhere" ]; then
  echo "pre-push: the checks read what is checked out here, not what this would send to$elsewhere." >&2
  echo "Check out the branch you push (in its own worktree), then push from there." >&2
  exit 1
fi
# lefthook comes from the root project, or from tools/ where the root holds none.
if [ -f uv.lock ]; then
  set -- uv run --locked lefthook run check --no-auto-install
else
  set -- uv run --locked --project tools lefthook run check --no-auto-install
fi
# A machine may name its own limit on heavy runs; without the key nothing changes. The wait is short and the checks
# then run anyway, since the far end closes a push that waits too long.
slot=$(git config --global --includes --type=path --get standards.heavy-run-command) || slot=
# Asked once first: a python3 that cannot start, or a broken slot script, must not refuse the push.
if [ -f "$slot" ] && python3 -I "$slot" --list >/dev/null 2>&1; then
  set -- python3 -I "$slot" --wait 60 --or-run -- "$@"
fi
exec "$@"
