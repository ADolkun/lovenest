"""Run the tests on PostgreSQL, which the app uses, instead of SQLite (fork-only).

With `SUITE_DATABASE=postgres`, each pytest process creates a database of its own on the server of
`POSTGRES_TEST_URL` and drops it at the end. A server it cannot use fails the run.

Foreign keys are off, as in SQLite: the tests are written for that.
"""

import os
import socket
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import Base
from tests import own_tests

SWITCH = "SUITE_DATABASE"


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
    """Point `tests/conftest.py` at PostgreSQL and add the `own_tests` selection; call at its end."""
    conftest["pytest_collection_modifyitems"] = own_tests.pytest_collection_modifyitems
    server = server_url()
    if server is None:
        return
    # asyncpg reads a naive time as local time, and CI's clock is UTC: a local run has to answer as CI does.
    os.environ["TZ"] = "UTC"
    time.tzset()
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

    sessions = conftest["TestSessionLocal"]
    assert isinstance(sessions, async_sessionmaker)
    sessions.configure(bind=engine)
    conftest.update(
        engine=engine,
        setup_database=setup_database,
        clean_db=clean_db,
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
    # The routes upstream's sweep skips because their SQL needs PostgreSQL. Imported here: only the sweep has them.
    from tests.api_contract import cases, harness  # noqa: PLC0415 -- the contract package imports this module

    harness.BASELINE[cases.VARIANT_OK].update({f"{method} {path}": 200 for method, path in cases.POSTGRES_ONLY})
    cases.POSTGRES_ONLY.clear()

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
