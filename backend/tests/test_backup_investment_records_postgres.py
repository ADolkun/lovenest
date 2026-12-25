"""The same round trips on PostgreSQL, which enforces the foreign keys between the records."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.database import get_async_session
from app.main import app
from tests.test_backup_investment_records import (  # noqa: F401 -- rerun on PostgreSQL
    test_a_copy_in_a_new_workspace_keeps_working,
    test_a_restore_in_place_puts_every_record_back_as_it_was,
    test_an_older_backup_is_not_restored_over_records_it_cannot_put_back,
)
from tests.test_owned_transfers_integration import transfers as transfers

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions: async_sessionmaker[AsyncSession]) -> None:
    """Each test starts in a fresh per-test PostgreSQL schema."""


@pytest_asyncio.fixture
async def client(
    postgres_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    async def pg_session() -> AsyncIterator[AsyncSession]:
        async with postgres_sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, pg_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
