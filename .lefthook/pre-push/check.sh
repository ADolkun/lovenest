#!/bin/sh
# A script and not `run:`: lefthook skips a pre-push `run:` job when HEAD matches
# its upstream, so a push of another branch or a tag would go unchecked. A linked
# worktree's hooks export GIT_*, which a job that runs git elsewhere must not
# inherit. The LEFTHOOK_ variables could drop a job and still exit 0.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE LEFTHOOK LEFTHOOK_EXCLUDE LEFTHOOK_CONFIG
exec uv run --locked --project tools lefthook run check --no-auto-install
