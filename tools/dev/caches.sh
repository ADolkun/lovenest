# shellcheck shell=sh
# Sends the caches of uv and npm where ~/.zshenv sends them. Sourced by the git hooks
# (`rc` in lefthook.yml) and by sync-deps.sh.
#
# An app that runs the hooks, as Orca does for a new worktree, has not read ~/.zshenv,
# where a Mac can name caches on an external drive. Without zsh, without such a setting
# or without the drive, both keep their defaults. As in any zsh, what it names goes
# before a cache in ~/.npmrc.
if command -v zsh >/dev/null 2>&1; then
  for name in UV_CACHE_DIR npm_config_cache; do
    eval "cache=\${$name:-}"
    [ -z "$cache" ] || continue
    # The last line, in case ~/.zshenv prints something itself.
    cache=$(zsh -c "printf '\n%s\n' \"\${$name-}\"" 2>/dev/null </dev/null | tail -n 1)
    if mkdir -p "$cache" 2>/dev/null && [ -w "$cache" ]; then export "$name=$cache"; fi
  done
fi
