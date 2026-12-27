"""Self-check for shell.sh: which scripts it hands to the two tools, and that it fails when it cannot run.

Run directly: python3 -I tools/checks/test_shell.py
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

SCRIPT = Path(__file__).resolve().parent / "shell.sh"
UPSTREAM = ("install.sh", "docker/theirs.envsh")
OURS = ("tools/ours.sh", "scripts/a space.sh", "frontend/entry.envsh", "extras/deep/down/ours.bash")
LEFT_OUT = (".standards/pre-push.sh", ".lefthook/pre-push/standards.sh", ".stack-intel/mcp.sh", "tools/notes.py")


class ShellListTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name, "repo")
        self.bin = Path(directory.name, "bin")
        self.calls = Path(directory.name, "calls")
        self.write(self.root / "tools/checks/shell.sh", SCRIPT.read_text())
        (self.root / "tools/checks/shell.sh").chmod(0o755)
        self.stub_uv()
        self.git("init", "-q", "-b", "main")
        for name in UPSTREAM:
            self.write(self.root / name)
        self.git("add", *UPSTREAM)
        self.git("commit", "-qm", "upstream")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def stub_uv(self, refuses: str = "nothing") -> None:
        """Stands in for uv: logs each tool with the files it was given, and fails for the tool in `refuses`."""
        stub = (
            '#!/bin/sh\nshift 4\ntool=$1\nwhile [ "$1" != -- ]; do shift; done\nshift\n'
            f'for f in "$@"; do printf "%s:%s\\n" "$tool" "$f" >>"{self.calls}"; done\n'
            f'[ "$tool" != {refuses} ]\n'
        )
        self.write(self.bin / "uv", stub)
        (self.bin / "uv").chmod(0o755)

    def write(self, path: Path, body: str = "#!/bin/sh\n") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)

    def git(self, *args: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root.parent)}
        subprocess.run(["/usr/bin/git", *identity, *args], cwd=self.root, env=env, check=True)

    def check(self, *files: str, uv: bool = True) -> subprocess.CompletedProcess[str]:
        path = f"{self.bin}:/usr/bin:/bin" if uv else "/usr/bin:/bin"
        return subprocess.run(
            [str(self.root / "tools/checks/shell.sh"), *files],
            cwd=self.root,
            env={"PATH": path, "HOME": str(self.root.parent)},
            capture_output=True,
            text=True,
            check=False,
        )

    def handed_to(self, tool: str) -> list[str]:
        lines = self.calls.read_text().splitlines() if self.calls.exists() else []
        return sorted(line.removeprefix(f"{tool}:") for line in lines if line.startswith(f"{tool}:"))

    def test_both_tools_get_our_tracked_and_untracked_scripts(self) -> None:
        for name in (*OURS, *LEFT_OUT):
            self.write(self.root / name)
        self.git("add", OURS[0], *LEFT_OUT)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = sorted((*OURS, "tools/checks/shell.sh"))
        self.assertEqual(self.handed_to("shellcheck"), expected)
        self.assertEqual(self.handed_to("shfmt"), expected)

    def test_named_files_are_filtered_the_same_way(self) -> None:
        for name in OURS:
            self.write(self.root / name)
        result = self.check(*OURS, *UPSTREAM, *LEFT_OUT[:3])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.handed_to("shfmt"), sorted(OURS))

    def test_the_hooks_end_of_options_is_not_a_file(self) -> None:
        self.write(self.root / "-c.sh")
        result = self.check("--", "-c.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.handed_to("shfmt"), ["-c.sh"])

    def test_named_files_that_are_all_upstreams_pass_without_the_tools(self) -> None:
        self.assertEqual(self.check(*UPSTREAM).returncode, 0)
        self.assertEqual(self.handed_to("shfmt"), [])

    def test_a_tree_with_nothing_of_ours_fails(self) -> None:
        (self.root / "tools/checks/shell.sh").rename(self.root / "tools/checks/run")
        result = subprocess.run(
            ["/bin/sh", str(self.root / "tools/checks/run")],
            cwd=self.root,
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.root.parent)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("found no shell scripts", result.stderr)

    def test_missing_upstream_mirror_fails(self) -> None:
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        result = self.check()
        self.assertEqual(result.returncode, 2)
        self.assertIn("git fetch", result.stderr)

    def test_missing_uv_fails(self) -> None:
        self.assertNotEqual(self.check(uv=False).returncode, 0)

    def test_a_refusal_from_either_tool_is_passed_on_and_both_still_run(self) -> None:
        for tool in ("shellcheck", "shfmt"):
            with self.subTest(tool=tool):
                self.stub_uv(refuses=tool)
                self.calls.unlink(missing_ok=True)
                self.assertNotEqual(self.check().returncode, 0)
                self.assertEqual(self.handed_to("shfmt"), ["tools/checks/shell.sh"])


if __name__ == "__main__":
    unittest.main()
