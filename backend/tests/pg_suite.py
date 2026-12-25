"""Run the tests on PostgreSQL, which the app uses, instead of SQLite (fork-only).

With `SUITE_DATABASE=postgres`, each pytest process creates a database of its own on the server of
`POSTGRES_TEST_URL` and drops it at the end. A server it cannot use fails the run.

Foreign keys are off, as in SQLite: the tests are written for that.
"""

import os
import socket
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import Base

SWITCH = "SUITE_DATABASE"

_SQLITE_FUNCTION = "registers a SQL function on a SQLite connection"
_CASCADE = "reads a cascade: foreign keys are off here, and SQLite's create_all installs triggers in their place"
_NAIVE_TIME = "compares a stored time with a naive one, which only SQLite returns"
_ONE_CONNECTION = "opens a second session over its own open transaction, and SQLite shares one connection"
_TEXT_IN_INTEGER = "writes text into an integer column, which only SQLite takes"
# Not strict: either order is a pass.
_TIE = "reads two rows of one date ordered by date alone"
_OVERFLOW = "upstream's bug: the row is flushed before its size check, so PostgreSQL answers numeric field overflow"

# Upstream's tests that cannot pass here. Strict, so one that starts passing fails the run and leaves the list.
_IMPORT = "tests/test_asset_import_service.py::"
_TRADE = "tests/test_asset_transaction_service.py::"
_CONNECTIONS = "tests/test_connections_api.py::"
_DASHBOARD = "tests/test_dashboard_service_coverage.py::"
FAILS_ON_POSTGRES = {
    f"{_IMPORT}test_a_row_that_would_overflow_the_holding_is_refused[rows0]": _OVERFLOW,
    f"{_IMPORT}test_a_row_that_would_overflow_the_holding_is_refused[rows1]": _OVERFLOW,
    f"{_IMPORT}test_undo_is_refused_when_the_position_left_would_be_too_large": _OVERFLOW,
    f"{_IMPORT}test_a_distinct_order_at_a_converted_rows_price_is_imported": _TIE,
    f"{_TRADE}test_a_reverse_split_that_lifts_the_average_past_its_column_is_refused": _OVERFLOW,
    f"{_TRADE}test_a_split_after_the_last_quote_stores_no_price_for_today": _NAIVE_TIME,
    f"{_TRADE}test_the_refresh_skips_a_close_from_before_the_split": _NAIVE_TIME,
    f"{_TRADE}test_the_refresh_reads_split_dates_after_locking_the_holdings": _NAIVE_TIME,
    f"{_TRADE}test_the_single_refresh_skips_a_close_from_before_the_split": _NAIVE_TIME,
    f"{_TRADE}test_the_single_refresh_survives_a_failed_close_lookup": _NAIVE_TIME,
    f"{_TRADE}test_the_refresh_fallback_skips_a_quote_on_the_split_day": _NAIVE_TIME,
    f"{_TRADE}test_a_trade_without_splits_updates_today_but_not_the_quote_time": _NAIVE_TIME,
    f"{_CONNECTIONS}test_sync_connection_rate_limited_after_mid_sync_delete_returns_404": _ONE_CONNECTION,
    f"{_CONNECTIONS}test_oauth_callback_suspended_workspace_returns_403": _ONE_CONNECTION,
    "tests/test_connection_service.py::test_sync_connection_enable_banking_keeps_hold_without_evidence"
    "[invoice-allocated]": _TEXT_IN_INTEGER,
    "tests/test_dashboard_service.py::test_spending_and_trend_keep_closed_account_history": _SQLITE_FUNCTION,
    f"{_DASHBOARD}test_dashboard_projects_pending_owner_share_only": _SQLITE_FUNCTION,
    f"{_DASHBOARD}test_monthly_trend": _SQLITE_FUNCTION,
    "tests/test_mortgage_payments_api.py::test_deleting_payment_removes_its_principal_entry": _CASCADE,
    "tests/test_reimbursement_service.py::test_deleting_a_row_removes_its_allocations": _CASCADE,
}


def server_url() -> URL | None:
    wanted = os.environ.get(SWITCH, "")
    if not wanted:
        return None
    url = os.environ.get("POSTGRES_TEST_URL")
    if wanted != "postgres" or not url:
        message = f"{SWITCH}={wanted!r}: the one value is `postgres`, and it needs POSTGRES_TEST_URL to name the server"
        raise pytest.UsageError(message)
    return make_url(url)


def _engine(server: URL, database: str) -> AsyncEngine:
    # A session that waits for another test's open transaction fails instead of hanging the run.
    settings = {"session_replication_role": "replica", "lock_timeout": "10s", "synchronous_commit": "off"}
    return create_async_engine(server.set(database=database), connect_args={"server_settings": settings})


async def _run_on_server(server: URL, statement: str) -> None:
    admin = create_async_engine(server, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.exec_driver_sql(statement)
    await admin.dispose()


async def _script(engine: AsyncEngine, block: str) -> None:
    async with engine.begin() as conn:
        await conn.exec_driver_sql(f"DO $$ DECLARE r record; full_ boolean; BEGIN {block} END $$")


def _each_filled(schema: str, statement: str) -> str:
    """PL/pgSQL running `statement` (a `format` string over the table name) for each table with rows."""
    return f"""
        FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = '{schema}' LOOP
            EXECUTE format('SELECT EXISTS (SELECT 1 FROM {schema}.%I)', r.tablename) INTO full_;
            IF full_ THEN EXECUTE format('{statement}', r.tablename, r.tablename); END IF;
        END LOOP;
    """  # noqa: S608 -- every caller passes literals


_EMPTY = _each_filled("public", "DELETE FROM public.%I")


def use(conftest: dict[str, object]) -> None:
    """Point `tests/conftest.py` at PostgreSQL; call at its end, so these names win."""
    server = server_url()
    if server is None:
        return
    database = f"{server.database}_suite_{uuid.uuid4().hex[:12]}"
    engine = _engine(server, database)

    @pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
    async def setup_database() -> AsyncIterator[None]:
        await _run_on_server(server, f'CREATE DATABASE "{database}"')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            yield
        finally:
            await engine.dispose()
            await _run_on_server(server, f'DROP DATABASE "{database}" WITH (FORCE)')

    @pytest_asyncio.fixture
    async def clean_db() -> None:
        await _script(engine, _EMPTY)

    @pytest.fixture(autouse=True)
    def known_failure_on_postgres(request: pytest.FixtureRequest) -> None:
        if reason := FAILS_ON_POSTGRES.get(request.node.nodeid):
            request.applymarker(pytest.mark.xfail(reason=reason, strict=reason != _TIE))

    sessions = conftest["TestSessionLocal"]
    assert isinstance(sessions, async_sessionmaker)
    sessions.configure(bind=engine)
    conftest.update(
        engine=engine,
        setup_database=setup_database,
        clean_db=clean_db,
        _known_failure_on_postgres=known_failure_on_postgres,
    )


def use_in_sweep(conftest: dict[str, object]) -> None:
    """Snapshot and restore the sweep's world in PostgreSQL; call at the end of its conftest."""
    server = server_url()
    if server is None:
        return
    engine = conftest["engine"]
    assert isinstance(engine, AsyncEngine)
    store = conftest["_WorldStore"]
    assert isinstance(store, type)

    class Image:
        """Stands where upstream has SQLite's in-memory copy: `live.backup(image)` and back."""

        async def backup(self, _live: object) -> None:
            restore = _each_filled("snap", "INSERT INTO public.%I SELECT * FROM snap.%I")
            await _script(engine, _EMPTY + restore)

    class Live:
        async def backup(self, _image: Image) -> None:
            copy = _each_filled("public", "CREATE TABLE snap.%I AS TABLE public.%I")
            await _script(engine, f"DROP SCHEMA IF EXISTS snap CASCADE; CREATE SCHEMA snap; {copy}")

    @asynccontextmanager
    async def test_database() -> AsyncGenerator[Live]:
        yield Live()

    @pytest_asyncio.fixture(scope="session")
    async def world_store() -> object:
        return store(Image())

    # asyncpg connects through `socket.connect`, which the sweep blocks to keep the app off the network.
    real_connect = socket.socket.connect
    addresses = {info[4][:2] for info in socket.getaddrinfo(server.host, server.port or 5432, type=socket.SOCK_STREAM)}

    @pytest.fixture(autouse=True)
    def reach_postgres(_no_outbound_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
        guarded = socket.socket.connect

        def connect(sock: socket.socket, address: tuple[object, ...]) -> None:
            (real_connect if address[:2] in addresses else guarded)(sock, address)

        monkeypatch.setattr(socket.socket, "connect", connect)

    conftest.update(_test_database=test_database, _world_store=world_store, _reach_postgres=reach_postgres)
