"""Self-check for network_allowlist.py: which test files the allowlist may name.

Run directly: python3 -I tools/checks/test_network_allowlist.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import override

SCRIPT = Path(__file__).resolve().parent / "network_allowlist.py"
THEIRS = "src/pages/theirs.test.tsx"
OURS = "src/pages/ours.test.ts"


class AllowlistTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name, "repo")
        (self.root / "tools/checks").mkdir(parents=True)
        shutil.copy2(SCRIPT, self.root / "tools/checks")
        self.git("init", "-q", "-b", "main")
        self.write(f"frontend/{THEIRS}")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.write(f"frontend/{OURS}")
        self.commit()

    def write(self, name: str, body: str = "export {}\n") -> None:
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

    def check(self, entries: str) -> subprocess.CompletedProcess[str]:
        self.write("frontend/src/test/network-allowlist.ts", f"export const networkAllowlist = {{\n{entries}\n}}\n")
        return subprocess.run(
            [sys.executable, "-I", str(self.root / "tools/checks/network_allowlist.py")],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_an_upstream_test_may_be_listed(self) -> None:
        for value in ("'why'", "WHY_CONSTANT", '"it asks for a row\'s groups"'):
            with self.subTest(value=value):
                result = self.check(f"  // a comment\n  '{THEIRS}': {value},")
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_test_of_ours_or_a_missing_one_is_refused(self) -> None:
        for name in (OURS, "src/pages/gone.test.tsx", "src/pages/gone.spec.tsx"):
            for quote in ("'", '"'):
                with self.subTest(name=name, quote=quote):
                    result = self.check(f"  '{THEIRS}': 'why',\n  {quote}{name}{quote}: 'why',")
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(name, result.stderr)

    def test_a_list_it_cannot_read_fails(self) -> None:
        for extra in (
            "",
            "  ['src/pages/' + 'ours.test.ts']: 'why',",
            "  // uses {x}\n  ...more,",
            "  ...more,",
            f"  '{THEIRS}': 'why', '{OURS}': 'why',",
        ):
            with self.subTest(extra=extra):
                entries = f"  '{THEIRS}': 'why',\n{extra}" if extra else ""
                self.assertEqual(self.check(entries).returncode, 2)

    def test_missing_upstream_mirror_fails(self) -> None:
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        result = self.check(f"  '{THEIRS}': 'why',")
        self.assertEqual(result.returncode, 2)
        self.assertIn("git fetch", result.stderr)


if __name__ == "__main__":
    unittest.main()
