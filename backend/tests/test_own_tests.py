import subprocess
import textwrap
from pathlib import Path

import pytest

from tests import conftest, own_tests

OLD = """\
    import pytest

    ROWS = [1]


    @pytest.fixture
    def row():
        return 1


    def helper():
        return 1


    def test_one(row):
        assert row
        assert helper()


    @pytest.mark.parametrize("n", [1])
    def test_rows(n):
        assert n


    async def test_later():
        assert True


    class TestThing:
        size = 1

        def test_a(self):
            assert self.size

        def test_b(self):
            assert True
"""
NAMES = ["test_one", "test_rows", "test_later", "test_added", "TestThing::test_a", "TestThing::test_b"]


def _git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null"]
    subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True)  # noqa: S603, S607 -- fixed arguments, and git from PATH


def _ours(root: Path, path: str, new: str) -> list[str]:
    (root / "tests").mkdir()
    (root / "tests/test_a.py").write_text(textwrap.dedent(OLD))
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "upstream")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    (root / "tests/test_a.py").unlink()
    (root / path).write_text(textwrap.dedent(new))
    _git(root, "add", "-A")
    ours = own_tests.Ours(root)
    return [name for name in NAMES if ours(path, name)]


def _edit(old: str, new: str) -> str:
    assert OLD.count(old) == 1
    return OLD.replace(old, new)


@pytest.mark.parametrize(
    ("path", "new", "expected"),
    [
        pytest.param("tests/test_new.py", OLD, NAMES, id="a-file-upstream-does-not-have"),
        pytest.param("tests/test_renamed.py", OLD, NAMES, id="a-renamed-file"),
        pytest.param(
            "tests/test_a.py",
            OLD + "\n\n    def test_added():\n        assert True\n",
            ["test_added"],
            id="a-new-test-in-an-upstream-file",
        ),
        pytest.param(
            "tests/test_a.py",
            _edit("assert helper()", "assert helper() == 1"),
            ["test_one"],
            id="a-changed-line-in-a-test",
        ),
        pytest.param(
            "tests/test_a.py", _edit("        assert helper()\n", ""), ["test_one"], id="a-removed-line-in-a-test"
        ),
        pytest.param("tests/test_a.py", _edit('"n", [1]', '"n", [1, 2]'), ["test_rows"], id="a-parametrize-line"),
        pytest.param(
            "tests/test_a.py",
            _edit('    @pytest.mark.parametrize("n", [1])\n', ""),
            ["test_rows"],
            id="a-removed-decorator",
        ),
        pytest.param(
            "tests/test_a.py",
            _edit("        assert helper()\n", "\n\n    def test_added():\n        pass\n"),
            ["test_one", "test_added"],
            id="a-last-line-turned-into-a-new-test",
        ),
        pytest.param(
            "tests/test_a.py",
            _edit("        assert True\n\n\n    class", "        assert 1\n\n\n    class"),
            ["test_later"],
            id="an-async-test",
        ),
        pytest.param(
            "tests/test_a.py",
            _edit("assert self.size", "assert self.size == 1"),
            ["TestThing::test_a"],
            id="a-method",
        ),
        pytest.param(
            "tests/test_a.py",
            _edit(
                "        def test_b",
                "        # more\n        def test_added(self):\n            pass\n\n        def test_b",
            ),
            [],
            id="a-new-method-leaves-its-neighbours",
        ),
        pytest.param(
            "tests/test_a.py",
            _edit("size = 1", "size = 2"),
            ["TestThing::test_a", "TestThing::test_b"],
            id="a-line-of-the-class-body",
        ),
        pytest.param(
            "tests/test_a.py",
            _edit("return 1\n\n\n    def helper", "return 2\n\n\n    def helper"),
            [],
            id="only-a-fixture",
        ),
        pytest.param(
            "tests/test_a.py",
            _edit("def helper():\n        return 1", "def helper():\n        return 2"),
            [],
            id="only-a-helper",
        ),
        pytest.param("tests/test_a.py", _edit("ROWS = [1]", "ROWS = [2]"), [], id="only-a-module-value"),
    ],
)
def test_which_tests_are_ours(tmp_path: Path, path: str, new: str, expected: list[str]) -> None:
    assert _ours(tmp_path, path, new) == expected


# The checkout itself is not asked: a shallow clone has no origin/main.
@pytest.mark.parametrize(("is_ours", "fewest", "floor"), [(False, "0", 1), (True, "2", 2)])
def test_a_run_that_selects_too_few_fails(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, *, is_ours: bool, fewest: str, floor: int
) -> None:
    monkeypatch.setattr(own_tests, "Ours", lambda _root: lambda _path, _name: is_ours)
    monkeypatch.setenv(own_tests.ONLY, fewest)
    with pytest.raises(pytest.UsageError, match=f"expected at least {floor}"):
        own_tests.pytest_collection_modifyitems(request.config, [request.node])


def test_conftest_registers_the_selection() -> None:
    assert vars(conftest)["pytest_collection_modifyitems"] is own_tests.pytest_collection_modifyitems
