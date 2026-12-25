"""Refuses a pyrefly baseline entry for any file but an upstream test this fork has not changed.

backend/pyrefly-baseline.json holds the type errors of upstream's own tests, so those stay as upstream
wrote them. Every other file fixes its errors. Rewrite it with `pyrefly check --update-baseline`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "backend/pyrefly-baseline.json"
NO_MIRROR = (
    "pyrefly_baseline.py: no origin/main; get it with: "
    "git fetch https://github.com/ADolkun/lovenest.git main:refs/remotes/origin/main"
)


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)  # noqa: S603, S607 -- fixed arguments, and git from PATH as in the other checks


def listed(*args: str) -> set[str]:
    done = git(*args)
    done.check_returncode()
    return set(done.stdout.split("\0")) - {""}


def main() -> int:
    if git("rev-parse", "-q", "--verify", "origin/main").returncode:
        print(NO_MIRROR, file=sys.stderr)  # noqa: T201 -- the check's answer to the person running it
        return 2
    merging = git("rev-parse", "-q", "--verify", "MERGE_HEAD").stdout.split()
    # The merge base, not the mirror's tip: upstream's later changes are not in this tree yet.
    base = git("merge-base", "origin/main", "HEAD", *merging).stdout.strip()
    theirs = listed("ls-tree", "-r", "-z", "--name-only", base, "--", "backend/tests")
    # Against the working tree, which is what pyrefly reads; a rename counts as the old name gone.
    changed = listed("diff", "-z", "--name-only", "--no-renames", base, "--", "backend/tests")
    entries = json.loads(BASELINE.read_text())["errors"]
    refused = sorted({entry["path"] for entry in entries if f"backend/{entry['path']}" not in theirs - changed})
    if refused:
        heading = "The pyrefly baseline is only for upstream's unchanged tests. Fix the errors of:"
        print(heading, *refused, sep="\n", file=sys.stderr)  # noqa: T201 -- the check's answer to the person running it
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
