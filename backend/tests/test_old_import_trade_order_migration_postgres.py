"""Migration 195 on real PostgreSQL: old order imports keep the order their rows replay in."""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import permutations
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.import_log import ImportLog
from app.models.investment_evidence import InvestmentEvent, InvestmentLeg, InvestmentObservation
from app.models.workspace import Workspace
from app.services.asset_transaction_service import _recompute
from tests.test_move_reimbursements_migration_postgres import _load, _run

pytestmark = pytest.mark.asyncio

keep_order = _load("195_old_import_trade_order")

IMPORTED = datetime(2026, 8, 30, 9, 15, tzinfo=UTC)
# One file: 10 held at 5, then on one day all sold at 10 before 10 are bought at 8, with another holding in between
# that is bought before it is sold.
FILE = (
    ("first", "buy", "5", 1),
    ("second", "buy", "3", 2),
    ("first", "sell", "10", 2),
    ("second", "sell", "4", 2),
    ("first", "buy", "8", 2),
)


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions: async_sessionmaker[AsyncSession]) -> None:
    """The reused user fixture starts in a fresh per-test PostgreSQL schema."""


async def _import(session: AsyncSession, workspace: Workspace, entity: str = "asset_orders") -> list[AssetTransaction]:
    log = ImportLog(
        user_id=workspace.created_by_user_id,
        workspace_id=workspace.id,
        entity=entity,
        filename="orders.csv",
        format="csv",
        transaction_count=len(FILE),
    )
    holdings = {
        name: Asset(
            user_id=workspace.created_by_user_id,
            workspace_id=workspace.id,
            name=name,
            type="crypto",
            currency="USD",
            valuation_method="market_price",
        )
        for name in ("first", "second")
    }
    session.add_all([log, *holdings.values()])
    await session.flush()
    rows = []
    for name, kind, price, day in FILE:
        row = AssetTransaction(
            asset_id=holdings[name].id,
            workspace_id=workspace.id,
            import_id=log.id,
            kind=kind,
            quantity=Decimal(10),
            price=Decimal(price),
            date=date(2024, 12, day),
            source="import",
            created_at=IMPORTED,
        )
        session.add(row)
        await session.flush()
        rows.append(row)
    return rows


async def _upgrade(session: AsyncSession, rows: list[AssetTransaction]) -> list[int]:
    """Run the migration and give the microseconds each row has moved."""
    await _run(session, keep_order, "upgrade")
    for row in rows:
        await session.refresh(row)
    return [(row.created_at - IMPORTED).microseconds for row in rows]


def _gains(rows: list[AssetTransaction], holding: int = 0) -> set[Any]:
    own = [row for row in rows if row.asset_id == rows[holding].asset_id]
    return {_recompute(list(order))["realized_gain"] for order in permutations(own)}


async def test_old_order_imports_replay_in_the_order_of_their_file(
    session: AsyncSession, test_workspace: Workspace
) -> None:
    rows = await _import(session, test_workspace)
    assert _gains(rows) == {35}
    assert await _upgrade(session, rows) == [0, 1, 2, 3, 4]
    assert (_gains(rows), _gains(rows, holding=1)) == ({50}, {10})
    assert await _upgrade(session, rows) == [0, 1, 2, 3, 4]


async def test_imported_evidence_keeps_the_time_of_the_trade(session: AsyncSession, test_workspace: Workspace) -> None:
    rows = await _import(session, test_workspace, "asset_evidence")
    assert await _upgrade(session, rows) == [0] * len(FILE)


async def test_a_holding_with_a_linked_sale_keeps_its_times(session: AsyncSession, test_workspace: Workspace) -> None:
    rows = await _import(session, test_workspace)
    observation = InvestmentObservation(workspace_id=test_workspace.id, identity_key="a", fingerprint="a", payload={})
    event = InvestmentEvent(workspace_id=test_workspace.id, event_key="a")
    session.add_all([observation, event])
    await session.flush()
    session.add(
        InvestmentLeg(
            workspace_id=test_workspace.id,
            event_id=event.id,
            observation_id=observation.id,
            source_leg_key="a",
            asset_transaction_id=rows[3].id,
            payload={},
        )
    )
    await session.flush()
    assert await _upgrade(session, rows) == [0, 0, 2, 0, 4]
    assert (_gains(rows), _gains(rows, holding=1)) == ({50}, {10})


@pytest.mark.parametrize("kind", ["move_in", "move_out", "fee"])
async def test_a_holding_with_transfers_keeps_its_times(
    session: AsyncSession, test_workspace: Workspace, kind: str
) -> None:
    rows = await _import(session, test_workspace)
    session.add(
        AssetTransaction(
            asset_id=rows[0].asset_id,
            workspace_id=test_workspace.id,
            kind=kind,
            quantity=Decimal(1),
            date=date(2025, 1, 1),
            movement={},
        )
    )
    await session.flush()
    assert await _upgrade(session, rows) == [0, 1, 0, 3, 0]
