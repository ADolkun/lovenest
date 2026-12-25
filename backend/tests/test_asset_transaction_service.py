"""Tests for the investment transaction ledger (issue #235).

Covers the weighted-average (preço médio) algorithm and the service paths:
buy/sell recompute, realized gains, find-or-create consolidation by ticker.
"""
import uuid
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from typing import Optional
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_timezone, app_today, use_resolved_timezone
from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.user import User
from app.models.workspace import Workspace
from app.providers.market_price import LatestClose, MarketPriceProvider, MarketPriceRateLimitedError
from app.schemas.asset import (
    AssetBuyCreate,
    AssetCreate,
    AssetTransactionCreate,
    AssetTransactionUpdate,
    MarketSymbolMatch,
    MarketSymbolQuote,
)
from app.services import asset_import_service, asset_service, asset_transaction_service
from app.services.asset_transaction_service import _detect_oversell, _recompute
from tests.conftest import TestSessionLocal


async def test_explicit_null_trade_price_is_rejected_before_mutating_row(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("1"), price=Decimal("20"), date=date(2025, 1, 1)))
    tx = await session.scalar(select(AssetTransaction).where(AssetTransaction.asset_id == market_asset.id))
    with pytest.raises(HTTPException) as caught:
        await asset_transaction_service.update_transaction(session, tx.id, test_workspace.id, AssetTransactionUpdate(price=None))
    assert caught.value.status_code == 422
    assert tx.price == Decimal("20")
    await session.commit()
    await session.refresh(tx)
    assert tx.price == Decimal("20")


# ---------------------------------------------------------------------------
# Pure algorithm: _recompute (no DB)
# ---------------------------------------------------------------------------

def _tx(kind: str, qty: str, price: str, d: date, fee: str = "0") -> AssetTransaction:
    return AssetTransaction(
        id=uuid.uuid4(), asset_id=uuid.uuid4(), workspace_id=uuid.uuid4(),
        kind=kind, quantity=Decimal(qty), price=Decimal(price), fee=Decimal(fee), date=d,
    )


def test_recompute_weighted_average_across_buys():
    # 10 @ 100 then 5 @ 110 → avg = (1000 + 550) / 15 = 103.3333...
    pos = _recompute([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _tx("buy", "5", "110", date(2026, 2, 1)),
    ])
    assert pos["units"] == Decimal("15")
    assert pos["average_price"].quantize(Decimal("0.0001")) == Decimal("103.3333")
    assert pos["cost_basis"] == Decimal("1550")
    assert pos["realized_gain"] == Decimal("0")


def test_recompute_partial_sell_keeps_average_and_realizes():
    # buy 10 @ 100, buy 5 @ 110 (avg 103.3333), sell 6 @ 130
    # realized = (130 - 103.3333) * 6 = 160.0002 (≈ 160), avg unchanged
    pos = _recompute([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _tx("buy", "5", "110", date(2026, 1, 2)),
        _tx("sell", "6", "130", date(2026, 3, 1)),
    ])
    assert pos["units"] == Decimal("9")
    assert pos["average_price"].quantize(Decimal("0.0001")) == Decimal("103.3333")
    assert pos["realized_gain"].quantize(Decimal("0.01")) == Decimal("160.00")


def test_recompute_sell_all_flattens_position():
    pos = _recompute([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _tx("sell", "10", "120", date(2026, 2, 1)),
    ])
    assert pos["units"] == Decimal("0")
    assert pos["average_price"] is None
    assert pos["cost_basis"] == Decimal("0")
    assert pos["realized_gain"].quantize(Decimal("0.01")) == Decimal("200.00")


def test_recompute_includes_fees_in_cost_basis():
    # buy 10 @ 100 with 9.90 fee → cost basis 1009.90, avg 100.99
    pos = _recompute([_tx("buy", "10", "100", date(2026, 1, 1), fee="9.90")])
    assert pos["cost_basis"] == Decimal("1009.90")
    assert pos["average_price"].quantize(Decimal("0.0001")) == Decimal("100.9900")


def test_recompute_clamps_oversell():
    # Selling more than held shouldn't drive quantity negative.
    pos = _recompute([
        _tx("buy", "5", "100", date(2026, 1, 1)),
        _tx("sell", "10", "120", date(2026, 2, 1)),
    ])
    assert pos["units"] == Decimal("0")
    assert pos["average_price"] is None


def test_recompute_orders_by_date_not_insertion():
    # A backdated buy must be processed first.
    pos = _recompute([
        _tx("sell", "5", "130", date(2026, 3, 1)),
        _tx("buy", "10", "100", date(2026, 1, 1)),
    ])
    assert pos["units"] == Decimal("5")
    assert pos["average_price"].quantize(Decimal("0.01")) == Decimal("100.00")


def test_closed_position_of_a_single_round_trip():
    pos = asset_transaction_service.closed_position([
        _tx("buy", "10", "100", date(2026, 1, 1), fee="5"),
        _tx("sell", "10", "120", date(2026, 2, 1), fee="3"),
    ])
    assert pos is not None
    assert pos == {
        "average_buy_price": Decimal("100.5"),
        "average_sell_price": Decimal("120"),
        "sold_cost": Decimal("1005.00"),
        "sale_proceeds": Decimal("1197.00"),
    }
    # Invested + result (192) is exactly what came back.
    assert pos["sold_cost"] + Decimal("192") == pos["sale_proceeds"]


def test_closed_position_weights_the_average_sell_price():
    pos = asset_transaction_service.closed_position([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _tx("buy", "10", "120", date(2026, 1, 2)),
        _tx("sell", "5", "130", date(2026, 2, 1)),
        _tx("sell", "15", "150", date(2026, 3, 1)),
    ])
    assert pos is not None
    # (5 * 130 + 15 * 150) / 20 = 145
    assert pos["average_sell_price"] == Decimal("145")
    assert pos["average_buy_price"] == Decimal("110")
    assert pos["sale_proceeds"] == Decimal("2900.00")
    assert pos["sold_cost"] == Decimal("2200.00")


def test_closed_position_rescales_sells_from_before_a_split():
    pos = asset_transaction_service.closed_position([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _tx("sell", "4", "120", date(2026, 2, 1)),
        _split(1, 2, date(2026, 3, 1)),
        _tx("sell", "12", "70", date(2026, 4, 1)),
    ])
    assert pos is not None
    # 4 units before the split count as 8, so 20 units in all.
    assert pos["average_buy_price"] == Decimal("50")
    assert pos["average_sell_price"] == Decimal("66")
    assert pos["sale_proceeds"] == Decimal("1320.00")
    assert pos["sold_cost"] == Decimal("1000.00")
    realized = _recompute([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _tx("sell", "4", "120", date(2026, 2, 1)),
        _split(1, 2, date(2026, 3, 1)),
        _tx("sell", "12", "70", date(2026, 4, 1)),
    ])["realized_gain"]
    assert pos["sold_cost"] + realized == pos["sale_proceeds"]


def test_closed_position_average_buy_price_survives_a_fraction_of_a_unit():
    # 0.001 units: the cost is 0.104, which rounded to the cent would read 100.
    pos = asset_transaction_service.closed_position([
        _tx("buy", "0.001", "104", date(2026, 1, 1)),
        _tx("sell", "0.001", "204", date(2026, 2, 1)),
    ])
    assert pos is not None
    assert pos["average_buy_price"] == Decimal("104")


def test_closed_position_is_none_without_sells():
    assert asset_transaction_service.closed_position([
        _tx("buy", "10", "100", date(2026, 1, 1)),
    ]) is None


# ---------------------------------------------------------------------------
# Stock splits (issue #944): pure replay
# ---------------------------------------------------------------------------

def _split(old: int, new: int, d: date) -> AssetTransaction:
    return AssetTransaction(
        id=uuid.uuid4(), asset_id=uuid.uuid4(), workspace_id=uuid.uuid4(),
        kind="split", quantity=Decimal("0"), price=Decimal("0"), fee=Decimal("0"),
        old_units=old, new_units=new, date=d,
    )


def test_recompute_split_multiplies_units_and_keeps_the_cost():
    # buy 10 @ 100, sell 4 @ 130 (gain 120), then a 100-for-1 split: the 6 left
    # become 600 while the 600 of cost and the 120 gain stay, so the average
    # price falls from 100 to 1.
    pos = _recompute([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _tx("sell", "4", "130", date(2026, 2, 1)),
        _split(1, 100, date(2026, 3, 1)),
    ])
    assert pos["units"] == Decimal("600")
    assert pos["cost_basis"] == Decimal("600")
    assert pos["realized_gain"] == Decimal("120")
    assert pos["average_price"] == Decimal("1")


def test_recompute_reverse_split_divides_units_and_multiplies_the_average():
    # 100 @ 5 through a 1-for-10 reverse split (10 → 1): 10 units, same 500 cost.
    pos = _recompute([
        _tx("buy", "100", "5", date(2026, 1, 1)),
        _split(10, 1, date(2026, 2, 1)),
    ])
    assert pos["units"] == Decimal("10")
    assert pos["cost_basis"] == Decimal("500")
    assert pos["average_price"] == Decimal("50")


def test_recompute_sell_after_a_split_realizes_against_the_new_average():
    # buy 10 @ 100, 1 → 2 split (20 units, average 50), sell 5 @ 60.
    pos = _recompute([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _split(1, 2, date(2026, 2, 1)),
        _tx("sell", "5", "60", date(2026, 3, 1)),
    ])
    assert pos["units"] == Decimal("15")
    assert pos["average_price"] == Decimal("50")
    assert pos["realized_gain"] == Decimal("50")  # (60 - 50) * 5


def test_recompute_applies_a_split_before_the_trades_of_its_day():
    # The sell was entered before the split, but both are dated the same day and
    # the split still comes first: 10 → 20 units, then 15 sold. Replayed in entry
    # order the sell would exceed the 10 held and be clamped to it.
    buy = _tx("buy", "10", "100", date(2026, 1, 1))
    sell = _tx("sell", "15", "60", date(2026, 1, 2))
    split = _split(1, 2, date(2026, 1, 2))
    sell.created_at = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
    split.created_at = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)

    pos = _recompute([sell, split, buy])

    assert pos["units"] == Decimal("5")
    assert pos["realized_gain"] == Decimal("150")  # (60 - 50) * 15
    assert _detect_oversell([sell, split, buy]) is None


@pytest.mark.parametrize(
    "held,after,legacy_precision",
    [
        ("10", "3.333333333333333333", False),
        ("20", "6.666666666666666666", False),  # half-up would round this up
        ("10", "3.333333", True),  # a pre-upgrade sale must still close the position
    ],
)
def test_recompute_rounds_split_units_down_to_the_ledger_precision(held, after, legacy_precision):
    # A 3 → 1 reverse split leaves repeating decimals; rounded down, the position
    # can still be sold out whole.
    buy = _tx("buy", held, "10", date(2026, 1, 1))
    split = _split(3, 1, date(2026, 2, 1))
    split.legacy_quantity_precision = legacy_precision
    assert _recompute([buy, split])["units"] == Decimal(after)

    sell = _tx("sell", after, "12", date(2026, 3, 1))
    pos = _recompute([buy, split, sell])
    assert pos["units"] == Decimal("0")
    assert pos["average_price"] is None
    assert _detect_oversell([buy, split, sell]) is None


def test_recompute_successive_splits_accumulate():
    pos = _recompute([
        _tx("buy", "10", "100", date(2026, 1, 1)),
        _split(1, 2, date(2026, 2, 1)),
        _split(1, 5, date(2026, 3, 1)),
    ])
    assert pos["units"] == Decimal("100")  # x10
    assert pos["average_price"] == Decimal("10")


def test_recompute_split_only_scales_the_units_held_on_its_date():
    # A buy dated after the split is already at the new share count.
    pos = _recompute([
        _split(1, 100, date(2026, 1, 1)),
        _tx("buy", "10", "5", date(2026, 2, 1)),
    ])
    assert pos["units"] == Decimal("10")


def test_detect_oversell_counts_the_units_after_a_split():
    ledger = [_tx("buy", "10", "100", date(2026, 1, 1)), _split(1, 2, date(2026, 2, 1))]
    # 15 is more than the 10 bought but fewer than the 20 held after the split.
    assert _detect_oversell(ledger + [_tx("sell", "15", "60", date(2026, 3, 1))]) is None
    assert _detect_oversell(ledger + [_tx("sell", "21", "60", date(2026, 3, 1))]) == (
        Decimal("21"), Decimal("20"),
    )


def test_detect_oversell_after_a_reverse_split():
    ledger = [_tx("buy", "10", "100", date(2026, 1, 1)), _split(10, 1, date(2026, 2, 1))]
    assert _detect_oversell(ledger + [_tx("sell", "5", "60", date(2026, 3, 1))]) == (
        Decimal("5"), Decimal("1"),
    )


# ---------------------------------------------------------------------------
# Service paths (DB)
# ---------------------------------------------------------------------------

class _FakeProvider(MarketPriceProvider):
    name = "fake"

    def __init__(self, quotes: dict[str, MarketSymbolQuote]):
        self._quotes = quotes

    async def search(self, query: str, limit: int = 20) -> list[MarketSymbolMatch]:
        return []

    async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
        return self._quotes.get(symbol.upper())

    async def get_latest_prices(self, symbols: list[str]) -> dict[str, Optional[Decimal]]:
        return {s.upper(): Decimal(str(self._quotes[s.upper()].price)) for s in symbols if s.upper() in self._quotes}


def _quote(symbol: str, price: float, currency: str = "BRL") -> MarketSymbolQuote:
    return MarketSymbolQuote(
        symbol=symbol, name=f"{symbol} SA", exchange="SAO",
        currency=currency, price=price, quote_type="EQUITY",
    )


@pytest_asyncio.fixture
async def market_asset(session: AsyncSession, test_user: User, test_workspace) -> Asset:
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Petrobras", type="stock", currency="BRL",
        valuation_method="market_price", ticker="PETR4.SA",
        last_price=Decimal("30.00"),
    )
    session.add(asset)
    await session.commit()
    await session.refresh(asset)
    return asset


@pytest.mark.asyncio
async def test_add_buys_sets_units_average_and_cost_basis(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    read = await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("5"), price=Decimal("26"), date=date(2026, 2, 1)),
    )
    # avg = (200 + 130) / 15 = 22.00
    assert read is not None
    assert read.units == 15

    assert read.average_price is not None
    assert round(read.average_price, 2) == 22.00
    assert read.total_invested is not None
    assert round(read.total_invested, 2) == 330.00
    assert read.transaction_count == 2


@pytest.mark.asyncio
async def test_a_quantity_with_more_decimals_than_the_column_is_stored_rounded(
    session, test_workspace, market_asset
):
    """The column keeps eighteen decimals. Rounding before the checks and the insert
    means the ledger that was validated is the ledger that is stored, on any
    database."""
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(
            kind="buy", quantity=Decimal("0.0000012345678901234567"), price=Decimal("20"),
            date=date(2026, 1, 1),
        ),
    )
    row = (await session.execute(select(AssetTransaction))).scalar_one()
    assert row.quantity == Decimal("0.000001234567890123")
    await session.refresh(market_asset)
    assert market_asset.units == Decimal("0.000001234567890123")


@pytest.mark.asyncio
async def test_sell_records_realized_gain(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    read = await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("4"), price=Decimal("30"), date=date(2026, 3, 1)),
    )
    assert read is not None
    assert read.units == 6
    assert read.average_price is not None
    assert round(read.average_price, 2) == 20.00  # average unchanged by sell
    assert read.realized_gain is not None
    assert round(read.realized_gain, 2) == 40.00  # (30 - 20) * 4


@pytest.mark.asyncio
async def test_delete_transaction_recomputes(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    txs = await asset_transaction_service.list_asset_transactions(session, market_asset.id, test_workspace.id)
    assert txs is not None
    read = await asset_transaction_service.delete_transaction(session, txs[0].id, test_workspace.id)
    assert read is not None
    assert read.units == 0
    assert read.average_price is None


@pytest.mark.asyncio
async def test_update_transaction_recomputes(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    txs = await asset_transaction_service.list_asset_transactions(session, market_asset.id, test_workspace.id)
    assert txs is not None
    read = await asset_transaction_service.update_transaction(
        session, txs[0].id, test_workspace.id, AssetTransactionUpdate(quantity=Decimal("20")),
    )
    assert read is not None
    assert read.units == 20
    assert read.average_price is not None
    assert round(read.average_price, 2) == 20.00


@pytest.mark.asyncio
async def test_an_edit_validates_against_the_row_as_it_is_once_the_holding_is_locked(
    session, test_workspace, market_asset
):
    """A notes-only edit must not pass its checks on the values it loaded.

    Another request took the buy down from 10 to 3 while this one waited for
    the holding lock, and a sale of 4 is now short against it. The row this
    session already holds comes back at 10 unless the read after the lock
    refreshes it, and the edit is validated — and allowed — on units that are
    no longer stored.
    """
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    txs = await asset_transaction_service.list_asset_transactions(session, market_asset.id, test_workspace.id)
    assert txs is not None
    stale = await session.get(AssetTransaction, txs[0].id)
    assert stale.quantity == Decimal("10")
    # The other request, committed after this one loaded the row.
    async with TestSessionLocal() as writer:
        await writer.execute(
            update(AssetTransaction)
            .where(AssetTransaction.id == txs[0].id)
            .values(quantity=Decimal("3"))
        )
        writer.add(AssetTransaction(
            asset_id=market_asset.id, workspace_id=test_workspace.id, kind="sell",
            quantity=Decimal("4"), price=Decimal("30"), fee=Decimal("0"),
            date=date(2026, 3, 1), source="manual",
        ))
        await writer.commit()

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.update_transaction(
            session, txs[0].id, test_workspace.id, AssetTransactionUpdate(notes="edited"),
        )

    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["update", "delete"])
async def test_an_entry_removed_while_the_lock_is_taken_answers_not_found(
    session, test_workspace, market_asset, monkeypatch, operation
):
    """The row was there on the first read and gone by the time the holding
    lock came through, as another request's delete leaves it.

    That is a not-found (`None`), not the 500 a `session.refresh` of a row that
    no longer exists would raise.
    """
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    txs = await asset_transaction_service.list_asset_transactions(session, market_asset.id, test_workspace.id)
    assert txs is not None
    tx_id = txs[0].id

    real_lock = asset_transaction_service._lock_asset

    async def lock_after_the_delete(session_, asset_id, workspace_id):
        await session_.execute(
            delete(AssetTransaction)
            .where(AssetTransaction.id == tx_id)
            .execution_options(synchronize_session=False)
        )
        return await real_lock(session_, asset_id, workspace_id)

    monkeypatch.setattr(asset_transaction_service, "_lock_asset", lock_after_the_delete)

    if operation == "delete":
        read = await asset_transaction_service.delete_transaction(
            session, tx_id, test_workspace.id,
        )
    else:
        read = await asset_transaction_service.update_transaction(
            session, tx_id, test_workspace.id, AssetTransactionUpdate(notes="edited"),
        )
    assert read is None


@pytest.mark.asyncio
async def test_oversell_is_rejected(session, test_workspace, market_asset):
    from fastapi import HTTPException

    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.add_transaction(
            session, market_asset.id, test_workspace.id,
            AssetTransactionCreate(kind="sell", quantity=Decimal("11"), price=Decimal("30"), date=date(2026, 2, 1)),
        )
    assert exc.value.status_code == 422
    # The rejected sell must not have changed the position.
    txs = await asset_transaction_service.list_asset_transactions(session, market_asset.id, test_workspace.id)
    assert txs is not None
    assert len(txs) == 1


@pytest.mark.asyncio
async def test_sell_exact_holding_is_allowed(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    read = await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("10"), price=Decimal("30"), date=date(2026, 2, 1)),
    )
    assert read is not None
    assert read.units == 0


@pytest.mark.asyncio
async def test_sell_before_any_buy_is_rejected(session, test_workspace, market_asset):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.add_transaction(
            session, market_asset.id, test_workspace.id,
            AssetTransactionCreate(kind="sell", quantity=Decimal("5"), price=Decimal("30"), date=date(2026, 1, 1)),
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_full_exit_marks_sold(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    read = await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("10"), price=Decimal("30"), date=date(2026, 6, 1)),
    )
    assert read is not None
    assert read.units == 0
    assert read.average_price is None
    assert read.sell_date == date(2026, 6, 1)  # drops out of the active portfolio
    assert read.realized_gain is not None
    assert round(read.realized_gain, 2) == 100.00


@pytest.mark.asyncio
async def test_rebuy_after_full_exit_resets_position(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("10"), price=Decimal("30"), date=date(2026, 2, 1)),
    )
    read = await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("5"), price=Decimal("40"), date=date(2026, 3, 1)),
    )
    assert read is not None
    assert read.units == 5
    assert read.average_price is not None
    assert round(read.average_price, 2) == 40.00
    assert read.sell_date is None  # re-entered → no longer "sold"
    # Realized gain from the earlier round-trip is retained.
    assert read.realized_gain is not None
    assert round(read.realized_gain, 2) == 100.00


@pytest.mark.asyncio
async def test_multiple_sells_accumulate_realized_gain(session, test_workspace, market_asset):
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("3"), price=Decimal("30"), date=date(2026, 2, 1)),
    )
    read = await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("2"), price=Decimal("25"), date=date(2026, 3, 1)),
    )
    # (30-20)*3 + (25-20)*2 = 30 + 10 = 40
    assert read is not None
    assert read.units == 5
    assert read.realized_gain is not None
    assert round(read.realized_gain, 2) == 40.00


@pytest.mark.asyncio
async def test_buy_into_holding_separate_across_wallets(session, test_workspace, test_user):
    from app.models.asset_group import AssetGroup

    wallet = AssetGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Broker A", icon="wallet", color="#0EA5E9", position=0, source="manual",
    )
    session.add(wallet)
    await session.commit()

    provider = _FakeProvider({"ITUB4.SA": _quote("ITUB4.SA", 30.0)})
    ungrouped = await asset_transaction_service.buy_into_holding(
        session, test_workspace.id, test_user.id,
        AssetBuyCreate(ticker="ITUB4.SA", quantity=Decimal("10"), price=Decimal("28"), date=date(2026, 1, 1)),
        market_provider=provider,
    )
    walleted = await asset_transaction_service.buy_into_holding(
        session, test_workspace.id, test_user.id,
        AssetBuyCreate(ticker="ITUB4.SA", quantity=Decimal("5"), price=Decimal("32"), date=date(2026, 2, 1), group_id=wallet.id),
        market_provider=provider,
    )
    # Same ticker, different wallet → distinct holdings (not consolidated).
    assert ungrouped.id != walleted.id
    rows = (
        await session.execute(
            select(Asset).where(Asset.workspace_id == test_workspace.id, Asset.ticker == "ITUB4.SA")
        )
    ).scalars().all()
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_buy_into_holding_consolidates_by_ticker(session, test_workspace, test_user):
    provider = _FakeProvider({"VALE3.SA": _quote("VALE3.SA", 60.0)})
    first = await asset_transaction_service.buy_into_holding(
        session, test_workspace.id, test_user.id,
        AssetBuyCreate(ticker="VALE3.SA", quantity=Decimal("10"), price=Decimal("50"), date=date(2026, 1, 1)),
        market_provider=provider,
    )
    second = await asset_transaction_service.buy_into_holding(
        session, test_workspace.id, test_user.id,
        AssetBuyCreate(ticker="VALE3.SA", quantity=Decimal("10"), price=Decimal("70"), date=date(2026, 2, 1)),
        market_provider=provider,
    )
    # Same logical holding — not two assets.
    assert first.id == second.id
    assert second is not None
    assert second.units == 20
    assert second.average_price is not None
    assert round(second.average_price, 2) == 60.00

    all_vale = (
        await session.execute(
            select(Asset).where(Asset.workspace_id == test_workspace.id, Asset.ticker == "VALE3.SA")
        )
    ).scalars().all()
    assert len(all_vale) == 1


# ---------------------------------------------------------------------------
# Stock splits (issue #944): service paths (DB)
# ---------------------------------------------------------------------------

_RATIO_RANGE = "old_units and new_units must be whole numbers from 1 to 1000000"
_NO_MONEY = "a split has no quantity, price or fee"
_FUTURE_SPLIT = (
    "A split can't be dated in the future. "
    "Record it once the holding trades at the new price."
)


async def _buy(session, workspace, asset, quantity: str, price: str, d: date):
    return await asset_transaction_service.add_transaction(
        session, asset.id, workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal(quantity), price=Decimal(price), date=d),
    )


async def _sell(session, workspace, asset, quantity: str, price: str, d: date):
    return await asset_transaction_service.add_transaction(
        session, asset.id, workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal(quantity), price=Decimal(price), date=d),
    )


async def _add_split(session, workspace, asset, old: Optional[int], new: Optional[int], d: date, **extra):
    return await asset_transaction_service.add_transaction(
        session, asset.id, workspace.id,
        AssetTransactionCreate(kind="split", old_units=old, new_units=new, date=d, **extra),
    )


async def _ledger(session, workspace, asset):
    """The holding's entries, newest first."""
    txs = await asset_transaction_service.list_asset_transactions(session, asset.id, workspace.id)
    assert txs is not None
    return txs


async def _split_ratio(session, tx_id: uuid.UUID) -> tuple[Optional[int], Optional[int]]:
    """The ratio as stored: autoflush writes any edit still pending in the session."""
    row = (
        await session.execute(
            select(AssetTransaction.old_units, AssetTransaction.new_units)
            .where(AssetTransaction.id == tx_id)
        )
    ).one()
    return row.old_units, row.new_units


@pytest.mark.asyncio
async def test_add_split_scales_units_and_keeps_the_cost(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "100", date(2026, 1, 1))
    await _sell(session, test_workspace, market_asset, "4", "130", date(2026, 2, 1))
    read = await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 3, 1))

    assert read is not None
    assert read.units == 600
    assert read.average_price == pytest.approx(1.0)  # 100 ÷ 100
    assert read.purchase_price == pytest.approx(600)  # cost basis of the held units
    assert read.total_invested == pytest.approx(600)
    assert read.realized_gain == pytest.approx(120)  # untouched by the split
    assert read.transaction_count == 3

    # A split moves no money: it is stored with zero quantity, price and fee.
    row = (
        await session.execute(select(AssetTransaction).where(AssetTransaction.kind == "split"))
    ).scalar_one()
    assert (row.quantity, row.price, row.fee) == (0, 0, 0)
    assert (row.old_units, row.new_units) == (1, 100)
    assert row.source == "manual"


@pytest.mark.asyncio
async def test_split_accepts_the_largest_ratio(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "100", date(2026, 1, 1))
    read = await _add_split(session, test_workspace, market_asset, 1, 1_000_000, date(2026, 2, 1))
    assert read is not None
    assert read.units == 10_000_000


@pytest.mark.parametrize("synced", [False, True], ids=["manual", "synced"])
@pytest.mark.asyncio
async def test_split_is_refused_on_holdings_the_ledger_does_not_drive(
    session, test_user, test_workspace, test_connection, synced
):
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Held elsewhere", type="stock", currency="BRL",
        valuation_method="market_price" if synced else "manual",
        ticker="PETR4.SA" if synced else None,
        connection_id=test_connection.id if synced else None,
    )
    session.add(asset)
    await session.commit()
    # Units are on record, so the refusal is about the holding, not the ledger.
    session.add(AssetTransaction(
        asset_id=asset.id, workspace_id=test_workspace.id, kind="buy",
        quantity=Decimal("10"), price=Decimal("20"), fee=Decimal("0"), date=date(2026, 1, 1),
    ))
    await session.commit()

    with pytest.raises(HTTPException) as exc:
        await _add_split(session, test_workspace, asset, 1, 100, date(2026, 2, 1))

    assert exc.value.status_code == 422
    assert exc.value.detail == (
        "Splits can only be recorded on market-priced holdings "
        "that aren't synced from a bank connection."
    )
    assert len(await _ledger(session, test_workspace, asset)) == 1


@pytest.mark.parametrize(
    "kind,fields,detail",
    [
        ("split", {}, _RATIO_RANGE),
        ("split", {"old_units": 1}, _RATIO_RANGE),
        ("split", {"new_units": 100}, _RATIO_RANGE),
        ("split", {"old_units": 0, "new_units": 2}, _RATIO_RANGE),
        ("split", {"old_units": 1, "new_units": -5}, _RATIO_RANGE),
        ("split", {"old_units": 1, "new_units": 1_000_001}, _RATIO_RANGE),
        ("split", {"old_units": 1_000_001, "new_units": 1}, _RATIO_RANGE),
        ("split", {"old_units": 2, "new_units": 2}, "old_units and new_units must differ"),
        ("split", {"old_units": 1, "new_units": 2, "quantity": Decimal("5")}, _NO_MONEY),
        ("split", {"old_units": 1, "new_units": 2, "price": Decimal("1")}, _NO_MONEY),
        ("split", {"old_units": 1, "new_units": 2, "fee": Decimal("1")}, _NO_MONEY),
        (
            "buy",
            {"quantity": Decimal("1"), "price": Decimal("1"), "old_units": 1},
            "old_units and new_units only apply to a split",
        ),
        (
            "sell",
            {"quantity": Decimal("1"), "price": Decimal("1"), "new_units": 2},
            "old_units and new_units only apply to a split",
        ),
        (
            "gift",
            {"quantity": Decimal("1"), "price": Decimal("1")},
            "kind must be 'buy', 'sell' or 'split'",
        ),
    ],
)
@pytest.mark.asyncio
async def test_add_transaction_validation_messages(
    session, test_workspace, market_asset, kind, fields, detail
):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.add_transaction(
            session, market_asset.id, test_workspace.id,
            AssetTransactionCreate(kind=kind, date=date(2026, 2, 1), **fields),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == detail
    assert len(await _ledger(session, test_workspace, market_asset)) == 1


@pytest.mark.parametrize(
    "split_date",
    [date(2026, 1, 1), date(2026, 2, 1)],
    ids=["before the first buy", "on the day of the first buy"],
)
@pytest.mark.asyncio
async def test_split_needs_units_held_before_its_date(
    session, test_workspace, market_asset, split_date
):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 2, 1))

    with pytest.raises(HTTPException) as exc:
        await _add_split(session, test_workspace, market_asset, 1, 100, split_date)

    assert exc.value.status_code == 422
    assert exc.value.detail == (
        f"No units are held before {split_date.isoformat()}. "
        "Record the buys before the split first."
    )
    assert len(await _ledger(session, test_workspace, market_asset)) == 1


@pytest.mark.asyncio
async def test_split_dated_in_the_future_is_refused(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))

    with pytest.raises(HTTPException) as exc:
        await _add_split(
            session, test_workspace, market_asset, 1, 100, app_today() + timedelta(days=1),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == _FUTURE_SPLIT
    assert len(await _ledger(session, test_workspace, market_asset)) == 1


@pytest.mark.asyncio
async def test_split_dated_today_is_accepted(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))

    read = await _add_split(session, test_workspace, market_asset, 1, 100, app_today())

    assert read is not None
    assert read.units == 1000
    assert read.transaction_count == 2


class _NoonOnOctober30(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> "_NoonOnOctober30":
        noon = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc).astimezone(tz)
        return cls.fromtimestamp(noon.timestamp(), noon.tzinfo)


@pytest.mark.asyncio
async def test_split_date_follows_the_workspace_calendar(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))

    # Noon UTC on the 30th is already the 31st in Kiritimati (UTC+14).
    with (
        patch("app.core.app_clock.datetime", _NoonOnOctober30),
        use_resolved_timezone(ZoneInfo("Pacific/Kiritimati")),
    ):
        read = await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 10, 31))
        with pytest.raises(HTTPException) as exc:
            await _add_split(session, test_workspace, market_asset, 1, 2, date(2026, 11, 1))

    assert read is not None
    assert read.units == 1000
    assert exc.value.detail == _FUTURE_SPLIT


@pytest.mark.asyncio
async def test_buy_dated_in_the_future_is_still_accepted(session, test_workspace, market_asset):
    # Only a split has to wait for its date; the rule doesn't reach the trades.
    read = await _buy(
        session, test_workspace, market_asset, "10", "20", app_today() + timedelta(days=3),
    )

    assert read is not None
    assert read.units == 10


@pytest.mark.asyncio
async def test_split_is_refused_once_the_position_is_closed(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))
    await _sell(session, test_workspace, market_asset, "10", "30", date(2026, 2, 1))

    with pytest.raises(HTTPException) as exc:
        await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 3, 1))

    assert exc.value.status_code == 422
    assert exc.value.detail.startswith("No units are held before 2026-03-01.")


@pytest.mark.asyncio
async def test_split_on_a_holding_without_a_ledger_keeps_its_units(
    session, test_workspace, market_asset
):
    # A pre-ledger "no cost" holding has units but no buys; replaying a split
    # over an empty ledger would recompute those units to zero.
    market_asset.units = Decimal("50")
    await session.commit()

    with pytest.raises(HTTPException) as exc:
        await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 3, 1))

    assert exc.value.status_code == 422
    await session.refresh(market_asset)
    assert market_asset.units == Decimal("50")
    assert await _ledger(session, test_workspace, market_asset) == []


@pytest.mark.asyncio
async def test_reverse_split_that_leaves_a_later_sell_short_is_refused(
    session, test_workspace, market_asset
):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))
    await _sell(session, test_workspace, market_asset, "6", "30", date(2026, 3, 1))

    # 10 → 1 leaves a single unit by the time of the sell.
    with pytest.raises(HTTPException) as exc:
        await _add_split(session, test_workspace, market_asset, 10, 1, date(2026, 2, 1))

    assert exc.value.status_code == 422
    assert exc.value.detail == (
        "Cannot sell 6 units — only 1 held at that date. Short positions aren't supported."
    )
    assert len(await _ledger(session, test_workspace, market_asset)) == 2
    await session.refresh(market_asset)
    assert market_asset.units == Decimal("4")


@pytest.mark.asyncio
async def test_editing_a_split_ratio_recomputes_the_position(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "480", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 2, 1))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    read = await asset_transaction_service.update_transaction(
        session, split.id, test_workspace.id, AssetTransactionUpdate(old_units=1, new_units=10),
    )

    assert read is not None
    assert read.units == 100
    assert read.average_price == pytest.approx(48.0)
    assert read.total_invested == pytest.approx(4800)
    assert await _split_ratio(session, split.id) == (1, 10)


@pytest.mark.asyncio
async def test_editing_a_split_with_null_trade_fields_keeps_them_at_zero(
    session, test_workspace, market_asset
):
    await _buy(session, test_workspace, market_asset, "10", "480", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 2, 1))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    # An explicit null is a set field, and these columns are NOT NULL.
    read = await asset_transaction_service.update_transaction(
        session,
        split.id,
        test_workspace.id,
        AssetTransactionUpdate(quantity=None, price=None, fee=None, new_units=10),
    )

    assert read is not None
    assert read.units == 100
    saved = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")
    assert (saved.quantity, saved.price, saved.fee) == (0, 0, 0)


@pytest.mark.asyncio
async def test_editing_a_split_down_under_a_later_sell_is_refused_without_changes(
    session, test_workspace, market_asset
):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 10, date(2026, 2, 1))  # 100 units
    await _sell(session, test_workspace, market_asset, "60", "3", date(2026, 3, 1))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    # 1 → 2 would leave 20 units for a sell of 60.
    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.update_transaction(
            session, split.id, test_workspace.id, AssetTransactionUpdate(old_units=1, new_units=2),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail.startswith("Cannot sell 60 units — only 20 held at that date.")
    assert not session.dirty
    assert await _split_ratio(session, split.id) == (1, 10)
    await session.refresh(market_asset)
    assert market_asset.units == Decimal("40")


@pytest.mark.parametrize(
    "from_kind,patch",
    [
        ("split", {"kind": "buy", "quantity": Decimal("1"), "price": Decimal("1")}),
        ("split", {"kind": "sell", "quantity": Decimal("1"), "price": Decimal("1")}),
        ("buy", {"kind": "split", "old_units": 1, "new_units": 2}),
        ("sell", {"kind": "split", "old_units": 1, "new_units": 2}),
    ],
)
@pytest.mark.asyncio
async def test_a_split_cannot_become_a_trade_or_the_other_way_round(
    session, test_workspace, market_asset, from_kind, patch
):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 2, date(2026, 2, 1))
    await _sell(session, test_workspace, market_asset, "5", "30", date(2026, 3, 1))
    target = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == from_kind)

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.update_transaction(
            session, target.id, test_workspace.id, AssetTransactionUpdate(**patch),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == (
        "A split can't become a buy or a sell, or the other way round. "
        "Delete it and add a new entry."
    )
    assert not session.dirty
    after = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.id == target.id)
    assert after.kind == from_kind


@pytest.mark.asyncio
async def test_moving_a_split_before_the_first_buy_is_refused(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 2, 1))
    await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 3, 1))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.update_transaction(
            session, split.id, test_workspace.id, AssetTransactionUpdate(date=date(2026, 1, 1)),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == (
        "No units are held before 2026-01-01. Record the buys before the split first."
    )
    assert not session.dirty
    after = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.id == split.id)
    assert after.date == date(2026, 3, 1)


@pytest.mark.asyncio
async def test_moving_a_split_into_the_future_is_refused(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 2, 1))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.update_transaction(
            session,
            split.id,
            test_workspace.id,
            AssetTransactionUpdate(date=app_today() + timedelta(days=1)),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == _FUTURE_SPLIT
    assert not session.dirty
    after = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.id == split.id)
    assert after.date == date(2026, 2, 1)


@pytest.mark.parametrize(
    "target_kind,patch,detail",
    [
        ("split", {"quantity": Decimal("5")}, _NO_MONEY),
        ("split", {"price": Decimal("5")}, _NO_MONEY),
        ("split", {"fee": Decimal("5")}, _NO_MONEY),
        ("split", {"old_units": 4, "new_units": 4}, "old_units and new_units must differ"),
        ("split", {"old_units": 0}, _RATIO_RANGE),
        ("split", {"new_units": None}, _RATIO_RANGE),
        ("buy", {"old_units": 1}, "old_units and new_units only apply to a split"),
        ("buy", {"quantity": Decimal("0")}, "quantity must be > 0"),
        ("buy", {"quantity": None}, "quantity must be > 0"),
        ("buy", {"price": Decimal("-1")}, "price must be >= 0"),
        ("buy", {"kind": "gift"}, "kind must be 'buy', 'sell' or 'split'"),
    ],
)
@pytest.mark.asyncio
async def test_editing_validates_before_touching_the_row(
    session, test_workspace, market_asset, target_kind, patch, detail
):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 2, date(2026, 2, 1))
    target = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == target_kind)

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.update_transaction(
            session, target.id, test_workspace.id, AssetTransactionUpdate(**patch),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == detail
    # The rejected edit must not be left pending for a later commit to persist.
    assert not session.dirty
    after = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.id == target.id)
    assert (after.quantity, after.price, after.old_units, after.new_units) == (
        target.quantity, target.price, target.old_units, target.new_units,
    )


@pytest.mark.asyncio
async def test_deleting_a_split_gives_back_the_previous_position(session, test_workspace, market_asset):
    before = await _buy(session, test_workspace, market_asset, "10", "480", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 2, 1))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    read = await asset_transaction_service.delete_transaction(session, split.id, test_workspace.id)

    assert before is not None and read is not None
    assert read.units == before.units == 10
    assert read.average_price == pytest.approx(480.0)
    assert read.total_invested == pytest.approx(4800)
    assert read.transaction_count == 1


@pytest.mark.asyncio
async def test_deleting_a_split_a_later_sell_needs_is_refused(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "3", "485", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 2, 1))
    before = await _sell(session, test_workspace, market_asset, "100", "6", date(2026, 2, 2))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.delete_transaction(session, split.id, test_workspace.id)

    assert exc.value.status_code == 422
    assert exc.value.detail == (
        "This split can't be deleted because a later sell depends on its units. "
        "Delete or edit that sell first."
    )
    assert not session.deleted
    after = await asset_service.get_asset(session, market_asset.id, test_workspace.id)
    assert before is not None and after is not None
    assert after.units == before.units == 200
    assert after.realized_gain == before.realized_gain
    assert after.sell_date is None
    assert len(await _ledger(session, test_workspace, market_asset)) == 3


@pytest.mark.asyncio
async def test_deleting_a_split_keeps_a_later_sell_that_still_fits(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "10", "20", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 2, date(2026, 2, 1))
    await _sell(session, test_workspace, market_asset, "1", "12", date(2026, 2, 2))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    read = await asset_transaction_service.delete_transaction(session, split.id, test_workspace.id)

    assert read is not None
    assert read.units == 9
    assert read.transaction_count == 2


_TOO_LARGE = "This would leave the holding too large to store. Check the quantity, price and ratio."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("units", "price", "cost"),
    # Units are Numeric(38, 18) and today's value Numeric(15, 6).
    [("100000000000000", "0.000001", "0.000001"), ("300", "5.05", "480")],
    ids=["more_units_than_fit", "more_value_than_fits"],
)
async def test_a_split_the_columns_cant_hold_is_refused(session, test_workspace, market_asset, units, price, cost):
    market_asset.last_price = Decimal(price)
    await session.commit()
    before = await _buy(session, test_workspace, market_asset, units, cost, date(2026, 1, 1))

    with pytest.raises(HTTPException) as exc:
        await _add_split(session, test_workspace, market_asset, 1, 1_000_000, date(2026, 2, 1))

    assert exc.value.status_code == 422
    assert exc.value.detail == _TOO_LARGE
    assert not session.new
    after = await asset_service.get_asset(session, market_asset.id, test_workspace.id)
    assert before is not None and after is not None
    assert after.units == before.units
    assert len(await _ledger(session, test_workspace, market_asset)) == 1


@pytest.mark.asyncio
async def test_editing_a_split_past_what_the_columns_hold_is_refused(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "1000", "480", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 100, date(2026, 2, 1))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.update_transaction(
            session, split.id, test_workspace.id, AssetTransactionUpdate(new_units=1_000_000),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == _TOO_LARGE
    # The rejected edit must not be left pending for a later commit to persist.
    assert not session.dirty
    assert await _split_ratio(session, split.id) == (1, 100)


@pytest.mark.asyncio
async def test_a_second_split_is_judged_on_the_holding_it_leaves(session, test_workspace, market_asset):
    await _buy(session, test_workspace, market_asset, "1000", "480", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 1000, date(2026, 2, 1))

    with pytest.raises(HTTPException) as exc:
        await _add_split(session, test_workspace, market_asset, 1, 1000, date(2026, 3, 1))

    assert exc.value.status_code == 422
    assert exc.value.detail == _TOO_LARGE
    assert len(await _ledger(session, test_workspace, market_asset)) == 2


@pytest.mark.asyncio
async def test_a_split_with_a_fraction_of_a_unit_is_still_refused(
    session, test_workspace, market_asset
):
    """The column rounds to eight decimals, but the check on a split's quantity
    reads what was entered: 0.000000004 is not the zero "no quantity" looks like."""
    await _buy(session, test_workspace, market_asset, "10", "100", date(2026, 1, 1))

    with pytest.raises(HTTPException) as exc:
        await _add_split(
            session, test_workspace, market_asset, 1, 2, date(2026, 2, 1),
            quantity=Decimal("0.000000004"),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == _NO_MONEY
    assert len(await _ledger(session, test_workspace, market_asset)) == 1


@pytest.mark.asyncio
async def test_editing_a_split_to_a_fraction_of_a_unit_is_refused(
    session, test_workspace, market_asset
):
    await _buy(session, test_workspace, market_asset, "10", "100", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1, 2, date(2026, 2, 1))
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.update_transaction(
            session, split.id, test_workspace.id,
            AssetTransactionUpdate(quantity=Decimal("0.000000004")),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == _NO_MONEY
    assert not session.dirty
    assert await _split_ratio(session, split.id) == (1, 2)


@pytest.mark.asyncio
async def test_a_quantity_too_large_to_round_is_a_validation_error(
    session, test_workspace, market_asset
):
    """1e23 has more digits than the column: rounding it raises, so the request
    has to answer 422 instead of failing with a 500."""
    with pytest.raises(HTTPException) as exc:
        await _buy(session, test_workspace, market_asset, "1e23", "100", date(2026, 1, 1))

    assert exc.value.status_code == 422
    assert exc.value.detail == _TOO_LARGE
    assert not session.new


async def _too_large(call) -> None:
    with pytest.raises(HTTPException) as exc:
        await call
    assert exc.value.status_code == 422
    assert exc.value.detail == _TOO_LARGE


async def _cheap_holding_split_a_million_for_one(session, workspace, asset):
    """100,000,000 units from 100 bought, worth a tenth of what today's value column holds."""
    asset.last_price = Decimal("1")
    await session.commit()
    await _buy(session, workspace, asset, "100", "480", date(2026, 1, 1))
    await _add_split(session, workspace, asset, 1, 1_000_000, date(2026, 2, 1))


@pytest.mark.asyncio
async def test_a_backdated_buy_past_a_split_that_wont_fit_is_refused(session, test_workspace, market_asset):
    await _cheap_holding_split_a_million_for_one(session, test_workspace, market_asset)

    await _too_large(_buy(session, test_workspace, market_asset, "1900", "480", date(2026, 1, 15)))

    assert len(await _ledger(session, test_workspace, market_asset)) == 2


@pytest.mark.asyncio
async def test_buying_into_a_holding_past_a_split_that_wont_fit_is_refused(session, test_user, test_workspace, market_asset):
    await _cheap_holding_split_a_million_for_one(session, test_workspace, market_asset)

    await _too_large(asset_transaction_service.buy_into_holding(
        session, test_workspace.id, test_user.id,
        AssetBuyCreate(ticker="PETR4.SA", quantity=Decimal("1900"), price=Decimal("480"), date=date(2026, 1, 15)),
    ))

    assert not session.new
    assert len(await _ledger(session, test_workspace, market_asset)) == 2


@pytest.mark.asyncio
async def test_a_new_holding_that_wont_fit_is_not_created(session, test_user, test_workspace):
    provider = _FakeProvider({"VALE3.SA": _quote("VALE3.SA", 30.0)})

    await _too_large(asset_transaction_service.buy_into_holding(
        session, test_workspace.id, test_user.id,
        AssetBuyCreate(ticker="VALE3.SA", quantity=Decimal("2000000000"), price=Decimal("1"), date=date(2026, 1, 1)),
        market_provider=provider,
    ))

    assert not session.new
    assert (await session.execute(select(Asset).where(Asset.ticker == "VALE3.SA"))).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_editing_a_buy_past_a_split_so_it_wont_fit_is_refused(session, test_workspace, market_asset):
    await _cheap_holding_split_a_million_for_one(session, test_workspace, market_asset)
    buy = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "buy")

    await _too_large(asset_transaction_service.update_transaction(
        session, buy.id, test_workspace.id, AssetTransactionUpdate(quantity=Decimal("2000")),
    ))

    assert (await session.get(AssetTransaction, buy.id)).quantity == Decimal("100")


@pytest.mark.asyncio
async def test_deleting_a_reverse_split_the_holding_needs_to_fit_is_refused(session, test_workspace, market_asset):
    market_asset.last_price = Decimal("1")
    await session.commit()
    await _buy(session, test_workspace, market_asset, "1000", "480", date(2026, 1, 1))
    await _add_split(session, test_workspace, market_asset, 1000, 1, date(2026, 2, 1))
    await _add_split(session, test_workspace, market_asset, 1, 1_000_000, date(2026, 3, 1))
    reverse = next(
        tx for tx in await _ledger(session, test_workspace, market_asset) if tx.old_units == 1000
    )

    await _too_large(asset_transaction_service.delete_transaction(session, reverse.id, test_workspace.id))

    assert len(await _ledger(session, test_workspace, market_asset)) == 3


@pytest.mark.asyncio
async def test_a_reverse_split_that_lifts_the_average_past_its_column_is_refused(session, test_workspace, market_asset):
    market_asset.last_price = Decimal("0.0001")
    await session.commit()
    # Numeric(38, 18) holds an average below 10^20: 10^15 a unit becomes 10^21.
    await _buy(session, test_workspace, market_asset, "0.001", "1000000000000000", date(2026, 1, 1))

    await _too_large(_add_split(session, test_workspace, market_asset, 1_000_000, 1, date(2026, 2, 1)))

    assert len(await _ledger(session, test_workspace, market_asset)) == 1


@pytest.mark.asyncio
async def test_a_buy_that_wont_fit_is_refused_without_any_split(session, test_workspace, market_asset):
    market_asset.last_price = Decimal("1")
    await session.commit()

    await _too_large(_buy(session, test_workspace, market_asset, "2000000000", "1", date(2026, 1, 1)))

    assert await _ledger(session, test_workspace, market_asset) == []


@pytest.mark.asyncio
async def test_a_buy_that_costs_more_than_its_column_holds_is_refused(
    session: AsyncSession, test_workspace: Workspace, market_asset: Asset
) -> None:
    market_asset.last_price = Decimal("1")
    await session.commit()

    await _too_large(_buy(session, test_workspace, market_asset, "1000", "10000000000", date(2026, 1, 1)))

    assert await _ledger(session, test_workspace, market_asset) == []


@pytest.mark.asyncio
async def test_a_sale_that_gains_more_than_its_column_holds_is_refused(
    session: AsyncSession, test_workspace: Workspace, market_asset: Asset
) -> None:
    market_asset.last_price = Decimal("1")
    await session.commit()
    await _buy(session, test_workspace, market_asset, "1", "1", date(2026, 1, 1))

    await _too_large(_sell(session, test_workspace, market_asset, "1", "20000000000000000", date(2026, 2, 1)))

    assert len(await _ledger(session, test_workspace, market_asset)) == 1


# A split recorded before the feed catches up: the cached quote is per pre-split
# unit, so a recompute must not store it as today's price for the new quantity.

_QUOTED_AT = datetime(2020, 1, 1, 12, 0, tzinfo=timezone.utc)


async def _holding_quoted_yesterday(session, workspace, asset):
    """3 units valued at the 500 quoted yesterday, with nothing stored for today."""
    today = app_today()
    yesterday = today - timedelta(days=1)
    asset.last_price = Decimal("500")
    await session.commit()
    await _buy(session, workspace, asset, "3", "485", today - timedelta(days=30))
    await session.execute(delete(AssetValue).where(AssetValue.asset_id == asset.id))
    session.add(AssetValue(
        asset_id=asset.id, workspace_id=workspace.id, amount=Decimal("1500"),
        price=Decimal("500"), date=yesterday, source="sync",
    ))
    quoted_at = datetime.combine(yesterday, time(12), tzinfo=app_timezone())
    asset.last_price_at = quoted_at
    await session.commit()
    return quoted_at


async def _today_value(session, asset) -> Optional[AssetValue]:
    return (
        await session.execute(
            select(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date == app_today())
        )
    ).scalar_one_or_none()


async def _trend(session, workspace, asset) -> dict[str, float]:
    points = await asset_service.get_asset_value_trend(session, asset.id, workspace.id)
    assert points is not None
    return {p["date"]: p["amount"] for p in points}


@pytest.mark.asyncio
async def test_a_split_after_the_last_quote_stores_no_price_for_today(session, test_workspace, market_asset):
    quoted_at = await _holding_quoted_yesterday(session, test_workspace, market_asset)

    read = await _add_split(session, test_workspace, market_asset, 1, 100, app_today())

    assert read is not None
    assert read.units == 300
    assert await _today_value(session, market_asset) is None
    await session.refresh(market_asset)
    assert market_asset.last_price == Decimal("500")
    assert market_asset.last_price_at.replace(tzinfo=None) == quoted_at.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_the_chart_stays_level_until_the_refresh_after_a_split(session, test_workspace, market_asset):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()

    await _add_split(session, test_workspace, market_asset, 1, 100, today)

    trend = await _trend(session, test_workspace, market_asset)
    assert trend[(today - timedelta(days=1)).isoformat()] == pytest.approx(1500)
    assert trend[today.isoformat()] == pytest.approx(1500)

    await asset_service._apply_price_to_asset(session, market_asset, Decimal("5.05"))
    await session.commit()

    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.price == Decimal("5.05")
    assert stored.amount == pytest.approx(Decimal("1515"))
    trend = await _trend(session, test_workspace, market_asset)
    assert trend[today.isoformat()] == pytest.approx(1515)


@pytest.mark.asyncio
async def test_a_trade_after_a_split_waits_for_the_refresh_too(session, test_workspace, market_asset):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()
    await _add_split(session, test_workspace, market_asset, 1, 100, today)

    read = await _buy(session, test_workspace, market_asset, "100", "5", today)

    assert read is not None
    assert read.units == 400
    assert await _today_value(session, market_asset) is None
    await session.refresh(market_asset)
    assert market_asset.last_price == Decimal("500")  # never scaled by a recompute
    assert (await _trend(session, test_workspace, market_asset))[today.isoformat()] == pytest.approx(2000)


@pytest.mark.asyncio
async def test_a_trade_after_the_refresh_values_today_at_the_new_quote(session, test_workspace, market_asset):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()
    await _add_split(session, test_workspace, market_asset, 1, 100, today)
    await asset_service._apply_price_to_asset(session, market_asset, Decimal("5"))
    await session.commit()

    await _buy(session, test_workspace, market_asset, "100", "5", today)

    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.price == Decimal("5")
    assert stored.amount == pytest.approx(Decimal("2000"))


@pytest.mark.asyncio
async def test_deleting_the_split_values_today_at_the_quote_again(session, test_workspace, market_asset):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    await _add_split(session, test_workspace, market_asset, 1, 100, app_today())
    split = next(tx for tx in await _ledger(session, test_workspace, market_asset) if tx.kind == "split")

    read = await asset_transaction_service.delete_transaction(session, split.id, test_workspace.id)

    assert read is not None
    assert read.units == 3
    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.price == Decimal("500")
    assert stored.amount == pytest.approx(Decimal("1500"))


class _DatedCloses(_FakeProvider):
    """A batch feed that says which trading day each close is from."""

    def __init__(self, closes: dict[str, LatestClose]):
        super().__init__({s: _quote(s, float(c.price)) for s, c in closes.items()})
        self._closes = closes

    async def get_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        return {s.upper(): self._closes.get(s.upper()) for s in symbols}


class _SplitDuringTheFallback(_FakeProvider):
    """A feed that records a split while the sweep waits on another symbol."""

    def __init__(
        self,
        *,
        closes: dict[str, LatestClose],
        quotes: dict[str, MarketSymbolQuote],
        session: AsyncSession,
        workspace,
        asset: Asset,
        split_on: date,
    ) -> None:
        super().__init__(quotes)
        self._closes = closes
        self._session = session
        self._workspace = workspace
        self._asset = asset
        self._split_on = split_on

    async def get_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        return {s.upper(): self._closes.get(s.upper()) for s in symbols}

    async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
        # The editor records the split while this fallback quote is in flight,
        # after the batch answered and before the sweep takes its locks.
        await _add_split(self._session, self._workspace, self._asset, 1, 2, self._split_on)
        return await super().get_quote(symbol)


@pytest.mark.asyncio
async def test_the_refresh_skips_a_close_from_before_the_split(session, test_workspace, market_asset):
    # Issue #1357: before the market opens on the split day, the feed's latest
    # close is yesterday's, per pre-split unit.
    quoted_at = await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()
    await _add_split(session, test_workspace, market_asset, 1, 100, today)
    feed = _DatedCloses({"PETR4.SA": LatestClose(Decimal("500"), today - timedelta(days=1))})

    result = await asset_service.refresh_all_market_prices(session, market_provider=feed)

    assert result == {"refreshed": 0, "skipped": 1, "rate_limited": 0}
    assert await _today_value(session, market_asset) is None
    await session.refresh(market_asset)
    assert market_asset.last_price == Decimal("500")
    assert market_asset.last_price_at.replace(tzinfo=None) == quoted_at.replace(tzinfo=None)
    assert (await _trend(session, test_workspace, market_asset))[today.isoformat()] == pytest.approx(1500)


@pytest.mark.asyncio
async def test_the_refresh_stores_a_close_from_the_split_day(session, test_workspace, market_asset):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()
    await _add_split(session, test_workspace, market_asset, 1, 100, today)
    feed = _DatedCloses({"PETR4.SA": LatestClose(Decimal("5.05"), today)})

    result = await asset_service.refresh_all_market_prices(session, market_provider=feed)

    assert result == {"refreshed": 1, "skipped": 0, "rate_limited": 0}
    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.price == Decimal("5.05")
    assert stored.amount == pytest.approx(Decimal("1515"))


@pytest.mark.asyncio
async def test_the_refresh_stores_an_older_close_when_no_split_followed(session, test_workspace, market_asset):
    # A weekend or holiday close is still the latest price when no split came after it.
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()
    await _add_split(session, test_workspace, market_asset, 1, 100, today - timedelta(days=10))
    feed = _DatedCloses({"PETR4.SA": LatestClose(Decimal("5.10"), today - timedelta(days=3))})

    result = await asset_service.refresh_all_market_prices(session, market_provider=feed)

    assert result["refreshed"] == 1
    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.amount == pytest.approx(Decimal("1530"))


@pytest.mark.asyncio
async def test_the_refresh_reads_split_dates_after_locking_the_holdings(
    session, test_workspace, test_user, market_asset
):
    # The split lands during the sweep, not before it: the batch answered with
    # yesterday's close and the editor recorded the split while another
    # symbol's fallback quote was pending. Read before the locks, the split
    # dates would miss it and the pre-split close would be stored for the
    # units after the split.
    quoted_at = await _holding_quoted_yesterday(session, test_workspace, market_asset)
    other = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Vale", type="stock", currency="BRL",
        valuation_method="market_price", ticker="VALE3.SA",
        last_price=Decimal("60"),
    )
    session.add(other)
    await session.commit()

    today = app_today()
    feed = _SplitDuringTheFallback(
        closes={"PETR4.SA": LatestClose(Decimal("500"), today - timedelta(days=1))},
        quotes={"VALE3.SA": _quote("VALE3.SA", 61.0)},
        session=session, workspace=test_workspace, asset=market_asset, split_on=today,
    )

    result = await asset_service.refresh_all_market_prices(
        session, market_provider=feed, workspace_id=test_workspace.id
    )

    # The split holding keeps yesterday's quote instead of today's pre-split
    # close valued over the units after the split...
    assert result == {"refreshed": 1, "skipped": 1, "rate_limited": 0}
    assert await _today_value(session, market_asset) is None
    await session.refresh(market_asset)
    assert market_asset.last_price == Decimal("500")
    assert market_asset.last_price_at.replace(tzinfo=None) == quoted_at.replace(tzinfo=None)
    assert (await _trend(session, test_workspace, market_asset))[today.isoformat()] == pytest.approx(1500)
    # ...and the holding that needed the fallback still gets its quote.
    await session.refresh(other)
    assert other.last_price == Decimal("61")


class _QuoteWithoutBatch(_FakeProvider):
    """A feed whose batch misses every symbol, so the sweep falls back to quotes."""

    async def get_latest_prices(self, symbols: list[str]) -> dict[str, Optional[Decimal]]:
        return {}


class _DatedClosesAndLiveQuote(_FakeProvider):
    """A live quote with no day, and a batch close that says its day."""

    def __init__(self, quote: MarketSymbolQuote, close: Optional[LatestClose]):
        super().__init__({quote.symbol.upper(): quote})
        self._close = close
        self.close_calls = 0

    async def get_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        self.close_calls += 1
        return {s.upper(): self._close for s in symbols}


class _ClosesThatFail(_DatedClosesAndLiveQuote):
    """A feed whose latest-close lookup raises, as a provider outage does."""

    def __init__(self, quote: MarketSymbolQuote, error: Exception):
        super().__init__(quote, None)
        self._error = error

    async def get_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        self.close_calls += 1
        raise self._error


# The split-day guard from issue #1357 covered only the batch close. The per-row
# refresh, the sweep's per-asset fallback and recording the split itself
# still stored the previous session's close for the units after the split.


@pytest.mark.asyncio
async def test_the_single_refresh_skips_a_close_from_before_the_split(session, test_workspace, market_asset):
    quoted_at = await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()
    await _add_split(session, test_workspace, market_asset, 1, 100, today)
    feed = _DatedClosesAndLiveQuote(
        _quote("PETR4.SA", 500.0), LatestClose(Decimal("500"), today - timedelta(days=1))
    )

    ok = await asset_service.refresh_market_price_asset(session, market_asset, market_provider=feed)
    await session.commit()

    assert ok is False
    assert await _today_value(session, market_asset) is None
    await session.refresh(market_asset)
    assert market_asset.last_price == Decimal("500")
    assert market_asset.last_price_at.replace(tzinfo=None) == quoted_at.replace(tzinfo=None)
    assert (await _trend(session, test_workspace, market_asset))[today.isoformat()] == pytest.approx(1500)


@pytest.mark.asyncio
async def test_the_single_refresh_skips_when_the_close_has_no_day(session, test_workspace, market_asset):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    await _add_split(session, test_workspace, market_asset, 1, 100, app_today())
    feed = _DatedClosesAndLiveQuote(_quote("PETR4.SA", 500.0), LatestClose(Decimal("500"), None))

    ok = await asset_service.refresh_market_price_asset(session, market_asset, market_provider=feed)

    assert ok is False
    assert await _today_value(session, market_asset) is None


@pytest.mark.asyncio
async def test_the_single_refresh_survives_a_failed_close_lookup(session, test_workspace, market_asset):
    quoted_at = await _holding_quoted_yesterday(session, test_workspace, market_asset)
    await _add_split(session, test_workspace, market_asset, 1, 100, app_today())
    feed = _ClosesThatFail(_quote("PETR4.SA", 5.05), RuntimeError("upstream down"))

    ok = await asset_service.refresh_market_price_asset(session, market_asset, market_provider=feed)

    assert ok is False
    assert await _today_value(session, market_asset) is None
    await session.refresh(market_asset)
    assert market_asset.last_price == Decimal("500")
    assert market_asset.last_price_at.replace(tzinfo=None) == quoted_at.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_the_single_refresh_still_reports_a_rate_limited_close_lookup(
    session, test_workspace, market_asset
):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    await _add_split(session, test_workspace, market_asset, 1, 100, app_today())
    feed = _ClosesThatFail(_quote("PETR4.SA", 5.05), MarketPriceRateLimitedError("slow down"))

    with pytest.raises(MarketPriceRateLimitedError):
        await asset_service.refresh_market_price_asset(session, market_asset, market_provider=feed)

    assert await _today_value(session, market_asset) is None


@pytest.mark.asyncio
async def test_the_single_refresh_stores_the_validated_close_price_on_the_split_day(
    session, test_workspace, market_asset
):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()
    await _add_split(session, test_workspace, market_asset, 1, 100, today)
    feed = _DatedClosesAndLiveQuote(_quote("PETR4.SA", 5.05), LatestClose(Decimal("5.02"), today))

    ok = await asset_service.refresh_market_price_asset(session, market_asset, market_provider=feed)
    await session.commit()

    assert ok is True
    # The dated close is the observation whose day passed the split guard, so
    # its price is the one stored: the live quote has no trading day and may
    # still be the previous session's pre-split close.
    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.price == Decimal("5.02")
    assert stored.amount == pytest.approx(Decimal("1506"))


@pytest.mark.asyncio
async def test_the_single_refresh_asks_no_close_after_an_old_split(session, test_workspace, market_asset):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    await _add_split(session, test_workspace, market_asset, 1, 100, app_today() - timedelta(days=10))
    feed = _DatedClosesAndLiveQuote(_quote("PETR4.SA", 5.10), None)

    ok = await asset_service.refresh_market_price_asset(session, market_asset, market_provider=feed)
    await session.commit()

    assert ok is True
    assert feed.close_calls == 0
    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.amount == pytest.approx(Decimal("1530"))


@pytest.mark.asyncio
async def test_the_refresh_fallback_skips_a_quote_on_the_split_day(session, test_workspace, market_asset):
    quoted_at = await _holding_quoted_yesterday(session, test_workspace, market_asset)
    await _add_split(session, test_workspace, market_asset, 1, 100, app_today())
    feed = _QuoteWithoutBatch({"PETR4.SA": _quote("PETR4.SA", 500.0)})

    result = await asset_service.refresh_all_market_prices(session, market_provider=feed)

    assert result == {"refreshed": 0, "skipped": 1, "rate_limited": 0}
    assert await _today_value(session, market_asset) is None
    await session.refresh(market_asset)
    assert market_asset.last_price_at.replace(tzinfo=None) == quoted_at.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_the_refresh_fallback_still_quotes_after_an_old_split(session, test_workspace, market_asset):
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    await _add_split(session, test_workspace, market_asset, 1, 100, app_today() - timedelta(days=10))
    feed = _QuoteWithoutBatch({"PETR4.SA": _quote("PETR4.SA", 5.10)})

    result = await asset_service.refresh_all_market_prices(session, market_provider=feed)

    assert result == {"refreshed": 1, "skipped": 0, "rate_limited": 0}
    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.amount == pytest.approx(Decimal("1530"))


@pytest.mark.asyncio
async def test_a_split_recorded_the_day_it_was_quoted_keeps_today_at_the_old_value(
    session, test_workspace, market_asset
):
    # The morning sweep stored the previous session's close under today; the
    # split recorded later that day must not multiply it by the new units.
    await _holding_quoted_yesterday(session, test_workspace, market_asset)
    today = app_today()
    market_asset.last_price_at = datetime.combine(today, time.min, tzinfo=app_timezone())
    session.add(AssetValue(
        asset_id=market_asset.id, workspace_id=test_workspace.id, amount=Decimal("1500"),
        price=Decimal("500"), date=today, source="sync",
    ))
    await session.commit()

    read = await _add_split(session, test_workspace, market_asset, 1, 100, today)

    assert read is not None
    assert read.units == 300
    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.amount == pytest.approx(Decimal("1500"))


@pytest.mark.asyncio
async def test_a_trade_without_splits_updates_today_but_not_the_quote_time(session, test_workspace, market_asset):
    quoted_at = await _holding_quoted_yesterday(session, test_workspace, market_asset)

    await _buy(session, test_workspace, market_asset, "1", "490", app_today())

    stored = await _today_value(session, market_asset)
    assert stored is not None
    assert stored.price == Decimal("500")
    assert stored.amount == pytest.approx(Decimal("2000"))
    await session.refresh(market_asset)
    assert market_asset.last_price_at.replace(tzinfo=None) == quoted_at.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_a_quote_from_before_a_split_doesnt_count_towards_the_size_limit(session, test_workspace, market_asset):
    # 3,000,000 units at the old 500 would be 1.5 billion, but that value is never stored.
    await _holding_quoted_yesterday(session, test_workspace, market_asset)

    read = await _add_split(session, test_workspace, market_asset, 1, 1_000_000, app_today())

    assert read is not None
    assert read.units == 3_000_000


@pytest.mark.parametrize(
    ("quoted_at", "split_on", "recorded_at", "predates"),
    [
        (_QUOTED_AT, date(2020, 1, 2), None, True),
        (_QUOTED_AT, date(2019, 12, 31), None, False),
        # Quoted on the split day before the split was recorded: possibly the
        # previous session's close.
        (_QUOTED_AT, date(2020, 1, 1), None, True),
        (_QUOTED_AT, date(2020, 1, 1), _QUOTED_AT + timedelta(hours=1), True),
        # Quoted after the split was recorded: the refresh checked its session.
        (_QUOTED_AT, date(2020, 1, 1), _QUOTED_AT - timedelta(hours=1), False),
        # 23:30 UTC on Jan 1 is already Jan 2 in Madrid, so it is a split-day
        # quote, newer than a split recorded at 23:00 UTC.
        (
            datetime(2020, 1, 1, 23, 30, tzinfo=timezone.utc), date(2020, 1, 2),
            datetime(2020, 1, 1, 23, 0, tzinfo=timezone.utc), False,
        ),
        (
            datetime(2020, 1, 1, 22, 30, tzinfo=timezone.utc), date(2020, 1, 2),
            datetime(2020, 1, 1, 22, 0, tzinfo=timezone.utc), True,
        ),
        (None, date(2020, 1, 2), None, False),
    ],
)
def test_quote_predates_a_split_reads_the_workspace_calendar(quoted_at, split_on, recorded_at, predates):
    asset = Asset(last_price_at=quoted_at)
    split = _split(1, 2, split_on)
    split.created_at = recorded_at
    ledger = [_tx("buy", "1", "10", date(2019, 1, 1)), split]
    with use_resolved_timezone(ZoneInfo("Europe/Madrid")):
        assert asset_transaction_service._quote_predates_a_split(asset, ledger) is predates


# Issue #944: a split is a ledger entry, and the chart values a day as the
# quantity held then times the price stored for that day. That only adds up
# while the stored prices are the ones quoted at the time, so no path may
# backfill history from a provider series (it would arrive adjusted for splits
# and break the product). Today's quote is the only price any path stores; past
# trades keep their own price in the ledger.


async def _stored_price_dates(session: AsyncSession, ticker: str) -> set[date]:
    rows = await session.execute(
        select(AssetValue.date)
        .join(Asset, Asset.id == AssetValue.asset_id)
        .where(Asset.ticker == ticker, AssetValue.price.is_not(None))
    )
    return set(rows.scalars().all())


@pytest.mark.asyncio
async def test_buying_into_a_holding_does_not_backfill_price_history(
    session, test_workspace, test_user
):
    provider = _FakeProvider({"ITUB4.SA": _quote("ITUB4.SA", 30.0)})
    await asset_transaction_service.buy_into_holding(
        session, test_workspace.id, test_user.id,
        AssetBuyCreate(
            ticker="ITUB4.SA", quantity=Decimal("10"), price=Decimal("28"),
            date=app_today() - timedelta(days=200),
        ),
        market_provider=provider,
    )
    assert await _stored_price_dates(session, "ITUB4.SA") == {app_today()}


@pytest.mark.asyncio
async def test_importing_old_orders_does_not_backfill_price_history(
    session, test_workspace, test_user
):
    orders, errors, _, _ = asset_import_service.parse_orders_csv(
        "\n".join([
            "ticker,date,quantity,price",
            f"ITUB4.SA,{(app_today() - timedelta(days=200)).isoformat()},10,28.00",
            f"ITUB4.SA,{(app_today() - timedelta(days=100)).isoformat()},-4,31.00",
        ]).encode()
    )
    assert errors == []
    wallet = await _wallet(session, test_user, test_workspace, "Brokerage", "taxable")
    summary = await asset_import_service.import_orders(
        session, test_workspace.id, test_user.id, orders,
        group_id=wallet.id,
        market_provider=_FakeProvider({"ITUB4.SA": _quote("ITUB4.SA", 30.0)}),
    )
    assert summary["imported"] == 2
    assert await _stored_price_dates(session, "ITUB4.SA") == {app_today()}


@pytest.mark.asyncio
async def test_creating_a_holding_with_a_past_purchase_does_not_backfill_price_history(
    session, test_workspace, test_user
):
    await asset_service.create_asset(
        session, test_workspace.id, test_user.id,
        AssetCreate(
            name="Itau", type="stock", valuation_method="market_price", ticker="ITUB4.SA",
            units=Decimal("10"), unit_price=Decimal("28"),
            purchase_date=app_today() - timedelta(days=200),
        ),
        market_provider=_FakeProvider({"ITUB4.SA": _quote("ITUB4.SA", 30.0)}),
    )
    assert await _stored_price_dates(session, "ITUB4.SA") == {app_today()}


def test_recompute_dates_each_realized_gain():
    pos = _recompute([
        _tx("buy", "10", "20", date(2026, 1, 1)),
        _tx("sell", "3", "30", date(2026, 2, 1)),
        _tx("sell", "2", "25", date(2027, 3, 1)),
    ])
    assert pos["realized_events"] == [
        (date(2026, 2, 1), Decimal("30")),
        (date(2027, 3, 1), Decimal("10")),
    ]
    assert sum(g for _, g in pos["realized_events"]) == pos["realized_gain"]


async def _wallet(session, test_user, test_workspace, name: str, treatment: str):
    from app.models.asset_group import AssetGroup

    wallet = AssetGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name=name, icon="wallet", color="#0EA5E9", position=0, source="manual",
        tax_treatment=treatment,
    )
    session.add(wallet)
    await session.commit()
    return wallet


async def _sell_at_profit(session, test_workspace, test_user, ticker: str, group_id, when=date(2026, 6, 1)):
    """Buy 10 @ 20 then sell 5 @ 30 → 50.00 of Realised Gain."""
    provider = _FakeProvider({ticker: _quote(ticker, 30.0)})
    holding = await asset_transaction_service.buy_into_holding(
        session, test_workspace.id, test_user.id,
        AssetBuyCreate(
            ticker=ticker, quantity=Decimal("10"), price=Decimal("20"),
            date=date(2026, 1, 1), group_id=group_id,
        ),
        market_provider=provider,
    )
    return await asset_transaction_service.add_transaction(
        session, holding.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("5"), price=Decimal("30"), date=when),
    )


@pytest.mark.asyncio
async def test_roth_profit_is_realised_but_never_reportable(session, test_workspace, test_user):
    roth = await _wallet(session, test_user, test_workspace, "Roth IRA", "roth")
    read = await _sell_at_profit(session, test_workspace, test_user, "PETR4.SA", roth.id)

    # The trade made real money and the performance figure says so...
    assert read is not None and read.realized_gain is not None
    assert round(read.realized_gain, 2) == 50.00

    # ...and none of it reaches a tax calculation.
    totals = await asset_transaction_service.reportable_gain(session, test_workspace.id)
    assert totals["reportable_gain"] == 0.0
    assert totals["non_reportable_gain"] == 50.0


@pytest.mark.asyncio
async def test_taxable_wallet_gain_is_reportable(session, test_workspace, test_user):
    taxable = await _wallet(session, test_user, test_workspace, "Brokerage", "taxable")
    await _sell_at_profit(session, test_workspace, test_user, "VALE3.SA", taxable.id)

    totals = await asset_transaction_service.reportable_gain(session, test_workspace.id)
    assert totals["reportable_gain"] == 50.0
    assert totals["non_reportable_gain"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("treatment", ["traditional", "hsa", "other"])
async def test_only_taxable_is_allowlisted(session, test_workspace, test_user, treatment):
    wallet = await _wallet(session, test_user, test_workspace, treatment, treatment)
    await _sell_at_profit(session, test_workspace, test_user, "ITUB4.SA", wallet.id)

    totals = await asset_transaction_service.reportable_gain(session, test_workspace.id)
    assert totals["reportable_gain"] == 0.0
    assert totals["non_reportable_gain"] == 50.0


@pytest.mark.asyncio
async def test_holding_without_a_wallet_is_not_reportable(session, test_workspace, test_user):
    await _sell_at_profit(session, test_workspace, test_user, "BBAS3.SA", None)

    totals = await asset_transaction_service.reportable_gain(session, test_workspace.id)
    assert totals["reportable_gain"] == 0.0
    assert totals["non_reportable_gain"] == 50.0


@pytest.mark.asyncio
async def test_reportable_gain_bounds_by_sell_date(session, test_workspace, test_user):
    taxable = await _wallet(session, test_user, test_workspace, "Brokerage", "taxable")
    await _sell_at_profit(
        session, test_workspace, test_user, "WEGE3.SA", taxable.id, when=date(2027, 2, 1)
    )

    in_2026 = await asset_transaction_service.reportable_gain(
        session, test_workspace.id, start=date(2026, 1, 1), end=date(2027, 1, 1)
    )
    in_2027 = await asset_transaction_service.reportable_gain(
        session, test_workspace.id, start=date(2027, 1, 1), end=date(2028, 1, 1)
    )
    assert in_2026["reportable_gain"] == 0.0
    assert in_2027["reportable_gain"] == 50.0


@pytest.mark.asyncio
async def test_deleting_a_buy_a_later_sell_needs_is_rejected(
    session, test_workspace, market_asset
):
    """`add` and `update` both refuse a ledger that goes negative; `delete`
    used to let one through, and `_recompute` clamped the shortfall silently
    while booking the gain against units that never left."""
    from fastapi import HTTPException

    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("8"), price=Decimal("30"), date=date(2026, 2, 1)),
    )
    txs = await asset_transaction_service.list_asset_transactions(
        session, market_asset.id, test_workspace.id
    )
    assert txs is not None
    buy = next(t for t in txs if t.kind == "buy")

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.delete_transaction(
            session, buy.id, test_workspace.id
        )
    assert exc.value.status_code == 422

    remaining = await asset_transaction_service.list_asset_transactions(
        session, market_asset.id, test_workspace.id
    )
    assert remaining is not None
    assert len(remaining) == 2


@pytest.mark.asyncio
async def test_deleting_the_sell_first_then_the_buy_is_allowed(
    session, test_workspace, market_asset
):
    """The refusal is about the resulting ledger, not about deletion."""
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="buy", quantity=Decimal("10"), price=Decimal("20"), date=date(2026, 1, 1)),
    )
    await asset_transaction_service.add_transaction(
        session, market_asset.id, test_workspace.id,
        AssetTransactionCreate(kind="sell", quantity=Decimal("8"), price=Decimal("30"), date=date(2026, 2, 1)),
    )
    txs = await asset_transaction_service.list_asset_transactions(
        session, market_asset.id, test_workspace.id
    )
    assert txs is not None
    for kind in ("sell", "buy"):
        tx = next(t for t in txs if t.kind == kind)
        await asset_transaction_service.delete_transaction(session, tx.id, test_workspace.id)

    remaining = await asset_transaction_service.list_asset_transactions(
        session, market_asset.id, test_workspace.id
    )
    assert remaining == []


# ---------------------------------------------------------------------------
# Option contracts: the hundred-share multiplier and written positions
# ---------------------------------------------------------------------------

def test_a_contract_is_a_hundred_shares():
    # NVDA 1/17/2025 Call $140: bought 2 at $4.00 for $800.06, sold one at a
    # time at $4.66 for $465.94 each. The broker booked $131.82.
    pos = _recompute([
        _tx("buy", "2", "4.00", date(2024, 12, 17), fee="0.06"),
        _tx("sell", "1", "4.66", date(2024, 12, 19), fee="0.06"),
        _tx("sell", "1", "4.66", date(2024, 12, 19), fee="0.06"),
    ], asset_type="option")
    assert pos["realized_gain"] == Decimal("131.82")
    # Per contract, not per share — `cost_basis = average_price × quantity` is
    # what the read surface is built on, so the average carries the multiplier.
    assert pos["average_price"] is None
    assert pos["units"] == Decimal("0")


def test_the_multiplier_does_not_reach_a_stock():
    """The same ledger typed `stock` is two shares, not two contracts — and
    not the contract figure over a hundred either, because a fee is the same
    number of dollars whichever instrument paid it."""
    ledger = [
        _tx("buy", "2", "4.00", date(2024, 12, 17), fee="0.06"),
        _tx("sell", "1", "4.66", date(2024, 12, 19), fee="0.06"),
        _tx("sell", "1", "4.66", date(2024, 12, 19), fee="0.06"),
    ]
    assert _recompute(ledger, asset_type="stock")["realized_gain"] == Decimal("1.14")
    # And an unstated class is a share, which is what leaves every holding
    # already on the ledger exactly where it was.
    assert _recompute(ledger)["realized_gain"] == Decimal("1.14")


def test_an_open_contract_averages_per_contract():
    pos = _recompute([_tx("buy", "2", "4.00", date(2024, 12, 17), fee="0.06")], asset_type="option")
    assert pos["units"] == Decimal("2")
    assert pos["average_price"] == Decimal("400.03")
    assert pos["cost_basis"] == Decimal("800.06")


def test_expiring_worthless_realises_the_whole_premium():
    # F 6/12/2026 Call $20: six contracts at $0.15 that ran out of time. The
    # expiry is an ordinary sell at nothing, so the premium is the loss.
    pos = _recompute([
        _tx("buy", "6", "0.15", date(2026, 5, 29), fee="0.24"),
        _tx("sell", "6", "0", date(2026, 6, 12)),
    ], asset_type="option")
    assert pos["realized_gain"] == Decimal("-90.24")
    assert pos["units"] == Decimal("0")


def test_a_written_contract_opens_for_a_credit():
    """Selling a contract nobody bought is writing it: the position goes
    negative and the basis is the premium received, not a cost."""
    pos = _recompute([_tx("sell", "1", "4.00", date(2026, 1, 2), fee="0.03")], asset_type="option")
    assert pos["units"] == Decimal("-1")
    assert pos["cost_basis"] == Decimal("-399.97")
    # A magnitude either way: the premium per contract, as the average of a
    # bought contract is its cost per contract.
    assert pos["average_price"] == Decimal("399.97")
    # Premium received is not income at receipt — nothing is realised until the
    # contract is bought back or expires.
    assert pos["realized_gain"] == Decimal("0")


def test_buying_a_written_contract_back_cheaper_is_the_gain():
    pos = _recompute([
        _tx("sell", "1", "4.00", date(2026, 1, 2), fee="0.03"),
        _tx("buy", "1", "1.00", date(2026, 2, 2), fee="0.02"),
    ], asset_type="option")
    assert pos["realized_gain"] == Decimal("299.95")
    assert pos["units"] == Decimal("0")


def test_a_written_contract_that_expires_keeps_the_whole_premium():
    pos = _recompute([
        _tx("sell", "2", "1.10", date(2026, 1, 2), fee="0.04"),
        _tx("buy", "2", "0", date(2026, 2, 20)),
    ], asset_type="option")
    assert pos["realized_gain"] == Decimal("219.96")
    assert pos["units"] == Decimal("0")


def test_a_stock_still_cannot_go_short():
    """The clamp `_recompute` has always applied stays put for everything that
    is not a contract — an over-sell holds the position at zero."""
    pos = _recompute([_tx("sell", "5", "100", date(2026, 1, 2))])
    assert pos["units"] == Decimal("0")
    assert pos["cost_basis"] == Decimal("0")


def test_selling_through_flat_turns_a_contract_around():
    pos = _recompute([
        _tx("buy", "1", "2.00", date(2026, 1, 2)),
        _tx("sell", "3", "3.00", date(2026, 2, 2)),
    ], asset_type="option")
    # One contract closed at a 100 gain, two written for 600 of premium.
    assert pos["realized_gain"] == Decimal("100")
    assert pos["units"] == Decimal("-2")
    assert pos["cost_basis"] == Decimal("-600")


def test_a_year_of_contracts_nets_what_the_broker_reported():
    """Six real round trips, netting the $691.04 the broker's own history
    shows: $261.66 in 2024, $519.62 in 2025, and the $90.24 that expired."""
    ledgers = [
        [_tx("buy", "2", "4.00", date(2024, 12, 17), fee="0.06"),
         _tx("sell", "1", "4.66", date(2024, 12, 19), fee="0.06"),
         _tx("sell", "1", "4.66", date(2024, 12, 19), fee="0.06")],
        [_tx("buy", "2", "1.25", date(2024, 12, 20), fee="0.06"),
         _tx("sell", "1", "1.90", date(2024, 12, 23), fee="0.05"),
         _tx("sell", "1", "1.90", date(2024, 12, 23), fee="0.05")],
        [_tx("buy", "1", "9.00", date(2024, 12, 23), fee="0.03"),
         _tx("sell", "1", "12.00", date(2025, 1, 6), fee="0.08")],
        [_tx("buy", "1", "2.70", date(2024, 12, 27), fee="0.03"),
         _tx("sell", "1", "3.50", date(2025, 1, 6), fee="0.05")],
        [_tx("buy", "2", "1.45", date(2025, 1, 13), fee="0.08"),
         _tx("sell", "2", "2.15", date(2025, 1, 14), fee="0.11")],
        [_tx("buy", "6", "0.15", date(2026, 5, 29), fee="0.24"),
         _tx("sell", "6", "0", date(2026, 6, 12))],
    ]
    by_year: dict[int, Decimal] = {}
    for ledger in ledgers:
        for when, gain in _recompute(ledger, asset_type="option")["realized_events"]:
            by_year[when.year] = by_year.get(when.year, Decimal("0")) + gain
    assert by_year == {
        2024: Decimal("261.66"), 2025: Decimal("519.62"), 2026: Decimal("-90.24"),
    }
    assert sum(by_year.values()) == Decimal("691.04")


@pytest_asyncio.fixture
async def contract(session: AsyncSession, test_user: User, test_workspace) -> Asset:
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="TSM 1/17/2025 Call $210.00", type="option", currency="USD",
        valuation_method="market_price", ticker="TSM250117C00210000",
        last_price=Decimal("12.00"),
    )
    session.add(asset)
    await session.commit()
    await session.refresh(asset)
    return asset


@pytest.mark.asyncio
async def test_writing_a_contract_is_allowed_where_an_over_sell_is_not(
    session, test_workspace, contract, market_asset
):
    from fastapi import HTTPException

    read = await asset_transaction_service.add_transaction(
        session, contract.id, test_workspace.id,
        AssetTransactionCreate(
            kind="sell", quantity=Decimal("1"), price=Decimal("4.00"), date=date(2026, 1, 2)
        ),
    )
    assert read is not None and read.units == -1.0

    with pytest.raises(HTTPException) as exc:
        await asset_transaction_service.add_transaction(
            session, market_asset.id, test_workspace.id,
            AssetTransactionCreate(
                kind="sell", quantity=Decimal("1"), price=Decimal("30"), date=date(2026, 1, 2)
            ),
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_a_contract_closed_in_january_is_the_new_years_gain(
    session, test_workspace, test_user, contract
):
    """Opened in December, closed in January: the whole $299.89 falls in the
    year the sell landed in, not the year the buy did."""
    taxable = await _wallet(session, test_user, test_workspace, "Brokerage", "taxable")
    contract.group_id = taxable.id
    await session.commit()

    await asset_transaction_service.add_transaction(
        session, contract.id, test_workspace.id,
        AssetTransactionCreate(
            kind="buy", quantity=Decimal("1"), price=Decimal("9.00"),
            fee=Decimal("0.03"), date=date(2024, 12, 23),
        ),
    )
    await asset_transaction_service.add_transaction(
        session, contract.id, test_workspace.id,
        AssetTransactionCreate(
            kind="sell", quantity=Decimal("1"), price=Decimal("12.00"),
            fee=Decimal("0.08"), date=date(2025, 1, 6),
        ),
    )

    from_2025 = await asset_transaction_service.reportable_gain(
        session, test_workspace.id, start=date(2025, 1, 1)
    )
    before_2025 = await asset_transaction_service.reportable_gain(
        session, test_workspace.id, end=date(2025, 1, 1)
    )
    assert from_2025["reportable_gain"] == 299.89
    assert before_2025["reportable_gain"] == 0.0
