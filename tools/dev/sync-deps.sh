#!/usr/bin/env bash
# Brings a checkout's installed dependencies in line with its lockfiles:
# backend/.venv, extras/tax/.venv and tools/.venv (uv) and frontend/node_modules (npm).
#
# Usage: tools/dev/sync-deps.sh [<git hook> [<its arguments>...]]
#
# The post-checkout, post-merge and post-rewrite hooks in lefthook.yml run it with
# the hook's name and git's arguments, so switching branches, pulling, rebasing and
# `git worktree add` keep the checkout in sync. Run it by hand, without arguments,
# after a fresh clone. Skip the hook for one git command with
# LEFTHOOK_EXCLUDE=sync-deps. Tests: tools/dev/test_sync_deps.py.
#
# npm ci deletes node_modules first, so it runs only when package.json or
# package-lock.json changed since it last ran, or node_modules is missing (stamp in
# the checkout's own git dir, so every worktree has its own). uv sync is a no-op
# when a venv already matches. Every step is attempted; if any fails the script
# exits 1 and the hook runner prints the output. The checkout has already happened.
set -u

# A file checkout (`git checkout -- path`) doesn't switch commits, and
# `git commit --amend` doesn't touch the working tree, so neither can leave the
# installs out of step with it.
case "${1:-}" in
  post-checkout) [ "${4:-1}" != 0 ] || exit 0 ;;
  post-rewrite) [ "${2:-}" != amend ] || exit 0 ;;
esac

root=$(git rev-parse --show-toplevel) || exit 1
cd "$root" || exit 1
stamp_dir=$(git rev-parse --git-path sync-deps) || exit 1
failures=0

note() { printf 'sync-deps: %s\n' "$*"; }
fail() {
  printf 'sync-deps: failed, run by hand: %s\n' "$*" >&2
  failures=$((failures + 1))
}

# An app that runs the hook, as Orca does for a new worktree, has not read ~/.zshenv,
# where a Mac can send these caches to an external drive. Without zsh, without such a
# setting or without the drive, uv and npm keep their defaults.
if command -v zsh >/dev/null 2>&1; then
  for name in UV_CACHE_DIR npm_config_cache; do
    [ -z "${!name:-}" ] || continue
    # The last line, in case ~/.zshenv prints something itself.
    cache=$(zsh -c "printf '\n%s\n' \"\${$name-}\"" 2>/dev/null </dev/null | tail -n 1)
    if [ -w "$cache" ]; then export "$name=$cache"; fi
  done
fi

if command -v uv >/dev/null 2>&1; then
  for dir in backend extras/tax tools; do
    (cd "$dir" && uv sync --locked) || fail "cd $dir && uv sync --locked"
  done
else
  fail "install uv (https://docs.astral.sh/uv/), then rerun tools/dev/sync-deps.sh"
fi

if command -v npm >/dev/null 2>&1; then
  if ! key=$(git hash-object -- frontend/package.json frontend/package-lock.json 2>/dev/null); then
    fail "restore frontend/package.json and frontend/package-lock.json, then rerun tools/dev/sync-deps.sh"
  else
    key=$(printf '%s' "$key" | tr '\n' ' ')
    if [ "$(cat "$stamp_dir/frontend" 2>/dev/null)" != "$key" ] || [ ! -d frontend/node_modules ]; then
      note "running npm ci in frontend"
      if (cd frontend && npm ci --no-audit --no-fund); then
        mkdir -p "$stamp_dir" && printf '%s\n' "$key" >"$stamp_dir/frontend"
      else
        fail "cd frontend && npm ci"
      fi
    fi
  fi
else
  fail "install Node.js, then rerun tools/dev/sync-deps.sh"
fi

[ "$failures" -eq 0 ] || exit 1
