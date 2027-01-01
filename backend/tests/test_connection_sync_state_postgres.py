"""Connection retry state across real PostgreSQL transactions."""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Generator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Never
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.account import Account
from app.models.asset import Asset
from app.models.bank_connection import BankConnection
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.providers.base import (
    AccountData,
    ConnectionData,
    HoldingData,
    ProviderUserActionRequired,
    SessionExpiredError,
    TransactionData,
)
from app.services import connection_service, fx_rate_service, owned_transfer_service
from app.tasks import sync_tasks

pytestmark = pytest.mark.asyncio

# Seconds that only a hang takes: a slow runner must not reach it.
_HUNG = 60


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions: async_sessionmaker[AsyncSession]) -> None:
    """Each PostgreSQL fixture owns a fresh schema."""


async def _connection(session: AsyncSession, user: User, workspace: Workspace) -> BankConnection:
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        provider="test",
        external_id="sync-test",
        institution_name="Test Bank",
        credentials={"token": "old"},
        settings={"sync_assets": False},
        status="active",
    )
    session.add(connection)
    await session.commit()
    return connection


def _provider() -> AsyncMock:
    provider = AsyncMock()
    provider.refresh_credentials.return_value = {"token": "old-refreshed"}
    no_accounts: list[AccountData] = []
    provider.get_accounts.return_value = no_accounts
    provider.handle_oauth_callback.return_value = ConnectionData(
        external_id="reconnected",
        institution_name="Test Bank",
        credentials={"token": "new"},
        accounts=[],
    )
    return provider


@contextlib.contextmanager
def _lock_wait_without_limit(waiting: AsyncSession) -> Generator[asyncio.Future[int]]:
    """Let `waiting` queue for a connection's lock as long as the sync takes, and give its server process.

    The app gives up after a second, and a slow runner's sync can need longer to finish. What happens then has its own
    tests, but they don't time it: that the limit is a second is checked here.
    """
    read = connection_service.get_connection
    process: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def read_without_limit(session: AsyncSession, *args: Any, **kwargs: Any) -> BankConnection | None:
        if session is waiting and not process.done():
            assert await session.scalar(text("SHOW lock_timeout")) == "1s"
            await session.execute(text("SET LOCAL lock_timeout = 0"))
            process.set_result(await session.scalar(text("SELECT pg_backend_pid()")) or 0)
        return await read(session, *args, **kwargs)

    with patch.object(connection_service, "get_connection", side_effect=read_without_limit):
        yield process


async def _until_queued(observer: AsyncSession, process: asyncio.Future[int], task: asyncio.Task[Any]) -> None:
    queued = text("SELECT cardinality(pg_blocking_pids(:process)) > 0")
    while not (process.done() and await observer.scalar(queued, {"process": process.result()})):
        assert not task.done(), "it did not wait for the sync"
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("trigger", ["by_hand", "hourly"])
async def test_a_sync_that_finds_the_investments_busy_is_no_failure(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
    trigger: str,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection.settings = {"sync_assets": True}
    # Synced just now, so the hourly job leaves it alone.
    other = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="test",
        external_id="other-connection",
        institution_name="Other Bank",
        credentials={"token": "other"},
        status="active",
        last_sync_at=datetime.now(UTC),
    )
    session.add(other)
    await session.commit()
    connection_id, other_id = connection.id, other.id
    provider = _provider()
    no_holdings: list[HoldingData] = []
    provider.get_holdings.return_value = no_holdings

    async with postgres_sessions() as blocker:
        await blocker.scalar(select(BankConnection).where(BankConnection.id == other_id).with_for_update())
        with patch.object(connection_service, "get_provider", return_value=provider):
            if trigger == "hourly":
                totals = await sync_tasks._sync_stale(postgres_sessions)  # noqa: SLF001 -- the job without Celery
                assert totals == {"synced": 0, "rate_limited": 0, "backing_off": 0}
            else:
                with pytest.raises(owned_transfer_service.InvestmentBusyError):
                    await connection_service.sync_connection(session, connection_id, test_workspace.id, test_user.id)
        await blocker.rollback()

    await session.rollback()
    await session.refresh(connection)
    assert connection.status == "active"
    assert connection.last_sync_at is None
    assert connection.settings == {"sync_assets": True}


async def test_reconnect_waits_for_sync_and_refreshes_cached_state(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection_id, user_id, workspace_id = connection.id, test_user.id, test_workspace.id
    provider = _provider()
    syncing = asyncio.Event()
    release = asyncio.Event()

    async def get_accounts(credentials: dict[str, str]) -> list[AccountData]:
        syncing.set()
        await release.wait()
        return []

    provider.get_accounts.side_effect = get_accounts
    async with postgres_sessions() as sync_session, postgres_sessions() as reconnect_session:
        # A request can have loaded this row before waiting for the sync lock.
        cached = await reconnect_session.get(BankConnection, connection_id)
        assert cached is not None
        assert cached.sync_state_version == 0
        await reconnect_session.commit()
        with (
            patch.object(connection_service, "get_provider", return_value=provider),
            _lock_wait_without_limit(reconnect_session) as process,
        ):
            sync_task = asyncio.create_task(
                connection_service.sync_connection(
                    sync_session,
                    connection_id,
                    workspace_id,
                    user_id,
                )
            )
            await asyncio.wait_for(syncing.wait(), timeout=_HUNG)
            reconnect_task = asyncio.create_task(
                connection_service.handle_oauth_callback(
                    reconnect_session,
                    workspace_id,
                    user_id,
                    "setup-token",
                    provider_name="test",
                    reconnect_connection_id=connection_id,
                )
            )
            try:
                await asyncio.wait_for(_until_queued(session, process, reconnect_task), timeout=_HUNG)
                provider.handle_oauth_callback.assert_not_awaited()
            finally:
                release.set()
                await asyncio.wait_for(sync_task, timeout=_HUNG)
                reconnected = await asyncio.wait_for(reconnect_task, timeout=_HUNG)

    assert reconnected.credentials == {"token": "new"}
    assert reconnected.last_sync_at is None
    assert reconnected.status == "active"
    # The waiting request must read the committed version before incrementing.
    assert reconnected.sync_state_version == 2


async def test_reconnect_waits_for_failed_sync_status_commit(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection_id, user_id, workspace_id = connection.id, test_user.id, test_workspace.id
    provider = _provider()
    provider.get_accounts.side_effect = RuntimeError("temporary provider failure")
    failure_waiting = asyncio.Event()
    release = asyncio.Event()
    update_status = connection_service._set_sync_status_if_current

    async def pause_failure(*args: Any, **kwargs: Any) -> None:
        failure_waiting.set()
        await release.wait()
        await update_status(*args, **kwargs)

    async with postgres_sessions() as sync_session, postgres_sessions() as reconnect_session:
        with (
            patch.object(connection_service, "get_provider", return_value=provider),
            _lock_wait_without_limit(reconnect_session) as process,
            patch.object(
                connection_service,
                "_set_sync_status_if_current",
                side_effect=pause_failure,
            ),
        ):
            sync_task = asyncio.create_task(
                connection_service.sync_connection(
                    sync_session,
                    connection_id,
                    workspace_id,
                    user_id,
                )
            )
            await asyncio.wait_for(failure_waiting.wait(), timeout=_HUNG)
            reconnect_task = asyncio.create_task(
                connection_service.handle_oauth_callback(
                    reconnect_session,
                    workspace_id,
                    user_id,
                    "setup-token",
                    provider_name="test",
                    reconnect_connection_id=connection_id,
                )
            )
            try:
                await asyncio.wait_for(_until_queued(session, process, reconnect_task), timeout=_HUNG)
                provider.handle_oauth_callback.assert_not_awaited()
            finally:
                release.set()
                with pytest.raises(RuntimeError, match="temporary provider failure"):
                    await asyncio.wait_for(sync_task, timeout=_HUNG)
                await asyncio.wait_for(reconnect_task, timeout=_HUNG)

    await session.refresh(connection)
    assert connection.credentials == {"token": "new"}
    assert connection.status == "active"
    assert connection.last_sync_at is None
    assert connection.last_sync_error_account_id is None
    assert connection.sync_state_version == 2


async def test_waiting_expired_failure_is_not_lost_after_processing_failure(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection_id, user_id, workspace_id = connection.id, test_user.id, test_workspace.id
    provider = _provider()
    first_reading = asyncio.Event()
    fail_first = asyncio.Event()
    second_reading = asyncio.Event()
    fail_second = asyncio.Event()
    first_stamping = asyncio.Event()
    release_first_stamp = asyncio.Event()
    first_stamped = asyncio.Event()
    reads = 0

    async def get_accounts(credentials: dict[str, str]) -> Never:
        nonlocal reads
        reads += 1
        if reads == 1:
            first_reading.set()
            await fail_first.wait()
            raise RuntimeError("temporary processing failure")
        second_reading.set()
        await fail_second.wait()
        raise SessionExpiredError("consent expired")

    provider.get_accounts.side_effect = get_accounts
    update_status = connection_service._set_sync_status_if_current
    async with postgres_sessions() as first_session, postgres_sessions() as second_session:

        async def ordered_status_update(sync_session: AsyncSession, *args: Any, **kwargs: Any) -> None:
            if sync_session is first_session:
                first_stamping.set()
                await release_first_stamp.wait()
                await update_status(sync_session, *args, **kwargs)
                first_stamped.set()
            else:
                await first_stamped.wait()
                await update_status(sync_session, *args, **kwargs)

        with (
            patch.object(connection_service, "get_provider", return_value=provider),
            patch.object(
                connection_service,
                "_set_sync_status_if_current",
                side_effect=ordered_status_update,
            ),
        ):
            first_task = asyncio.create_task(
                connection_service.sync_connection(
                    first_session,
                    connection_id,
                    workspace_id,
                    user_id,
                )
            )
            await asyncio.wait_for(first_reading.wait(), timeout=_HUNG)
            second_task = asyncio.create_task(
                connection_service.sync_connection(
                    second_session,
                    connection_id,
                    workspace_id,
                    user_id,
                )
            )
            fail_first.set()
            await asyncio.wait_for(first_stamping.wait(), timeout=_HUNG)
            try:
                await asyncio.wait_for(second_reading.wait(), timeout=0.1)
                second_read_before_status = True
            except TimeoutError:
                second_read_before_status = False
            finally:
                release_first_stamp.set()
                fail_second.set()
                results = await asyncio.wait_for(
                    asyncio.gather(first_task, second_task, return_exceptions=True),
                    timeout=_HUNG,
                )

    assert isinstance(results[0], RuntimeError)
    assert isinstance(results[1], SessionExpiredError)
    await session.refresh(connection)
    assert connection.status == "expired"
    assert connection.sync_state_version == 2
    assert not second_read_before_status


@pytest.mark.parametrize("newer_operation", ["sync", "reconnect"])
async def test_stale_failure_guard_keeps_newer_committed_result(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
    newer_operation: str,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection_id, user_id, workspace_id = connection.id, test_user.id, test_workspace.id
    stale_version = connection.sync_state_version
    provider = _provider()
    with patch.object(connection_service, "get_provider", return_value=provider):
        if newer_operation == "sync":
            await connection_service.sync_connection(session, connection_id, workspace_id, user_id)
        else:
            await connection_service.handle_oauth_callback(
                session,
                workspace_id,
                user_id,
                "setup-token",
                provider_name="test",
                reconnect_connection_id=connection_id,
            )
    assert connection.credentials is not None
    newer_credentials = dict(connection.credentials)
    newer_sync_at = connection.last_sync_at
    async with postgres_sessions() as stale_session:
        await connection_service._set_sync_status_if_current(
            stale_session,
            connection_id,
            stale_version,
            "expired",
        )
        await stale_session.commit()

    await session.refresh(connection)
    assert connection.status == "active"
    assert connection.sync_state_version == stale_version + 1
    assert connection.credentials == newer_credentials
    assert connection.last_sync_at == newer_sync_at


async def test_user_action_refresh_commits_metadata_and_status_once(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection_id = connection.id
    provider = _provider()
    provider.get_institution_logo.return_value = "https://example.invalid/bank-logo.png"
    provider.trigger_refresh.return_value = "needs_user_action"
    with (
        patch.object(connection_service, "get_provider", return_value=provider),
        pytest.raises(ProviderUserActionRequired),
    ):
        await connection_service.sync_connection(
            session,
            connection_id,
            test_workspace.id,
            test_user.id,
            trigger_provider_refresh=True,
        )

    await session.refresh(connection)
    assert connection.status == "error"
    assert connection.sync_state_version == 1
    assert connection.credentials == {"token": "old-refreshed"}
    assert connection.logo_url == "https://example.invalid/bank-logo.png"
    assert "last_provider_refresh_at" not in (connection.settings or {})


async def test_fx_fetch_retains_sync_lock_and_failed_import_rolls_back(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
    mock_fx_provider: MagicMock,
) -> None:
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    await session.commit()
    connection = await _connection(session, test_user, test_workspace)
    connection_id, user_id, workspace_id = connection.id, test_user.id, test_workspace.id
    provider = _provider()
    target = date(2025, 6, 15)
    provider.get_accounts.return_value = [
        AccountData(
            external_id="fx-account",
            name="Euro account",
            type="checking",
            balance=Decimal("100"),
            currency="EUR",
        )
    ]
    provider.get_transactions.return_value = [
        TransactionData(
            external_id="fx-purchase",
            description="FX purchase",
            amount=Decimal("12"),
            currency="EUR",
            date=target,
            type="debit",
        )
    ]
    imported = asyncio.Event()
    release = asyncio.Event()

    async def fail_after_conversion(sync_session: AsyncSession, account: Account) -> None:
        # Reaching opening-balance reconciliation means the real FX stamping
        # path has fetched rates and imported the transaction already.
        imported.set()
        await release.wait()
        await sync_session.execute(text("SELECT 1 / 0"))

    async with postgres_sessions() as sync_session, postgres_sessions() as reconnect_session:
        with (
            patch.object(connection_service, "get_provider", return_value=provider),
            _lock_wait_without_limit(reconnect_session) as process,
            patch.object(
                connection_service,
                "sync_opening_balance_for_connected_account",
                side_effect=fail_after_conversion,
            ),
            patch.object(
                mock_fx_provider,
                "fetch_historical",
                new=AsyncMock(return_value={"EUR": Decimal("2")}),
            ) as fetch_rates,
        ):
            sync_task = asyncio.create_task(
                connection_service.sync_connection(
                    sync_session,
                    connection_id,
                    workspace_id,
                    user_id,
                )
            )
            await asyncio.wait_for(imported.wait(), timeout=_HUNG)
            reconnect_task = asyncio.create_task(
                connection_service.handle_oauth_callback(
                    reconnect_session,
                    workspace_id,
                    user_id,
                    "setup-token",
                    provider_name="test",
                    reconnect_connection_id=connection_id,
                )
            )
            try:
                await asyncio.wait_for(_until_queued(session, process, reconnect_task), timeout=_HUNG)
                provider.handle_oauth_callback.assert_not_awaited()
                fetch_rates.assert_awaited_once_with(target)
                async with postgres_sessions() as observer:
                    assert await observer.scalar(select(func.count()).select_from(FxRate)) == 0
            finally:
                release.set()
                with pytest.raises(DBAPIError):
                    await asyncio.wait_for(sync_task, timeout=_HUNG)
                await asyncio.wait_for(reconnect_task, timeout=_HUNG)

    async with postgres_sessions() as observer:
        assert await observer.scalar(select(func.count()).select_from(FxRate)) == 0
        assert await observer.scalar(select(func.count()).select_from(Transaction)) == 0
        assert await observer.scalar(select(func.count()).select_from(Account)) == 1
        latest = await observer.get(BankConnection, connection_id)
        assert latest is not None
        assert latest.status == "active"
        assert latest.credentials == {"token": "new"}
        assert latest.sync_state_version == 2


async def test_standalone_fx_fetch_still_commits_by_default(
    session: AsyncSession, postgres_sessions: async_sessionmaker[AsyncSession], mock_fx_provider: MagicMock
) -> None:
    target = date(2025, 6, 15)
    with patch.object(
        mock_fx_provider,
        "fetch_historical",
        new=AsyncMock(return_value={"EUR": Decimal("2")}),
    ):
        assert await fx_rate_service.sync_rates(session, target) == 1

    async with postgres_sessions() as observer:
        rate = await observer.scalar(select(FxRate).where(FxRate.quote_currency == "EUR"))
        assert rate is not None
        assert rate.rate == Decimal("2")


async def test_oauth_fx_import_keeps_the_connection_and_nothing_it_imported_when_it_fails(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
    mock_fx_provider: MagicMock,
) -> None:
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    await session.commit()
    user_id, workspace_id = test_user.id, test_workspace.id
    provider = _provider()
    target = date(2025, 6, 15)
    provider.handle_oauth_callback.return_value.accounts = [
        AccountData(
            external_id="oauth-fx-account",
            name="Euro account",
            type="checking",
            balance=Decimal("100"),
            currency="EUR",
        )
    ]
    provider.get_transactions.return_value = [
        TransactionData(
            external_id="oauth-fx-purchase",
            description="FX purchase",
            amount=Decimal("12"),
            currency="EUR",
            date=target,
            type="debit",
        )
    ]

    async def fail_after_conversion(import_session: AsyncSession, account: Account) -> None:
        # Exercise real FX conversion before an actual database failure, not
        # a mock of the stamping helper. Imports must not persist cache rows.
        # The connection and its accounts are stored first (#1406), so that a
        # failure here leaves something to retry.
        async with postgres_sessions() as observer:
            assert await observer.scalar(select(func.count()).select_from(FxRate)) == 0
            assert await observer.scalar(select(func.count()).select_from(Transaction)) == 0
        await import_session.execute(text("SELECT 1 / 0"))

    async with postgres_sessions() as import_session:
        with (
            patch.object(connection_service, "get_provider", return_value=provider),
            patch.object(
                connection_service,
                "sync_opening_balance_for_connected_account",
                side_effect=fail_after_conversion,
            ),
            patch.object(
                mock_fx_provider,
                "fetch_historical",
                new=AsyncMock(return_value={"EUR": Decimal("2")}),
            ) as fetch_rates,
        ):
            connection = await connection_service.handle_oauth_callback(
                import_session,
                workspace_id,
                user_id,
                "setup-token",
                provider_name="test",
                sync_assets=False,
            )
            assert connection.status == "error"
            fetch_rates.assert_awaited_once_with(target)

    async with postgres_sessions() as observer:
        for model in (BankConnection, Account):
            assert await observer.scalar(select(func.count()).select_from(model)) == 1
        for model in (Transaction, FxRate):
            assert await observer.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("operation", ["reconnect", "delete"])
async def test_connection_mutation_times_out_without_disturbing_sync(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
    operation: str,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection_id, user_id, workspace_id = connection.id, test_user.id, test_workspace.id
    provider = _provider()
    syncing, release = asyncio.Event(), asyncio.Event()

    async def get_accounts(credentials: dict[str, str]) -> list[AccountData]:
        syncing.set()
        await release.wait()
        return []

    provider.get_accounts.side_effect = get_accounts
    async with postgres_sessions() as sync_session, postgres_sessions() as mutation_session:
        with patch.object(connection_service, "get_provider", return_value=provider):
            sync_task = asyncio.create_task(
                connection_service.sync_connection(
                    sync_session,
                    connection_id,
                    workspace_id,
                    user_id,
                )
            )
            await asyncio.wait_for(syncing.wait(), timeout=_HUNG)
            try:
                # A wrong workspace must not wait on or reveal the locked row.
                assert (
                    await asyncio.wait_for(
                        connection_service.delete_connection(
                            mutation_session,
                            connection_id,
                            uuid.uuid4(),
                        ),
                        timeout=_HUNG,
                    )
                    is False
                )
                await mutation_session.rollback()
                if operation == "reconnect":
                    mutation = connection_service.handle_oauth_callback(
                        mutation_session,
                        workspace_id,
                        user_id,
                        "setup-token",
                        provider_name="test",
                        reconnect_connection_id=connection_id,
                    )
                else:
                    mutation = connection_service.delete_connection(
                        mutation_session,
                        connection_id,
                        workspace_id,
                    )
                with pytest.raises(connection_service.ConnectionSyncInProgressError):
                    await asyncio.wait_for(mutation, timeout=_HUNG)
                provider.handle_oauth_callback.assert_not_awaited()
                assert not sync_task.done()
                # The timeout must roll back PostgreSQL's aborted transaction
                # and must not leak its transaction-local timeout to the pool.
                assert await mutation_session.scalar(text("SHOW lock_timeout")) == "0"
                unchanged = await mutation_session.get_one(BankConnection, connection_id)
                assert unchanged.credentials == {"token": "old"}
                assert unchanged.sync_state_version == 0
                await mutation_session.rollback()
            finally:
                release.set()
                await asyncio.wait_for(sync_task, timeout=_HUNG)

            # The same operation can succeed after the sync releases its lock.
            if operation == "reconnect":
                reconnected = await connection_service.handle_oauth_callback(
                    mutation_session,
                    workspace_id,
                    user_id,
                    "setup-token",
                    provider_name="test",
                    reconnect_connection_id=connection_id,
                )
                assert reconnected.credentials == {"token": "new"}
                assert reconnected.sync_state_version == 2
            else:
                assert (
                    await connection_service.delete_connection(
                        mutation_session,
                        connection_id,
                        workspace_id,
                    )
                    is True
                )
                assert await mutation_session.get(BankConnection, connection_id) is None


async def test_bounded_connection_lock_restores_previous_timeout(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection_id, workspace_id = connection.id, test_workspace.id
    await session.execute(text("SET LOCAL lock_timeout = '3s'"))
    locked = await connection_service._get_connection_for_mutation(
        session,
        connection_id,
        workspace_id,
    )
    assert locked is not None
    assert locked.id == connection_id
    assert await session.scalar(text("SHOW lock_timeout")) == "3s"
    # Restoring the timeout must not release the row lock itself.
    async with postgres_sessions() as other:
        with pytest.raises(connection_service.ConnectionSyncInProgressError):
            await asyncio.wait_for(
                connection_service._get_connection_for_mutation(
                    other,
                    connection_id,
                    workspace_id,
                ),
                timeout=_HUNG,
            )


@pytest.mark.parametrize("keep_accounts", [True, False])
async def test_lock_timeout_inside_a_callers_transaction_keeps_its_writes(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
    keep_accounts: bool,
) -> None:
    """A plugin removal disconnects its banks inside its own transaction. A
    sync holding one of them fails only that disconnect: the caller's earlier
    writes and its transaction survive, so it can decide what to do.
    """
    held = await _connection(session, test_user, test_workspace)
    other = await _connection(session, test_user, test_workspace)
    held_id, other_id, workspace_id = held.id, other.id, test_workspace.id
    async with postgres_sessions() as syncing, postgres_sessions() as remover:
        await connection_service._get_connection_for_mutation(syncing, held_id, workspace_id)
        earlier = await remover.get_one(BankConnection, other_id)
        earlier.institution_name = "Renamed before the disconnect"
        await remover.flush()
        with pytest.raises(connection_service.ConnectionSyncInProgressError):
            await asyncio.wait_for(
                connection_service.delete_connection(
                    remover,
                    held_id,
                    workspace_id,
                    keep_accounts=keep_accounts,
                    commit=False,
                ),
                timeout=_HUNG,
            )
        assert await remover.scalar(text("SHOW lock_timeout")) == "0"
        await remover.commit()
        await syncing.rollback()
    async with postgres_sessions() as reader:
        names = dict((await reader.execute(select(BankConnection.id, BankConnection.institution_name))).tuples().all())
        assert (await reader.get_one(BankConnection, held_id)).status == "active"
    assert names[other_id] == "Renamed before the disconnect"


async def test_delete_waits_for_sync_and_archives_its_new_holdings(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection.settings = {"sync_assets": True}
    await session.commit()
    connection_id, user_id, workspace_id = connection.id, test_user.id, test_workspace.id
    provider = _provider()
    provider.get_holdings.return_value = [
        HoldingData(
            external_id="new-holding",
            name="New holding",
            currency="USD",
            current_value=Decimal("100"),
        )
    ]
    importing, release = asyncio.Event(), asyncio.Event()
    sync_holdings = connection_service._sync_holdings

    async def pause_before_holdings(*args: Any, **kwargs: Any) -> None:
        importing.set()
        await release.wait()
        await sync_holdings(*args, **kwargs)

    async with postgres_sessions() as sync_session, postgres_sessions() as delete_session:
        with (
            patch.object(connection_service, "get_provider", return_value=provider),
            _lock_wait_without_limit(delete_session) as process,
            patch.object(
                connection_service,
                "_sync_holdings",
                side_effect=pause_before_holdings,
            ),
        ):
            sync_task = asyncio.create_task(
                connection_service.sync_connection(
                    sync_session,
                    connection_id,
                    workspace_id,
                    user_id,
                )
            )
            await asyncio.wait_for(importing.wait(), timeout=_HUNG)
            delete_task = asyncio.create_task(
                connection_service.delete_connection(
                    delete_session,
                    connection_id,
                    workspace_id,
                )
            )
            try:
                await asyncio.wait_for(_until_queued(session, process, delete_task), timeout=_HUNG)
            finally:
                release.set()
                await asyncio.wait_for(sync_task, timeout=_HUNG)
                assert await asyncio.wait_for(delete_task, timeout=_HUNG) is True

    async with postgres_sessions() as observer:
        assert await observer.get(BankConnection, connection_id) is None
        holding = await observer.scalar(select(Asset).where(Asset.external_id == "new-holding"))
        assert holding is not None
        assert holding.is_archived
        assert holding.connection_id is None


async def test_bounded_connection_lock_does_not_mask_other_database_errors(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
) -> None:
    async def fail_read(*args: Any, **kwargs: Any) -> None:
        await session.execute(text("SELECT 1 / 0"))

    with (
        patch.object(connection_service, "get_connection", side_effect=fail_read),
        pytest.raises(DBAPIError) as failure,
    ):
        await connection_service._get_connection_for_mutation(
            session,
            uuid.uuid4(),
            test_workspace.id,
        )
    assert getattr(failure.value.orig, "sqlstate", None) == "22012"


@pytest.mark.parametrize("investment_phase", ["holdings", "trades"])
async def test_investment_lock_contention_retains_connection_lock_until_status_commit(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
    investment_phase: str,
) -> None:
    from contextlib import nullcontext

    from fastapi import HTTPException

    from app.providers.base import InvestmentActivity

    connection = await _connection(session, test_user, test_workspace)
    connection.settings = {"sync_assets": True}
    other = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="test",
        external_id="other-connection",
        institution_name="Other Bank",
        credentials={"token": "other"},
        settings={"sync_assets": False},
        status="active",
    )
    session.add(other)
    await session.commit()
    connection_id, other_id = connection.id, other.id
    workspace_id, user_id = test_workspace.id, test_user.id
    provider = _provider()
    no_holdings: list[HoldingData] = []
    provider.get_holdings.return_value = no_holdings
    provider.get_investment_activity.return_value = InvestmentActivity(trades=[])
    first_stamping, release_status, second_reading = asyncio.Event(), asyncio.Event(), asyncio.Event()
    status_update = connection_service._set_sync_status_if_current
    reads = 0

    async def get_accounts(credentials: dict[str, str]) -> list[AccountData]:
        nonlocal reads
        reads += 1
        if reads > 1:
            second_reading.set()
        return []

    provider.get_accounts.side_effect = get_accounts
    async with postgres_sessions() as blocker, postgres_sessions() as first, postgres_sessions() as second:
        await blocker.scalar(select(BankConnection).where(BankConnection.id == other_id).with_for_update())

        async def pause_first_status(sync_session: AsyncSession, *args: Any, **kwargs: Any) -> None:
            if sync_session is first:
                first_stamping.set()
                await release_status.wait()
            await status_update(sync_session, *args, **kwargs)

        holdings_patch = (
            patch.object(connection_service, "_sync_holdings", new=AsyncMock(return_value=True))
            if investment_phase == "trades"
            else nullcontext()
        )
        with (
            patch.object(connection_service, "get_provider", return_value=provider),
            patch.object(connection_service, "_set_sync_status_if_current", side_effect=pause_first_status),
            holdings_patch,
        ):
            first_task = asyncio.create_task(
                connection_service.sync_connection(
                    first,
                    connection_id,
                    workspace_id,
                    user_id,
                )
            )
            second_task = None
            second_started_early = False
            try:
                await asyncio.wait_for(first_stamping.wait(), timeout=_HUNG)
                second_task = asyncio.create_task(
                    connection_service.sync_connection(
                        second,
                        connection_id,
                        workspace_id,
                        user_id,
                    )
                )
                try:
                    await asyncio.wait_for(second_reading.wait(), timeout=0.1)
                    second_started_early = True
                except TimeoutError:
                    pass
            finally:
                await blocker.rollback()
                release_status.set()
                tasks = [first_task] + ([second_task] if second_task is not None else [])
                results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=_HUNG)

    assert isinstance(results[0], HTTPException)
    assert results[0].status_code == 409
    assert isinstance(results[0].detail, dict)
    assert results[0].detail["code"] == "investment_busy"
    assert not second_started_early
    assert len(results) == 2
    assert not isinstance(results[1], BaseException)
    await session.refresh(connection)
    assert connection.status == "active"
    assert connection.sync_state_version == 2


@pytest.mark.parametrize("operation", ["sync", "oauth", "promotion"])
async def test_parallel_imports_with_opposite_fx_dates_both_complete(
    session: AsyncSession,
    postgres_sessions: async_sessionmaker[AsyncSession],
    test_user: User,
    test_workspace: Workspace,
    operation: str,
    mock_fx_provider: MagicMock,
) -> None:
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    await session.commit()
    user_id, workspace_id = test_user.id, test_workspace.id
    connection_ids = []
    if operation != "oauth":
        for token in ("first", "second"):
            connection = await _connection(session, test_user, test_workspace)
            connection.credentials = {"token": token}
            await session.commit()
            connection_ids.append(connection.id)
    dates = [date(2025, 6, 15), date(2025, 6, 16)]
    provider = _provider()
    provider.refresh_credentials.side_effect = lambda credentials: credentials

    def accounts(credentials: dict[str, str]) -> list[AccountData]:
        return [
            AccountData(
                external_id=credentials["token"],
                name="Euro account",
                type="checking",
                balance=Decimal("100"),
                currency="EUR",
            )
        ]

    provider.get_accounts.side_effect = accounts
    provider.handle_oauth_callback.side_effect = lambda code: ConnectionData(
        external_id=code,
        institution_name="Test Bank",
        credentials={"token": code},
        accounts=accounts({"token": code}),
    )

    def transactions(
        credentials: dict[str, str], account_id: str, since: date | None, **kwargs: object
    ) -> list[TransactionData]:
        ordered = dates if credentials["token"] == "first" else list(reversed(dates))
        return [
            TransactionData(
                external_id=f"{account_id}-{target}",
                description="FX purchase",
                amount=Decimal("12"),
                currency="EUR",
                date=target,
                type="debit",
            )
            for target in ordered
        ]

    provider.get_transactions.side_effect = transactions
    if operation == "promotion":
        for connection_id, token in zip(connection_ids, ("first", "second"), strict=True):
            account = Account(
                id=uuid.uuid4(),
                user_id=user_id,
                workspace_id=workspace_id,
                connection_id=connection_id,
                external_id=token,
                name="Euro account",
                type="checking",
                balance=Decimal("100"),
                currency="EUR",
            )
            session.add(account)
            await session.flush()
            for target in dates:
                session.add(
                    Transaction(
                        user_id=user_id,
                        account_id=account.id,
                        workspace_id=workspace_id,
                        external_id=f"{token}-{target}",
                        description="FX purchase",
                        amount=Decimal("12"),
                        currency="EUR",
                        date=target,
                        type="debit",
                        source="sync",
                        status="pending",
                    )
                )
        await session.commit()
    first_stamps = set()
    both_started = asyncio.Event()
    stamp = connection_service._stamp_synced_primary_amount

    async def pause_after_first(
        import_session: AsyncSession, owner: uuid.UUID, transaction: Transaction, *args: Any, **kwargs: Any
    ) -> None:
        await stamp(import_session, owner, transaction, *args, **kwargs)
        if transaction.account_id not in first_stamps:
            first_stamps.add(transaction.account_id)
            if len(first_stamps) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=_HUNG)

    async with postgres_sessions() as first, postgres_sessions() as second:
        with (
            patch.object(connection_service, "get_provider", return_value=provider),
            patch.object(
                connection_service,
                "_stamp_synced_primary_amount",
                side_effect=pause_after_first,
            ),
            patch.object(
                mock_fx_provider,
                "fetch_historical",
                new=AsyncMock(
                    side_effect=[
                        {"EUR": Decimal("2"), "BRL": Decimal("5")},
                        {"BRL": Decimal("5"), "EUR": Decimal("2")},
                        {"EUR": Decimal("2"), "BRL": Decimal("5")},
                        {"BRL": Decimal("5"), "EUR": Decimal("2")},
                    ]
                ),
            ) as fetch_rates,
        ):
            if operation != "oauth":
                imports = [
                    connection_service.sync_connection(
                        import_session,
                        connection_id,
                        workspace_id,
                        user_id,
                    )
                    for import_session, connection_id in zip((first, second), connection_ids, strict=True)
                ]
            else:
                imports = [
                    connection_service.handle_oauth_callback(
                        import_session,
                        workspace_id,
                        user_id,
                        token,
                        provider_name="test",
                        sync_assets=False,
                    )
                    for import_session, token in zip((first, second), ("first", "second"), strict=True)
                ]
            results = await asyncio.wait_for(
                asyncio.gather(*imports, return_exceptions=True),
                timeout=_HUNG,
            )
            assert fetch_rates.await_count == 2
    assert not [result for result in results if isinstance(result, BaseException)], results
    async with postgres_sessions() as observer:
        transactions = (
            await observer.scalars(
                select(Transaction).where(
                    Transaction.source == "sync",
                )
            )
        ).all()
        assert len(transactions) == 4
        assert all(tx.amount_primary == Decimal("6") for tx in transactions)
        assert all(tx.fx_rate_used == Decimal("0.5") for tx in transactions)
        assert set((await observer.scalars(select(FxRate.date))).all()) == set(dates)


async def test_two_imports_storing_one_day_lock_its_currencies_in_the_same_order(
    session: AsyncSession, postgres_sessions: async_sessionmaker[AsyncSession]
) -> None:
    target = date(2025, 6, 15)
    listed = {"BRL": Decimal("5"), "EUR": Decimal("2")}
    responses = [(listed, "test"), (dict(reversed(listed.items())), "test")]
    first_stored = [asyncio.Event(), asyncio.Event()]

    async def store(own: int) -> None:
        async with postgres_sessions() as importing:
            execute = importing.execute

            async def pause_after_first(*args: Any, **kwargs: Any) -> Any:
                result = await execute(*args, **kwargs)
                if not first_stored[own].is_set():
                    first_stored[own].set()
                    # A writer held back by the other's row never gets here.
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(first_stored[1 - own].wait(), timeout=0.5)
                return result

            with (
                patch.object(importing, "execute", side_effect=pause_after_first),
                fx_rate_service.rates_in_callers_transaction(),
            ):
                assert await fx_rate_service.sync_rates(importing, target) == 2
            await importing.commit()

    with patch.object(fx_rate_service, "_held_or_fetched", new=AsyncMock(side_effect=responses)):
        results = await asyncio.wait_for(asyncio.gather(store(0), store(1), return_exceptions=True), timeout=_HUNG)

    assert results == [None, None]
