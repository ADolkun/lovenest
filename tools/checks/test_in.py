"""Self-check for in.sh: a tree without its dependencies fails, and says what to run.

Run directly: python3 -I tools/checks/test_in.py
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

SCRIPT = Path(__file__).resolve().parent / "in.sh"


class InTreeTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "tools/checks").mkdir(parents=True)
        shutil.copy2(SCRIPT, self.root / "tools/checks/in.sh")
        for tree in ("backend", "frontend"):
            (self.root / tree).mkdir()
        # Stands in for uv and logs that it was reached.
        self.bin = self.root / "bin"
        self.executable(self.bin / "uv", f'#!/bin/sh\necho "uv $*" >>"{self.root}/calls"\n')

    def executable(self, path: Path, body: str = "#!/bin/sh\n") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        path.chmod(0o755)

    def run_in(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.root / "tools/checks/in.sh"), *args],
            env={"PATH": f"{self.bin}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_missing_dependencies_fail_and_name_the_fix(self) -> None:
        for tree in ("backend", "frontend"):
            with self.subTest(tree=tree):
                result = self.run_in(tree, "true")
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"{tree} dependencies are not installed", result.stderr)
                self.assertIn("tools/dev/sync-deps.sh", result.stderr)
        self.assertFalse((self.root / "calls").exists(), "uv must not be reached: it would install")

    def test_installed_backend_runs_through_a_locked_uv(self) -> None:
        self.executable(self.root / "backend/.venv/bin/ruff")
        self.assertEqual(self.run_in("backend", "ruff", "check").returncode, 0)
        self.assertEqual((self.root / "calls").read_text(), "uv run --locked ruff check\n")

    def test_installed_frontend_runs_its_own_binaries(self) -> None:
        self.executable(self.root / "frontend/node_modules/.bin/eslint", "#!/bin/sh\necho local-eslint\n")
        result = self.run_in("frontend", "eslint")
        self.assertEqual((result.returncode, result.stdout), (0, "local-eslint\n"))

    def test_unknown_tree_fails(self) -> None:
        self.assertEqual(self.run_in("..", "true").returncode, 2)


if __name__ == "__main__":
    unittest.main()
