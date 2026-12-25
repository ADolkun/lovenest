"""Self-check for commit_msg.py: which messages it refuses, and which commits it reads.

Run directly: python3 -I tools/checks/test_commit_msg.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import override

SCRIPT = Path(__file__).resolve().parent / "commit_msg.py"
TRAILER = "Co-" + "authored-by: Someone <someone@example.invalid>"
REFUSED = (
    TRAILER,
    TRAILER.upper(),
    "Assisted-" + "by: a tool",
    "An AI-" + "generated summary",
    "\N{ROBOT FACE} made this",
)
ALLOWED = ("feat: add the assistant's chat", "docs: describe the CLAUDE.md files", "fix: keep the author by name")


class CommitMessageTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name, "repo")
        (self.root / "tools/checks").mkdir(parents=True)
        shutil.copy2(SCRIPT, self.root / "tools/checks")
        self.git("init", "-q", "-b", "main")
        # Both bases hold a refused line of their own, which is not this branch's to answer for.
        self.commit(f"chore: upstream\n\n{TRAILER}")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit(f"chore: merged earlier\n\n{TRAILER}")
        self.git("update-ref", "refs/remotes/origin/lovenest", "HEAD")

    def git(self, *args: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root.parent)}
        subprocess.run(["/usr/bin/git", *identity, *args], cwd=self.root, env=env, check=True)

    def commit(self, message: str) -> None:
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def check(self, message: str | None = None) -> subprocess.CompletedProcess[str]:
        files: list[str] = []
        if message is not None:
            path = self.root / "COMMIT_EDITMSG"
            path.write_text(message)
            files = [str(path)]
        return subprocess.run(
            [sys.executable, "-I", str(self.root / "tools/checks/commit_msg.py"), *files],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_hook_refuses_each_attribution(self) -> None:
        for line in REFUSED:
            with self.subTest(line=line):
                result = self.check(f"feat: a thing\n\n{line}\n")
                self.assertEqual(result.returncode, 1)
                self.assertIn(line, result.stderr)

    def test_the_hook_passes_an_ordinary_message_and_what_git_adds_to_it(self) -> None:
        for message in (
            *ALLOWED,
            f"feat: a thing\n# {TRAILER}\n# ------------------------ >8 ------------------------\n+{TRAILER}\n",
        ):
            with self.subTest(message=message):
                result = self.check(message)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_without_a_file_only_this_branchs_commits_are_read(self) -> None:
        self.commit("feat: ours")
        self.assertEqual(self.check().returncode, 0)
        self.commit(f"feat: credited\n\nbody\n\n{TRAILER}")
        self.commit("feat: after it")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.count(TRAILER), 1)

    def test_a_missing_base_fails(self) -> None:
        for base in ("main", "lovenest"):
            with self.subTest(base=base):
                self.git("update-ref", "-d", f"refs/remotes/origin/{base}")
                self.assertEqual(self.check().returncode, 2)


if __name__ == "__main__":
    unittest.main()
