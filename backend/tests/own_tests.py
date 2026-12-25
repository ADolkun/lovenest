"""Keeps a run to the tests this fork wrote or changed: `SUITE_ONLY_OURS=<the fewest to expect>`.

CI's PostgreSQL job sets it. What is ours is read by comparing with the merge base with
origin/main, the Securo mirror. A file the mirror does not have is ours whole, a renamed one
too. In an upstream file a test is ours when the mirror has none of its name, or its function
and decorators differ from the mirror's, or its class differs outside the methods (blank and
comment lines aside). The contract sweep always runs, and does not count towards the fewest.

A change to only a fixture, a helper, a module value (a list `parametrize` reads) or
`pytestmark` selects nothing: a known limit.
"""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path

import pytest

ONLY = "SUITE_ONLY_OURS"
BACKEND = Path(__file__).resolve().parents[1]
SWEEP = "tests/api_contract/"
_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True)  # noqa: S603, S607 -- fixed arguments, and git from PATH
    return done.stdout


def _span(node: _Function | ast.ClassDef) -> range:
    first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
    return range(first, (node.end_lineno or node.lineno) + 1)


def _tests(source: str) -> dict[str, tuple[str, ...]]:
    """Each `test` and `Class::test` of `source`, with the lines that make it what it is."""
    text = source.splitlines()
    found: dict[str, tuple[str, ...]] = {}

    def walk(body: list[ast.stmt], prefix: str, of_classes: tuple[str, ...]) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                members = {
                    n for member in node.body if isinstance(member, _Function | ast.ClassDef) for n in _span(member)
                }
                own = (text[n - 1].strip() for n in _span(node) if n not in members)
                kept = tuple(line for line in own if line and not line.startswith("#"))
                walk(node.body, f"{prefix}{node.name}::", of_classes + kept)
            elif isinstance(node, _Function) and node.name.startswith("test"):
                found[prefix + node.name] = of_classes + tuple(text[n - 1] for n in _span(node))

    walk(ast.parse(source).body, "", ())
    return found


class Ours:
    """Whether a test of the checkout at `root` is one of ours."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.base = _git(root, "merge-base", "origin/main", "HEAD").strip()
        self.upstream = set(_git(root, "ls-tree", "-r", "--name-only", self.base, "--", "tests").splitlines())
        diff = _git(root, "diff", "--name-only", "--no-renames", "--relative", self.base, "--", "tests")
        self.changed = set(diff.splitlines())
        self.differing: dict[str, set[str]] = {}

    def __call__(self, path: str, name: str) -> bool:
        if path not in self.upstream:
            return True
        if path not in self.changed:
            return False
        if path not in self.differing:
            now = _tests((self.root / path).read_text(encoding="utf-8"))
            was = _tests(_git(self.root, "show", f"{self.base}:./{path}"))
            self.differing[path] = {test for test, lines in now.items() if was.get(test) != lines}
        return name in self.differing[path]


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
