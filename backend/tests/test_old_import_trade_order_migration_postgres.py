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
from app.models.investment_evidence import InvestmentEvent, InvestmentLeg, InvestmentObservation
from app.models.workspace import Workspace
from app.services.asset_transaction_service import _recompute
from tests.test_move_reimbursements_migration_postgres import _load, _run

pytestmark = pytest.mark.asyncio

keep_order = _load("195_old_import_trade_order")

IMPORTED = datetime(2026, 8, 30, 9, 15, tzinfo=UTC)
# One file: 10 held at 5, then on one day all sold at 10 before 10 are bought at 8.
FILE = (("buy", "5", 1), ("sell", "10", 2), ("buy", "8", 2))


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions: async_sessionmaker[AsyncSession]) -> None:
    """The reused user fixture starts in a fresh per-test PostgreSQL schema."""


async def _holding(session: AsyncSession, workspace: Workspace, source: str) -> list[AssetTransaction]:
    asset = Asset(
        user_id=workspace.created_by_user_id,
        workspace_id=workspace.id,
        name="Synthetic",
        type="crypto",
        currency="USD",
        valuation_method="market_price",
    )
    session.add(asset)
    await session.flush()
    rows = []
    for kind, price, day in FILE:
        row = AssetTransaction(
            asset_id=asset.id,
            workspace_id=workspace.id,
            kind=kind,
            quantity=Decimal(10),
            price=Decimal(price),
            date=date(2024, 12, day),
            source=source,
            created_at=IMPORTED,
        )
        session.add(row)
        await session.flush()
        rows.append(row)
    return rows


async def _upgrade(session: AsyncSession, rows: list[AssetTransaction]) -> None:
    await _run(session, keep_order, "upgrade")
    for row in rows:
        await session.refresh(row)


def _gains(rows: list[AssetTransaction]) -> set[Any]:
    return {_recompute(list(order))["realized_gain"] for order in permutations(rows)}


async def test_a_sale_listed_before_a_buy_of_its_day_stays_before_it(
    session: AsyncSession, test_workspace: Workspace
) -> None:
    rows = await _holding(session, test_workspace, "import")
    assert _gains(rows) == {35}
    await _upgrade(session, rows)
    assert _gains(rows) == {50}
    times = [row.created_at for row in rows]
    await _upgrade(session, rows)
    assert [row.created_at for row in rows] == times


@pytest.mark.parametrize("kept", ["entered by hand", "imported evidence", "a holding with transfers"])
async def test_other_rows_keep_their_time(session: AsyncSession, test_workspace: Workspace, kept: str) -> None:
    rows = await _holding(session, test_workspace, "manual" if kept == "entered by hand" else "import")
    if kept == "imported evidence":
        observation = InvestmentObservation(
            workspace_id=test_workspace.id, identity_key="a", fingerprint="a", payload={}
        )
        event = InvestmentEvent(workspace_id=test_workspace.id, event_key="a")
        session.add_all([observation, event])
        await session.flush()
        session.add_all(
            InvestmentLeg(
                workspace_id=test_workspace.id,
                event_id=event.id,
                observation_id=observation.id,
                source_leg_key=str(number),
                asset_transaction_id=row.id,
                payload={},
            )
            for number, row in enumerate(rows)
        )
    elif kept == "a holding with transfers":
        session.add(
            AssetTransaction(
                asset_id=rows[0].asset_id,
                workspace_id=test_workspace.id,
                kind="move_out",
                quantity=Decimal(1),
                date=date(2025, 1, 1),
                source="manual",
                movement={},
            )
        )
    await session.flush()
    await _upgrade(session, rows)
    assert [row.created_at for row in rows] == [IMPORTED] * len(rows)
