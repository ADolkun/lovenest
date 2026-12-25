"""Self-check for format.sh: which files it hands to the formatter, and that it fails when it cannot run.

Run directly: python3 -I tools/checks/test_format.py
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

SCRIPT = Path(__file__).resolve().parent / "format.sh"
UPSTREAM = ("app/theirs.py", "app/theirs é.py")
OURS = (
    "app/ours.py",
    "app/ours.pyi",
    "app/a space.py",
    "app/a 'quote'.py",
    'app/a "double".py',
    "app/ours é.py",
    "backend/alembic/versions/194_new.py",
    "backend/alembic/versions/200_new.py",
)
# 140 has run; 141 and 193 are the ends of upstream's migrations under the fork's numbers.
LEFT_OUT = (
    ".standards/new_lines.py",
    "app/notes.txt",
    "backend/alembic/versions/140_old.py",
    "backend/alembic/versions/141_upstreams.py",
    "backend/alembic/versions/189_upstreams.py",
    "backend/alembic/versions/190_upstreams.py",
    "backend/alembic/versions/193_upstreams.py",
)
LEFT_OUT_PYTHON = tuple(name for name in LEFT_OUT if name.endswith(".py"))


class FormatListTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name, "repo")
        self.bin = Path(directory.name, "bin")
        self.calls = Path(directory.name, "calls")
        self.write(self.root / "tools/checks/format.sh", SCRIPT.read_text())
        (self.root / "tools/checks/format.sh").chmod(0o755)
        # Stands in for uv and logs the files it was given.
        stub = f'#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nprintf "%s\\n" "$@" >>"{self.calls}"\n'
        self.write(self.bin / "uv", stub)
        (self.bin / "uv").chmod(0o755)
        self.git("init", "-q", "-b", "main")
        for name in UPSTREAM:
            self.write(self.root / name)
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def write(self, path: Path, body: str = "x = 1\n") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)

    def git(self, *args: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root.parent)}
        subprocess.run(["/usr/bin/git", *identity, *args], cwd=self.root, env=env, check=True)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-qm", "files")

    def check(self, *files: str, uv: bool = True) -> subprocess.CompletedProcess[str]:
        path = f"{self.bin}:/usr/bin:/bin" if uv else "/usr/bin:/bin"
        return subprocess.run(
            [str(self.root / "tools/checks/format.sh"), *files],
            cwd=self.root,
            env={"PATH": path, "HOME": str(self.root.parent)},
            capture_output=True,
            text=True,
            check=False,
        )

    def handed_over(self) -> list[str]:
        return sorted(self.calls.read_text().splitlines()) if self.calls.exists() else []

    def test_whole_tree_takes_our_tracked_and_untracked_python(self) -> None:
        for name in (*OURS[:3], *LEFT_OUT):
            self.write(self.root / name)
        self.commit()
        for name in OURS[3:]:
            self.write(self.root / name)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.handed_over(), sorted(OURS))

    def test_staged_files_are_filtered_the_same_way(self) -> None:
        for name in (*OURS, *LEFT_OUT_PYTHON):
            self.write(self.root / name)
        result = self.check(*OURS, *UPSTREAM, *LEFT_OUT_PYTHON)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.handed_over(), sorted(OURS))

    def test_the_hooks_end_of_options_is_not_a_file(self) -> None:
        self.write(self.root / "-c.py")
        result = self.check("--", "-c.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.handed_over(), ["-c.py"])

    def test_staged_files_that_are_all_left_out_pass_without_the_formatter(self) -> None:
        for name in LEFT_OUT_PYTHON:
            self.write(self.root / name)
        self.assertEqual(self.check(*UPSTREAM, *LEFT_OUT_PYTHON).returncode, 0)
        self.assertEqual(self.handed_over(), [])

    def test_a_tree_with_nothing_of_ours_fails(self) -> None:
        result = self.check()
        self.assertEqual(result.returncode, 2)
        self.assertIn("found no files of our own", result.stderr)

    def test_a_file_the_mirror_has_since_deleted_is_still_upstreams(self) -> None:
        self.write(self.root / OURS[0])
        self.git("switch", "-qc", "mirror")
        self.git("rm", "-q", UPSTREAM[0])
        self.git("commit", "-qm", "upstream drops a file")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("switch", "-q", "main")
        self.assertEqual(self.check().returncode, 0)
        self.assertEqual(self.handed_over(), [OURS[0]])

    def test_missing_upstream_mirror_fails(self) -> None:
        self.write(self.root / OURS[0])
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        for files in ((), (OURS[0],)):
            with self.subTest(files=files):
                result = self.check(*files)
                self.assertEqual(result.returncode, 2)
                self.assertIn("git fetch", result.stderr)
        self.assertEqual(self.handed_over(), [])

    def test_missing_uv_fails(self) -> None:
        self.write(self.root / OURS[0])
        for files in ((), (OURS[0],)):
            with self.subTest(files=files):
                self.assertNotEqual(self.check(*files, uv=False).returncode, 0)

    def test_a_refusal_from_the_formatter_is_passed_on(self) -> None:
        self.write(self.root / OURS[0])
        self.write(self.bin / "uv", "#!/bin/sh\nexit 1\n")
        self.assertNotEqual(self.check().returncode, 0)


if __name__ == "__main__":
    unittest.main()
