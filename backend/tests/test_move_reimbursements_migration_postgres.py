"""Migration 194 on real PostgreSQL: reimbursement links move to upstream's table and back."""

import importlib.util
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import cast

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Row, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.models.account import Account
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, _VERSIONS / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


create_links = _load("116_transaction_reimbursements")
move_links = _load("194_move_reimbursements")

OLD = "transaction_reimbursements"
NEW = "reimbursement_allocations"
_READ_OLD = text(
    "SELECT id, workspace_id, reimbursement_id, expense_id, amount, created_at"
    " FROM transaction_reimbursements ORDER BY id"
)
_READ_NEW = text(
    "SELECT id, workspace_id, counterpart_id, anchor_id, amount, created_at FROM reimbursement_allocations ORDER BY id"
)


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions: async_sessionmaker[AsyncSession]) -> None:
    """The reused user fixture starts in a fresh per-test PostgreSQL schema."""


def _schema(session: AsyncSession) -> str:
    return cast("AsyncEngine", session.bind).get_execution_options()["schema_translate_map"][None]


async def _run(session: AsyncSession, migration: ModuleType, step: str) -> None:
    conn = await session.connection()
    # The migrations' raw SQL bypasses schema_translate_map.
    await conn.execute(text(f'SET LOCAL search_path TO "{_schema(session)}"'))

    def run(sync_conn: Connection) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            getattr(migration, step)()

    await conn.run_sync(run)


async def _tables(session: AsyncSession) -> set[str]:
    conn = await session.connection()
    schema = _schema(session)
    return set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names(schema=schema)))


async def _shape(session: AsyncSession) -> str:
    """Return the old table's columns, keys, checks and indexes, to compare before and after."""
    conn = await session.connection()
    schema = _schema(session)

    def describe(sync_conn: Connection) -> str:
        reader = inspect(sync_conn)
        parts = [
            reader.get_columns(OLD, schema=schema),
            [reader.get_pk_constraint(OLD, schema=schema)],
            reader.get_foreign_keys(OLD, schema=schema),
            reader.get_unique_constraints(OLD, schema=schema),
            reader.get_check_constraints(OLD, schema=schema),
            reader.get_indexes(OLD, schema=schema),
        ]
        return "\n".join(str(sorted(part, key=str)) for part in parts)

    return await conn.run_sync(describe)


async def _rows(session: AsyncSession, table: str) -> list[Row[tuple[object, ...]]]:
    """Read either table in the old table's column order."""
    return list((await session.execute(_READ_OLD if table == OLD else _READ_NEW)).all())


async def _transaction(
    session: AsyncSession, account: Account, kind: str, amount: str, currency: str = "USD"
) -> uuid.UUID:
    tx = Transaction(
        user_id=account.user_id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        description="Row",
        amount=Decimal(amount),
        currency=currency,
        date=date(2026, 3, 4),
        effective_date=date(2026, 3, 4),
        type=kind,
        source="manual",
        status="posted",
    )
    session.add(tx)
    await session.flush()
    return tx.id


@pytest_asyncio.fixture
async def account(session: AsyncSession, test_user: User, test_workspace: Workspace) -> Account:
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=0,
        currency="USD",
    )
    session.add(account)
    await session.flush()
    return account


async def _link(session: AsyncSession, account: Account, credit: uuid.UUID, debit: uuid.UUID, amount: str) -> None:
    await session.execute(
        text(
            "INSERT INTO transaction_reimbursements"
            " (id, workspace_id, reimbursement_id, expense_id, amount, created_at)"
            " VALUES (:id, :workspace, :credit, :debit, :amount, :created)"
        ),
        {
            "id": uuid.uuid4(),
            "workspace": account.workspace_id,
            "credit": credit,
            "debit": debit,
            "amount": Decimal(amount),
            "created": datetime(2026, 3, 5, 6, 7, 8, 912345, tzinfo=UTC),
        },
    )


async def _links(session: AsyncSession, account: Account) -> None:
    """Create the old table with one credit repaying two debits and one debit repaid by two credits."""
    await _run(session, create_links, "upgrade")
    one_credit = await _transaction(session, account, "credit", "90.00")
    for amount in ("60.00", "30.00"):
        await _link(session, account, one_credit, await _transaction(session, account, "debit", amount), amount)
    one_debit = await _transaction(session, account, "debit", "100.00")
    for amount in ("70.00", "30.00"):
        await _link(session, account, await _transaction(session, account, "credit", amount), one_debit, amount)


@pytest.mark.asyncio
async def test_every_link_moves_and_comes_back(session: AsyncSession, account: Account) -> None:
    await _links(session, account)
    before = await _rows(session, OLD)
    shape = await _shape(session)

    for _ in range(2):
        await _run(session, move_links, "upgrade")
        assert OLD not in await _tables(session)
        assert await _rows(session, NEW) == before

        await _run(session, move_links, "downgrade")
        assert await _rows(session, OLD) == before
        assert await _rows(session, NEW) == []
        assert await _shape(session) == shape


@pytest.mark.asyncio
async def test_a_link_already_in_the_new_table_stops_the_upgrade(session: AsyncSession, account: Account) -> None:
    await _links(session, account)
    before = await _rows(session, OLD)
    taken = before[0]
    session.add(
        ReimbursementAllocation(
            workspace_id=account.workspace_id,
            anchor_id=taken.expense_id,
            counterpart_id=taken.reimbursement_id,
            amount=Decimal("1.00"),
        )
    )
    await session.flush()

    attempt = await (await session.connection()).begin_nested()
    with pytest.raises(IntegrityError, match="uq_reimbursement_allocation_pair"):
        await _run(session, move_links, "upgrade")
    await attempt.rollback()

    assert await _rows(session, OLD) == before
    assert len(await _rows(session, NEW)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("anchor", "counterparts"),
    [
        pytest.param(("credit", "50.00", "USD"), [("debit", "50.00", "USD", "20.00")], id="anchored on a credit"),
        pytest.param(("debit", "50.00", "USD"), [("credit", "50.00", "EUR", "20.00")], id="two currencies"),
        pytest.param(
            ("debit", "50.00", "USD"),
            [("credit", "40.00", "USD", "40.00"), ("credit", "40.00", "USD", "10.01")],
            id="repaid by more than the expense",
        ),
    ],
)
async def test_downgrade_refuses_a_link_the_old_table_would_misstate(
    session: AsyncSession,
    account: Account,
    anchor: tuple[str, str, str],
    counterparts: list[tuple[str, str, str, str]],
) -> None:
    await _run(session, create_links, "upgrade")
    await _run(session, move_links, "upgrade")
    anchor_id = await _transaction(session, account, *anchor)
    links = []
    for kind, amount, currency, allocated in counterparts:
        links.append(
            ReimbursementAllocation(
                workspace_id=account.workspace_id,
                anchor_id=anchor_id,
                counterpart_id=await _transaction(session, account, kind, amount, currency),
                amount=Decimal(allocated),
            )
        )
    session.add_all(links)
    await session.flush()

    with pytest.raises(RuntimeError, match="unlink them first") as refused:
        await _run(session, move_links, "downgrade")

    assert all(str(link.id) in str(refused.value) for link in links)
    assert OLD not in await _tables(session)
    assert len(await _rows(session, NEW)) == len(links)
