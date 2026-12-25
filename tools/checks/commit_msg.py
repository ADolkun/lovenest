"""Refuses a commit message that credits an assistant or names a co-author, which this repository does not take.

With a file, reads it as the commit-msg hook's message. Without one, reads every commit of HEAD that neither
origin/lovenest nor upstream's mirror has, so that a commit made without the hook is refused too.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ATTRIBUTION = re.compile("co-authored-by|assisted-by|ai[- ](generated|assisted)|\N{ROBOT FACE}", re.IGNORECASE)
# What git writes under this line is not part of the message.
SCISSORS = "# ------------------------ >8 ------------------------"


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)  # noqa: S603, S607 -- fixed arguments, and git from PATH as in the other checks


def refused(message: str) -> list[str]:
    kept = message.partition(SCISSORS)[0].splitlines()
    return [line.strip() for line in kept if not line.startswith("#") and ATTRIBUTION.search(line)]


def messages() -> dict[str, str] | None:
    """Each commit's message by its short hash, or None where a ref to compare with is missing."""
    bases = ("origin/lovenest", "origin/main")
    if any(git("rev-parse", "-q", "--verify", base).returncode for base in bases):
        return None
    done = git("log", "-z", "--format=%h%n%B", "HEAD", *(f"^{base}" for base in bases))
    done.check_returncode()
    records = (record.partition("\n") for record in done.stdout.split("\0") if record)
    return {commit: message for commit, _, message in records}


def main(paths: list[str]) -> int:
    found = {path: Path(path).read_text(encoding="utf-8") for path in paths} if paths else messages()
    if found is None:
        print("commit_msg.py: needs origin/lovenest and origin/main; fetch both", file=sys.stderr)  # noqa: T201 -- the check's answer to the person running it
        return 2
    lines = [f"{where}: {line}" for where, message in found.items() for line in refused(message)]
    if lines:
        print(*lines, sep="\n", file=sys.stderr)  # noqa: T201 -- the check's answer to the person running it
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
