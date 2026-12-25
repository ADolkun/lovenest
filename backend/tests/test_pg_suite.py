import os

import pytest

from tests import pg_suite
from tests.conftest import engine

SERVER = "postgresql+asyncpg://user:secret@db.invalid:5432/tests"


@pytest.mark.parametrize(
    ("switch", "url", "expected"),
    [
        (None, None, None),
        (None, SERVER, None),
        ("", SERVER, None),
        ("postgres", SERVER, "db.invalid"),
    ],
)
def test_the_suite_moves_to_postgresql_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, switch: str | None, url: str | None, expected: str | None
) -> None:
    for name, value in ((pg_suite.SWITCH, switch), ("POSTGRES_TEST_URL", url)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    server = pg_suite.server_url()

    assert (server.host if server else None) == expected


@pytest.mark.parametrize(
    ("switch", "url"), [("postgres", None), ("postgres", ""), ("postgress", SERVER), ("1", SERVER)]
)
def test_a_run_that_cannot_use_postgresql_is_refused(
    monkeypatch: pytest.MonkeyPatch, switch: str, url: str | None
) -> None:
    monkeypatch.setenv(pg_suite.SWITCH, switch)
    if url is None:
        monkeypatch.delenv("POSTGRES_TEST_URL", raising=False)
    else:
        monkeypatch.setenv("POSTGRES_TEST_URL", url)

    with pytest.raises(pytest.UsageError, match="POSTGRES_TEST_URL"):
        pg_suite.server_url()


# Without conftest's call into pg_suite the run stays on SQLite and passes.
def test_the_switch_moves_this_run() -> None:
    assert engine.dialect.name == ("postgresql" if os.environ.get(pg_suite.SWITCH) else "sqlite")
