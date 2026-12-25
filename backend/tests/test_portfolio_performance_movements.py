"""What upstream rebuilds from trades, on a ledger holding movements and unpriced trades."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from app.models.asset_transaction import AssetTransaction
from app.services import price_history_service
from app.services.portfolio_invested_service import get_invested_capital
from app.services.portfolio_performance_service import get_portfolio_performance_multi
from tests.test_portfolio_performance_edge_cases import END, close, day, portfolio_return, stock, trade
from tests.test_price_history_backfill import AAPL, AAPL_FIRST_VALUE_CLOSE, FIRST_VALUE, FakeHistory, _market_holding

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.asset import Asset
    from app.models.user import User
    from app.models.workspace import Workspace
    from app.schemas.asset import PortfolioPerformanceRead


def _unpriced(asset: Asset, kind: str, when: date, quantity: str, transfer_id: str | None = None) -> AssetTransaction:
    return AssetTransaction(
        asset_id=asset.id,
        workspace_id=asset.workspace_id,
        kind=kind,
        quantity=Decimal(quantity),
        price=None,
        fee=Decimal(0),
        date=when,
        movement={"transfer_id": transfer_id} if transfer_id else None,
    )


async def _performance(session: AsyncSession, user: User, workspace: Workspace) -> PortfolioPerformanceRead:
    await session.commit()
    return await get_portfolio_performance_multi(session, workspace.id, user.id, "BRL", [], "3m", end_date=END)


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
            _unpriced(source, "move_out", day(5), "4", "transfer-1"),
            _unpriced(target, "move_in", day(5), "4", "transfer-1"),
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
@pytest.mark.parametrize(
    ("kind", "units_after"),
    [("move_in", "15"), ("move_out", "5"), ("buy", "15"), ("sell", "5")],
)
async def test_units_with_no_recorded_cash_are_money_in_or_out_at_that_days_close(
    session: AsyncSession, test_user: User, test_workspace: Workspace, kind: str, units_after: str
) -> None:
    holding = await stock(session, test_user, test_workspace, "SYN")
    session.add_all(
        [
            trade(holding, "buy", day(0), "10", "10"),
            _unpriced(holding, kind, day(5), "5"),
            close(holding, day(0), "10"),
            close(holding, day(5), "10"),
            close(holding, day(10), "11", units_after),
        ]
    )

    result = await _performance(session, test_user, test_workspace)

    assert result.portfolio_return == pytest.approx(10.0, abs=0.01)
    assert result.left_out == []


@pytest.mark.asyncio
async def test_a_transfer_that_lands_a_day_later_is_no_loss_while_it_travels(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    source = await stock(session, test_user, test_workspace, "OUT")
    target = await stock(session, test_user, test_workspace, "IN")
    session.add_all(
        [
            trade(source, "buy", day(0), "10", "10"),
            _unpriced(source, "move_out", day(4), "4", "transfer-1"),
            _unpriced(target, "move_in", day(6), "4", "transfer-1"),
            *(
                close(holding, when, price)
                for holding in (source, target)
                for when, price in ((day(0), "10"), (day(4), "10"), (day(6), "10"), (day(10), "11"))
            ),
        ]
    )

    result = await _performance(session, test_user, test_workspace)

    assert result.portfolio_return == pytest.approx(10.0, abs=0.01)


@pytest.mark.asyncio
async def test_units_spent_as_a_fee_stay_a_loss(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    holding = await stock(session, test_user, test_workspace, "SYN")
    session.add_all(
        [
            trade(holding, "buy", day(0), "10", "10"),
            _unpriced(holding, "fee", day(5), "1"),
            close(holding, day(0), "10"),
            close(holding, day(5), "10"),
            close(holding, day(10), "11", "9"),
        ]
    )

    result = await _performance(session, test_user, test_workspace)

    assert result.portfolio_return == pytest.approx(-1.0, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["move_in", "move_out", "buy", "sell"])
async def test_without_that_days_close_the_holding_is_left_out_and_named(
    session: AsyncSession, test_user: User, test_workspace: Workspace, kind: str
) -> None:
    unknown = await stock(session, test_user, test_workspace, "SYN")
    other = await stock(session, test_user, test_workspace, "OTHER")
    session.add_all(
        [
            trade(unknown, "buy", day(0), "10", "10"),
            _unpriced(unknown, kind, day(5), "2"),
            close(unknown, day(0), "10"),
            close(unknown, day(10), "30"),
            trade(other, "buy", day(0), "10", "10"),
            close(other, day(0), "10"),
            close(other, day(10), "12"),
        ]
    )

    result = await _performance(session, test_user, test_workspace)

    assert result.portfolio_return == pytest.approx(20.0, abs=0.01)
    assert result.left_out == ["SYN"]


@pytest.mark.asyncio
async def test_a_transfer_with_one_end_left_out_needs_a_close_at_the_other(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    source = await stock(session, test_user, test_workspace, "OUT")
    target = await stock(session, test_user, test_workspace, "IN")
    session.add_all(
        [
            trade(source, "buy", day(0), "10", "10"),
            # No close on day 7, so the source leaves, and the transfer with it.
            _unpriced(source, "buy", day(7), "1"),
            _unpriced(source, "move_out", day(5), "4", "transfer-1"),
            _unpriced(target, "move_in", day(5), "4", "transfer-1"),
            close(source, day(0), "10"),
            close(target, day(10), "11", "4"),
        ]
    )

    result = await _performance(session, test_user, test_workspace)

    assert result.portfolio_return is None
    assert result.left_out == ["IN", "OUT"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "units_after"), [("move_in", "15"), ("move_out", "5")])
async def test_a_synced_holding_counts_unrecorded_units_the_same_way(
    session: AsyncSession, test_user: User, test_workspace: Workspace, kind: str, units_after: str
) -> None:
    holding = await stock(session, test_user, test_workspace, "SYN")
    holding.valuation_method, holding.source = "manual", "pluggy"
    snapshots = [close(holding, day(0), "10"), close(holding, day(5), "10", units_after)]
    snapshots.append(close(holding, day(10), "11", units_after))
    for snapshot in snapshots:
        snapshot.source = "sync"
    session.add_all([trade(holding, "buy", day(0), "10", "10"), _unpriced(holding, kind, day(5), "5"), *snapshots])

    result = await _performance(session, test_user, test_workspace)

    assert result.portfolio_return == pytest.approx(10.0, abs=0.01)
    assert result.left_out == []


@pytest.mark.asyncio
async def test_the_invested_line_counts_the_same_money(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    holding = await stock(session, test_user, test_workspace, "SYN")
    session.add_all(
        [
            trade(holding, "buy", day(0), "10", "10"),
            _unpriced(holding, "move_in", day(5), "5"),
            close(holding, day(0), "10"),
            close(holding, day(5), "12"),
        ]
    )
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=END)

    assert [point["amount"] for point in points] == [100.0, 160.0]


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
