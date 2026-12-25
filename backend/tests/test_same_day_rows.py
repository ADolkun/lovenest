"""Rows of one day are read in the order they were written; their random ids decide nothing."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import product
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.bank_connection import BankConnection
from app.providers.benchmark import BenchmarkHistoryPoint
from app.services import asset_service, connection_service, price_history_service, unrecorded_units
from app.services.portfolio_performance_service import get_portfolio_performance
from app.tasks import asset_tasks

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.models.workspace import Workspace

LOW = uuid.UUID(int=1)
HIGH = uuid.UUID(int=2**128 - 1)
ID_ORDERS = [pytest.param((LOW, HIGH), id="first-low-id"), pytest.param((HIGH, LOW), id="first-high-id")]


class _FlatBenchmark:
    def __init__(self, start: date, end: date) -> None:
        self.points = [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]

    async def history(self, *_args: object) -> list[BenchmarkHistoryPoint]:
        return self.points


def _asset(user: User, workspace: Workspace, **fields: Any) -> Asset:
    return Asset(
        **{
            "id": uuid.uuid4(),
            "user_id": user.id,
            "workspace_id": workspace.id,
            "name": "Holding",
            "type": "investment",
            "currency": "BRL",
            "valuation_method": "manual",
            **fields,
        }
    )


def _value(asset: Asset, day: date, amount: str, *, written: int = 0, **fields: Any) -> AssetValue:
    return AssetValue(
        **{
            "id": uuid.uuid4(),
            "asset_id": asset.id,
            "workspace_id": asset.workspace_id,
            "amount": Decimal(amount),
            "date": day,
            "source": "sync",
            "recorded_at": datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=written),
            **fields,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ids", "hand_first", "hand_amount"), list(product([(LOW, HIGH), (HIGH, LOW)], [False, True], ["2040", "2000"]))
)
async def test_a_hand_value_beside_a_synced_one_keeps_the_unit_count(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    ids: tuple[uuid.UUID, uuid.UUID],
    hand_first: bool,
    hand_amount: str,
) -> None:
    end = app_today()
    start = end - timedelta(days=30)
    asset = _asset(test_user, test_workspace, source="pluggy", purchase_date=start, purchase_price=Decimal(1000))
    session.add(asset)
    await session.flush()
    day = start + timedelta(days=20)
    synced_id, hand_id = ids
    session.add_all(
        [
            _value(asset, start, "1000", price=Decimal(100)),
            _value(asset, start + timedelta(days=10), "1020", price=Decimal(102)),
            _value(asset, day, "2040", price=Decimal(102), id=synced_id, written=1),
            _value(asset, day, hand_amount, source="manual", id=hand_id, written=0 if hand_first else 2),
            _value(asset, end, "2100", price=Decimal(105)),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^FLAT",
        "3m",
        end_date=end,
        provider=_FlatBenchmark(start, end),  # type: ignore[arg-type]
    )

    assert result.portfolio_return == pytest.approx(5.0, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", ID_ORDERS)
async def test_the_close_of_a_day_is_the_price_written_last(
    session: AsyncSession, test_user: User, test_workspace: Workspace, ids: tuple[uuid.UUID, uuid.UUID]
) -> None:
    day = app_today() - timedelta(days=5)
    asset = _asset(test_user, test_workspace)
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            _value(asset, day, "100", price=Decimal(10), id=ids[0], written=1),
            _value(asset, day, "110", price=Decimal(11), id=ids[1], written=2, source="manual"),
        ]
    )
    await session.commit()
    row = AssetTransaction(id=uuid.uuid4(), asset_id=asset.id, date=day, kind="move_in", quantity=Decimal(1))

    found = await unrecorded_units.closes(session, [asset], [row])

    assert found == {row.id: Decimal(11)}


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", ID_ORDERS)
@pytest.mark.parametrize("gaps_only", [False, True])
async def test_price_history_reads_a_day_in_the_order_written(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    ids: tuple[uuid.UUID, uuid.UUID],
    gaps_only: bool,
) -> None:
    day = app_today() - timedelta(days=40)
    asset = _asset(test_user, test_workspace, source="pluggy", purchase_date=day)
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            _value(asset, day, "90", id=ids[0], written=1),
            _value(asset, day, "100", id=ids[1], written=2, source="manual"),
        ]
    )
    await session.commit()

    points, _ledgers, _rows = await price_history_service._load(  # noqa: SLF001 -- the order it reads rows in
        session, [asset], gaps_only=gaps_only
    )

    assert [point.amount for point in points[asset.id]] == [Decimal(90), Decimal(100)]


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", ID_ORDERS)
async def test_a_growth_rule_grows_from_the_value_written_last(
    session: AsyncSession, test_user: User, test_workspace: Workspace, ids: tuple[uuid.UUID, uuid.UUID]
) -> None:
    today = app_today()
    asset = _asset(
        test_user,
        test_workspace,
        valuation_method="growth_rule",
        growth_type="absolute",
        growth_rate=Decimal(1),
        growth_frequency="daily",
    )
    session.add(asset)
    await session.flush()
    yesterday = today - timedelta(days=1)
    session.add_all(
        [
            _value(asset, yesterday, "100", id=ids[0], written=1, source="manual"),
            _value(asset, yesterday, "200", id=ids[1], written=2, source="manual"),
        ]
    )
    await session.commit()

    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        yield session

    utc = AsyncMock(return_value=ZoneInfo("UTC"))
    with (
        patch.object(asset_tasks, "_make_session_maker", return_value=(AsyncMock(), _session)),
        patch.object(asset_tasks, "get_timezone", new=utc),
        patch.object(asset_tasks, "get_workspace_timezone", new=utc),
        patch.object(asset_tasks, "today_in", return_value=today),
    ):
        await asset_tasks._apply_growth_rules()  # noqa: SLF001 -- the task without Celery

    grown = await session.scalar(
        select(AssetValue.amount).where(AssetValue.asset_id == asset.id, AssetValue.source == "rule")
    )
    assert grown == Decimal(201)


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", ID_ORDERS)
async def test_a_stored_holding_is_counted_at_the_value_written_last(
    session: AsyncSession, test_user: User, test_workspace: Workspace, ids: tuple[uuid.UUID, uuid.UUID]
) -> None:
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item",
        institution_name="Broker",
        credentials={},
    )
    session.add(connection)
    asset = _asset(test_user, test_workspace, source="pluggy", connection_id=connection.id, external_id="holding")
    session.add(asset)
    await session.flush()
    day = app_today()
    session.add_all(
        [
            _value(asset, day, "90", id=ids[0], written=1),
            _value(asset, day, "100", id=ids[1], written=2, source="manual"),
        ]
    )
    await session.commit()

    [counted] = await connection_service._counted_holdings(session, connection, None)  # noqa: SLF001 -- the stored path

    assert counted.value == Decimal(100)


@pytest.mark.asyncio
@pytest.mark.parametrize("later_written_first", [False, True])
async def test_the_value_trend_prices_a_day_by_its_last_trade(
    session: AsyncSession, test_user: User, test_workspace: Workspace, later_written_first: bool
) -> None:
    day = app_today() - timedelta(days=10)
    asset = _asset(test_user, test_workspace, valuation_method="market_price", ticker="ABC", units=Decimal(2))
    session.add(asset)
    await session.flush()
    trades = [
        AssetTransaction(
            id=uuid.uuid4(),
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            date=day,
            kind="buy",
            quantity=Decimal(1),
            price=Decimal(price),
            source="manual",
            created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=order),
        )
        for order, price in enumerate((10, 20))
    ]
    for trade in trades[::-1] if later_written_first else trades:
        session.add(trade)
        await session.flush()
    await session.commit()

    trend = await asset_service.get_asset_value_trend(session, asset.id, test_workspace.id)

    assert trend == [{"date": day.isoformat(), "amount": 40.0}]
