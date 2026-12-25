"""Keeps a run to the tests this fork wrote or changed: `SUITE_ONLY_OURS=<the fewest to expect>`.

CI's PostgreSQL job sets it. What is ours is read from the diff against the merge base with
origin/main, the Securo mirror. A file the mirror does not have is ours whole, a renamed one
too. In an upstream file a test is ours when a line of it or of its decorators was added,
changed or taken out, or a line of its class outside the methods was added or changed. The
contract sweep always runs, and does not count towards the fewest.

A change to only a fixture, a helper, a module value (a list `parametrize` reads) or
`pytestmark` selects nothing: a known limit.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest

ONLY = "SUITE_ONLY_OURS"
BACKEND = Path(__file__).resolve().parents[1]
SWEEP = "tests/api_contract/"
_HUNK = re.compile(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@")
_Function = ast.FunctionDef | ast.AsyncFunctionDef
# The line numbers a diff added, and where it only took lines out: after which line, and how deep they sat.
_Lines = tuple[set[int], set[tuple[int, int]]]


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True)  # noqa: S603, S607 -- fixed arguments, and git from PATH
    return done.stdout


def _changed_lines(diff: str) -> dict[str, _Lines]:
    files: dict[str, _Lines] = {}
    lines: _Lines = (set(), set())
    removed_at: int | None = None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            lines = files.setdefault(line.removeprefix("+++ b/"), (set(), set()))
        elif hunk := _HUNK.match(line):
            start, count = int(hunk[1]), int(hunk[2] or 1)
            lines[0].update(range(start, start + count))
            removed_at = None if count else start
        elif removed_at is not None and line.startswith("-") and line[1:].strip():
            lines[1].add((removed_at, len(line[1:]) - len(line[1:].lstrip())))
            removed_at = None
    return files


def _span(node: _Function | ast.ClassDef) -> range:
    first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
    return range(first, (node.end_lineno or node.lineno) + 1)


def _touched(source: str, changed: _Lines) -> set[str]:
    """The `test` and `Class::test` names of `source` that the changed lines reach."""
    added, removed = changed
    text = source.splitlines()
    code = {number for number in added if text[number - 1].strip() and not text[number - 1].lstrip().startswith("#")}
    found: set[str] = set()

    def walk(body: list[ast.stmt], prefix: str, *, whole: bool) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                members = [_span(member) for member in node.body if isinstance(member, _Function | ast.ClassDef)]
                own = {number for number in code & set(_span(node)) if not any(number in m for m in members)}
                walk(node.body, f"{prefix}{node.name}::", whole=whole or bool(own))
            elif isinstance(node, _Function) and node.name.startswith("test"):
                span = _span(node)
                # Deeper than the `def` it follows: the lines were this test's, not the next thing's.
                lost = any(after in span and depth > node.col_offset for after, depth in removed)
                if whole or lost or added & set(span):
                    found.add(prefix + node.name)

    walk(ast.parse(source).body, "", whole=False)
    return found


class Ours:
    """Whether a test of the checkout at `root` is one of ours."""

    def __init__(self, root: Path) -> None:
        base = _git(root, "merge-base", "origin/main", "HEAD").strip()
        self.root = root
        self.upstream = set(_git(root, "ls-tree", "-r", "--name-only", base, "--", "tests").splitlines())
        diff = _git(root, "diff", "-U0", "--no-renames", "--relative", base, "--", "tests")
        self.changed = _changed_lines(diff)
        self.touched: dict[str, set[str]] = {}

    def __call__(self, path: str, name: str) -> bool:
        if path not in self.upstream:
            return True
        if path not in self.changed:
            return False
        if path not in self.touched:
            self.touched[path] = _touched((self.root / path).read_text(encoding="utf-8"), self.changed[path])
        return name in self.touched[path]


# First, so that the floor is checked before a shard takes its slice.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    fewest = os.environ.get(ONLY)
    if not fewest:
        return
    ours = Ours(BACKEND)
    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    selected = 0
    for item in items:
        path = item.path.relative_to(BACKEND).as_posix()
        if path.startswith(SWEEP):
            kept.append(item)
            continue
        classes = [node.name for node in item.listchain() if isinstance(node, pytest.Class)]
        function = item.originalname if isinstance(item, pytest.Function) else item.name
        if ours(path, "::".join([*classes, function])):
            kept.append(item)
            selected += 1
        else:
            dropped.append(item)
    if selected < max(int(fewest), 1):
        message = f"{ONLY}: selected {selected} tests of ours, expected at least {max(int(fewest), 1)}"
        raise pytest.UsageError(message)
    config.hook.pytest_deselected(items=dropped)
    items[:] = kept
