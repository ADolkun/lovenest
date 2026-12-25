"""Refuses a network-allowlist entry for any file but an upstream test.

frontend/src/test/network-allowlist.ts lets upstream's tests keep their unstubbed requests, since a stub
there costs a conflict on every sync. A test only this fork has stubs its requests instead.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = ROOT / "frontend/src/test/network-allowlist.ts"
ENTRY = r"""['"](src/[^'"]+\.(?:test|spec)\.tsx?)['"]: (?:[A-Z_]+|'[^'\\]*'|"[^"\\]*"),?"""
NO_MIRROR = (
    "network_allowlist.py: no origin/main; get it with: "
    "git fetch https://github.com/ADolkun/lovenest.git main:refs/remotes/origin/main"
)


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)  # noqa: S603, S607 -- fixed arguments, and git from PATH as in the other checks


def listed(source: str) -> list[str] | None:
    """The files the list names, or None unless each line of it is one entry: a key built in code would pass unseen."""
    body = re.search(r"networkAllowlist[^=]*=\s*\{(.*?)\n\}", source, re.DOTALL)
    if not body:
        return None
    lines = [line.strip() for line in body[1].splitlines()]
    found = [re.fullmatch(ENTRY, line) for line in lines if line and not line.startswith("//")]
    return [match[1] for match in found if match] if all(found) else None


def main() -> int:
    if git("rev-parse", "-q", "--verify", "origin/main").returncode:
        print(NO_MIRROR, file=sys.stderr)  # noqa: T201 -- the check's answer to the person running it
        return 2
    merging = git("rev-parse", "-q", "--verify", "MERGE_HEAD").stdout.split()
    base = git("merge-base", "origin/main", "HEAD", *merging).stdout.strip()
    done = git("ls-tree", "-r", "-z", "--name-only", base, "--", "frontend/src")
    done.check_returncode()
    theirs = set(done.stdout.split("\0"))
    entries = listed(ALLOWLIST.read_text(encoding="utf-8"))
    if not entries:
        unread = "network_allowlist.py: cannot read the allowlist: one 'src/...test.ts(x)': entry per line"
        print(unread, file=sys.stderr)  # noqa: T201 -- the check's answer to the person running it
        return 2
    refused = sorted({entry for entry in entries if f"frontend/{entry}" not in theirs})
    if refused:
        heading = "The network allowlist is only for upstream's tests. Stub the requests of:"
        print(heading, *refused, sep="\n", file=sys.stderr)  # noqa: T201 -- the check's answer to the person running it
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
