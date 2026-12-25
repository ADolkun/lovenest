"""Self-check for pyrefly_baseline.py: which files the pyrefly baseline may name.

Run directly: python3 -I tools/checks/test_pyrefly_baseline.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import override

SCRIPT = Path(__file__).resolve().parent / "pyrefly_baseline.py"
UPSTREAMS = (
    "backend/app/theirs.py",
    "backend/tests/test_theirs.py",
    "backend/tests/api contract/test_é.py",
    "backend/tests/test_committed.py",
    "backend/tests/test_edited.py",
    "backend/tests/test_staged.py",
    "backend/tests/test_deleted.py",
    "backend/tests/test_renamed.py",
)
ALLOWED = ("tests/test_theirs.py", "tests/api contract/test_é.py")
REFUSED = {
    "a test changed in a commit": "tests/test_committed.py",
    "a test changed in the working tree": "tests/test_edited.py",
    "a test changed in the index": "tests/test_staged.py",
    "a test we deleted": "tests/test_deleted.py",
    "a test we renamed, by its old name": "tests/test_renamed.py",
    "a test we renamed, by its new name": "tests/test_renamed_by_us.py",
    "a test only the fork has": "tests/test_ours.py",
    "a test nobody has": "tests/test_missing.py",
    "upstream's code outside the tests": "app/theirs.py",
    "a path that climbs out of the tests": "tests/../app/theirs.py",
}


class BaselineTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name, "repo")
        (self.root / "tools/checks").mkdir(parents=True)
        shutil.copy2(SCRIPT, self.root / "tools/checks")
        self.git("init", "-q", "-b", "main")
        for name in UPSTREAMS:
            self.write(name, f"# {name}\n")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

        self.write("backend/tests/test_committed.py")
        self.write("backend/tests/test_ours.py")
        self.git("mv", "backend/tests/test_renamed.py", "backend/tests/test_renamed_by_us.py")
        self.commit()
        self.write("backend/tests/test_edited.py")
        self.write("backend/tests/test_staged.py")
        self.git("add", "backend/tests/test_staged.py")
        (self.root / "backend/tests/test_deleted.py").unlink()

    def write(self, name: str, body: str = "x = 1\n") -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)

    def git(self, *args: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root.parent)}
        subprocess.run(["/usr/bin/git", *identity, *args], cwd=self.root, env=env, check=True)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-qm", "files")

    def check(self, *paths: str) -> subprocess.CompletedProcess[str]:
        errors = [{"path": path, "name": "bad-return", "column": 1} for path in paths]
        self.write("backend/pyrefly-baseline.json", json.dumps({"errors": errors}))
        return self.run_check()

    def run_check(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(self.root / "tools/checks/pyrefly_baseline.py")],
            cwd=self.root.parent,
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.root.parent)},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_allowed(self) -> None:
        result = self.check(*ALLOWED, *ALLOWED)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.check().returncode, 0)

    def test_refused(self) -> None:
        for case, path in REFUSED.items():
            with self.subTest(case):
                result = self.check(*ALLOWED, path)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.splitlines()[1:], [path])

    def test_upstream_is_the_merge_base_not_the_mirrors_tip(self) -> None:
        self.git("stash", "push", "-q")
        self.git("switch", "-qc", "mirror", "refs/remotes/origin/main")
        self.write("backend/tests/test_theirs.py", "y = 2\n")
        self.write("backend/tests/test_newer.py")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("switch", "-q", "main")
        self.assertEqual(self.check("tests/test_theirs.py").returncode, 0)
        self.assertEqual(self.check("tests/test_newer.py").returncode, 1)
        # While upstream is being merged, what it brings is already upstream's.
        self.git("merge", "-q", "--no-commit", "--no-ff", "mirror")
        self.assertEqual(self.check("tests/test_theirs.py", "tests/test_newer.py").returncode, 0)

    def test_missing_upstream_mirror_fails(self) -> None:
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        result = self.check(*ALLOWED)
        self.assertEqual(result.returncode, 2)
        self.assertIn("git fetch", result.stderr)

    def test_missing_baseline_fails(self) -> None:
        self.assertNotEqual(self.run_check().returncode, 0)


if __name__ == "__main__":
    unittest.main()
