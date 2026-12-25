"""What upstream rebuilds from trades, on a ledger holding movements and unpriced trades."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from app.models.asset_transaction import AssetTransaction
from app.services import price_history_service
from tests.test_portfolio_performance_edge_cases import close, day, portfolio_return, stock, trade
from tests.test_price_history_backfill import AAPL, AAPL_FIRST_VALUE_CLOSE, FIRST_VALUE, FakeHistory, _market_holding

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.asset import Asset
    from app.models.user import User
    from app.models.workspace import Workspace


def _unpriced(asset: Asset, kind: str, when: date, quantity: str) -> AssetTransaction:
    return AssetTransaction(
        asset_id=asset.id,
        workspace_id=asset.workspace_id,
        kind=kind,
        quantity=Decimal(quantity),
        price=None,
        fee=Decimal(0),
        date=when,
    )


@pytest.mark.asyncio
async def test_units_moved_between_own_holdings_are_neither_bought_nor_sold(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
) -> None:
    source = await stock(session, test_user, test_workspace, "OUT")
    target = await stock(session, test_user, test_workspace, "IN")
    session.add_all(
        [
            trade(source, "buy", day(0), "10", "10"),
            _unpriced(source, "move_out", day(5), "4"),
            _unpriced(target, "move_in", day(5), "4"),
            # A sale of moved units is measured against what the holding held.
            trade(target, "sell", day(8), "2", "10"),
            *(
                close(holding, when, price)
                for holding in (source, target)
                for when, price in ((day(0), "10"), (day(10), "11"))
            ),
        ]
    )

    assert await portfolio_return(session, test_user, test_workspace) == pytest.approx(10.0, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["buy", "sell", "fee"])
async def test_a_row_without_a_price_does_not_break_the_performance_page(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    kind: str,
) -> None:
    holding = await stock(session, test_user, test_workspace, "SYN")
    session.add_all(
        [
            trade(holding, "buy", day(0), "10", "10"),
            _unpriced(holding, kind, day(5), "2"),
            close(holding, day(0), "10"),
            close(holding, day(10), "11"),
        ]
    )

    assert await portfolio_return(session, test_user, test_workspace) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "held"),
    [
        ([("move_out", date(2026, 3, 2), "4")], Decimal(6)),
        ([("fee", date(2026, 3, 2), "1")], Decimal(9)),
        ([("move_in", date(2026, 3, 2), "4")], Decimal(14)),
    ],
    ids=["moved-out", "fee-units", "moved-in"],
)
async def test_filled_history_counts_the_units_a_movement_left(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    rows: list[tuple[str, date, str]],
    held: Decimal,
) -> None:
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    session.add_all([_unpriced(asset, kind, when, quantity) for kind, when, quantity in rows])
    asset.units = held
    await session.commit()

    _, ledgers, _ = await price_history_service._load(session, [asset])  # noqa: SLF001 -- the replay a fill writes from
    trades, splits = ledgers[asset.id]
    shares = price_history_service.Shares(trades, splits)

    assert shares.on(date(2026, 2, 2)) == Decimal(10)
    assert shares.on(FIRST_VALUE) == held
    plan = price_history_service.plan_fill(
        price_history_service.Gap(
            date(2026, 1, 5),
            date(2026, 5, 31),
            price_history_service.StoredPoint(
                FIRST_VALUE, held * AAPL_FIRST_VALUE_CLOSE, AAPL_FIRST_VALUE_CLOSE, "sync"
            ),
            date(2026, 5, 31),
        ),
        await FakeHistory({"AAPL": ("USD", AAPL)}).get_daily_closes("AAPL", date(2025, 12, 29), FIRST_VALUE),
        "USD",
        shares,
        trades,
        set(),
        reference_value_is_read=False,
    )
    assert plan.status == "filled"
    assert {day_: amount for day_, amount, _ in plan.rows}[date(2026, 5, 29)] == held * dict(AAPL)[date(2026, 5, 29)]
