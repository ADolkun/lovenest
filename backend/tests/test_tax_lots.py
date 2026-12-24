"""Tests for Tax Lots, Holding Period and the realised gain split (#65).

The pure section covers the boundary that decides what a sale costs — one year
exactly, one day either side, and the leap-year anniversary — plus FIFO lot
matching and partial sales. The service section covers the tax-character gate.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services.asset_transaction_service import _recompute
from app.services.tax_lots import (
    _serialise,
    asset_tax_lots,
    build_lots,
    days_until_long_term,
    is_long_term,
    long_term_on,
)


def _tx(kind: str, qty: str, price: str, d: date, fee: str = "0") -> AssetTransaction:
    return AssetTransaction(
        id=uuid.uuid4(),
        asset_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=kind,
        quantity=Decimal(qty),
        price=Decimal(price),
        fee=Decimal(fee),
        date=d,
    )


@pytest.mark.parametrize(("acquired", "period"), [("2023-01-01", "long"), ("2025-01-01", "short"), (None, None)])
@pytest.mark.parametrize("sold", [False, True])
def test_movement_period_totals_and_gains_preserve_exact_quantities(acquired, period, sold) -> None:
    quantity = "12345678901234567890.123456789012345678"
    received = AssetTransaction(
        id=uuid.uuid4(),
        kind="move_in",
        quantity=Decimal(quantity),
        price=None,
        fee=Decimal(0),
        date=date(2025, 2, 3),
        movement={
            "performance_basis": "0",
            "lots": [
                {
                    "lot_id": "synthetic-source-fragment",
                    "root_transaction_id": str(uuid.uuid4()),
                    "quantity": quantity,
                    "acquisition_cost": "0",
                    "acquired": acquired,
                    "lineage": [],
                    "missing_links": [],
                }
            ],
        },
    )
    transactions = [received]
    if sold:
        transactions.append(_tx("sell", quantity, "1", date(2025, 3, 1)))
    result = _serialise(build_lots(transactions, as_of=date(2025, 3, 1)))
    scope = result["sales"][0] if sold else result
    assert Decimal(scope["long_quantity"]) == (Decimal(quantity) if period == "long" else 0)
    assert Decimal(scope["short_quantity"]) == (Decimal(quantity) if period == "short" else 0)
    if sold:
        assert Decimal(scope["gain"]) == Decimal(quantity)
        for term in ("long", "short"):
            assert (
                scope[f"{term}_gain"] is None
                if period is None
                else Decimal(scope[f"{term}_gain"]) == (Decimal(quantity) if period == term else 0)
            )
    else:
        assert Decimal(result["known_basis_quantity"]) == Decimal(quantity)


# ---------------------------------------------------------------------------
# Holding period boundary (no DB)
# ---------------------------------------------------------------------------


def test_exactly_one_year_is_long_term() -> None:
    assert is_long_term(date(2025, 3, 10), date(2026, 3, 10)) is True


def test_one_day_short_of_a_year_is_short_term() -> None:
    assert is_long_term(date(2025, 3, 10), date(2026, 3, 9)) is False


def test_the_day_after_the_anniversary_is_still_long_term() -> None:
    assert is_long_term(date(2025, 3, 10), date(2026, 3, 11)) is True


def test_leap_day_lot_turns_long_on_the_first_of_march() -> None:
    # 29 Feb 2024 has no 2025 anniversary; 28 Feb is not yet a full year.
    assert long_term_on(date(2024, 2, 29)) == date(2025, 3, 1)
    assert is_long_term(date(2024, 2, 29), date(2025, 2, 28)) is False
    assert is_long_term(date(2024, 2, 29), date(2025, 3, 1)) is True


def test_leap_year_lengthens_the_wait_by_a_day() -> None:
    # 1 Mar 2023 → 1 Mar 2024 spans 29 Feb, so it is 366 days, not 365.
    assert long_term_on(date(2023, 3, 1)) == date(2024, 3, 1)
    assert days_until_long_term(date(2023, 3, 1), date(2023, 3, 1)) == 366
    assert days_until_long_term(date(2025, 3, 1), date(2025, 3, 1)) == 365


def test_days_until_long_term_is_zero_once_long() -> None:
    assert days_until_long_term(date(2024, 1, 1), date(2025, 1, 1)) == 0
    assert days_until_long_term(date(2024, 1, 1), date(2030, 1, 1)) == 0


# ---------------------------------------------------------------------------
# Open lots (no DB)
# ---------------------------------------------------------------------------


def test_each_buy_is_a_lot_at_its_own_date_and_price() -> None:
    pos = build_lots(
        [_tx("buy", "10", "100", date(2025, 1, 1)), _tx("buy", "5", "110", date(2026, 2, 1))],
        as_of=date(2026, 3, 1),
    )
    assert [(lot["acquired"], lot["quantity"], lot["unit_price"]) for lot in pos["lots"]] == [
        (date(2025, 1, 1), Decimal("10"), Decimal("100")),
        (date(2026, 2, 1), Decimal("5"), Decimal("110")),
    ]


def test_a_fee_lands_in_the_unit_price_of_its_lot() -> None:
    pos = build_lots([_tx("buy", "10", "100", date(2026, 1, 1), fee="20")], as_of=date(2026, 2, 1))
    assert pos["lots"][0]["unit_price"] == Decimal("102")
    assert pos["lots"][0]["cost"] == Decimal("1020")


def test_open_position_is_measured_to_today() -> None:
    buy = date(2025, 6, 1)
    still_short = build_lots([_tx("buy", "10", "100", buy)], as_of=date(2026, 5, 31))
    now_long = build_lots([_tx("buy", "10", "100", buy)], as_of=date(2026, 6, 1))

    assert still_short["lots"][0]["long_term"] is False
    assert still_short["lots"][0]["holding_days"] == 364
    assert still_short["lots"][0]["days_until_long_term"] == 1
    assert now_long["lots"][0]["long_term"] is True
    assert now_long["lots"][0]["days_until_long_term"] == 0


def test_position_splits_its_open_quantity_and_cost_by_holding_period() -> None:
    pos = build_lots(
        [_tx("buy", "10", "100", date(2025, 1, 1)), _tx("buy", "5", "200", date(2026, 2, 1))],
        as_of=date(2026, 3, 1),
    )
    assert pos["long_quantity"] == Decimal("10")
    assert pos["short_quantity"] == Decimal("5")
    assert pos["long_cost"] == Decimal("1000")
    assert pos["short_cost"] == Decimal("1000")


def test_a_holding_with_no_trades_has_no_lots() -> None:
    # A Snapshot Holding: the provider reported a position, not the trades
    # behind it, so Holding Period is unknown rather than short (Lovenest ADR 0002).
    assert build_lots([], as_of=date(2026, 3, 1))["lots"] == []


# ---------------------------------------------------------------------------
# Sales: lot matching, partial sales, holding-period split (no DB)
# ---------------------------------------------------------------------------


def test_a_sale_consumes_the_oldest_lot_first() -> None:
    pos = build_lots(
        [
            _tx("buy", "10", "100", date(2025, 1, 1)),
            _tx("buy", "10", "100", date(2026, 1, 1)),
            _tx("sell", "10", "150", date(2026, 6, 1)),
        ],
        as_of=date(2026, 6, 1),
    )
    # The 2025 lot is gone; what is left is the short-term 2026 lot.
    assert [(lot["acquired"], lot["quantity"]) for lot in pos["lots"]] == [(date(2026, 1, 1), Decimal("10"))]
    assert pos["sales"][0]["long_quantity"] == Decimal("10")
    assert pos["sales"][0]["short_quantity"] == Decimal("0")


def test_a_partial_sale_leaves_the_rest_of_the_lot_open() -> None:
    pos = build_lots(
        [_tx("buy", "10", "100", date(2025, 1, 1)), _tx("sell", "4", "150", date(2026, 6, 1))],
        as_of=date(2026, 6, 1),
    )
    assert [(lot["acquired"], lot["quantity"]) for lot in pos["lots"]] == [(date(2025, 1, 1), Decimal("6"))]
    assert pos["sales"][0]["quantity"] == Decimal("4")


def test_a_sale_spanning_two_lots_splits_the_gain_by_the_quantity_of_each() -> None:
    # 10 @ 100 (long by the sell date) + 10 @ 200 (short) → avg 150.
    # Sell 15 @ 250 → gain (250 - 150) * 15 = 1500, from 10 long + 5 short.
    pos = build_lots(
        [
            _tx("buy", "10", "100", date(2025, 1, 1)),
            _tx("buy", "10", "200", date(2026, 3, 1)),
            _tx("sell", "15", "250", date(2026, 6, 1)),
        ],
        as_of=date(2026, 6, 1),
    )
    sale = pos["sales"][0]
    assert sale["gain"] == Decimal("1500")
    assert (sale["long_quantity"], sale["short_quantity"]) == (Decimal("10"), Decimal("5"))
    assert sale["long_gain"] == Decimal("1000")
    assert sale["short_gain"] == Decimal("500")
    assert pos["realised_long"] == Decimal("1000")
    assert pos["realised_short"] == Decimal("500")


def test_a_sale_is_measured_against_its_own_date_not_today() -> None:
    ledger = [_tx("buy", "10", "100", date(2025, 1, 1)), _tx("sell", "10", "150", date(2025, 12, 31))]
    # Sold one day short of a year — and it stays short-term years later.
    assert build_lots(ledger, as_of=date(2025, 12, 31))["realised_short"] == Decimal("500")
    assert build_lots(ledger, as_of=date(2030, 1, 1))["realised_short"] == Decimal("500")
    assert build_lots(ledger, as_of=date(2030, 1, 1))["realised_long"] == Decimal("0")


def test_the_split_always_sums_back_to_the_ledgers_realised_gain() -> None:
    # An uneven ratio (2 of 3 units long) with a fee, where a per-part
    # rounding would leave the two halves off by a cent.
    ledger = [
        _tx("buy", "2", "10.05", date(2025, 1, 1)),
        _tx("buy", "1", "20.07", date(2026, 1, 1)),
        _tx("sell", "3", "33.33", date(2026, 6, 1), fee="1.37"),
    ]
    pos = build_lots(ledger, as_of=date(2026, 6, 1))
    assert pos["realised_long"] + pos["realised_short"] == _recompute(ledger)["realized_gain"]


def test_a_future_dated_buy_has_been_held_no_time_at_all() -> None:
    pos = build_lots([_tx("buy", "10", "100", date(2026, 9, 1))], as_of=date(2026, 6, 1))
    assert pos["lots"][0]["holding_days"] == 0
    assert pos["lots"][0]["long_term"] is False


def test_a_full_exit_leaves_no_open_lots() -> None:
    pos = build_lots(
        [_tx("buy", "10", "100", date(2025, 1, 1)), _tx("sell", "10", "150", date(2026, 6, 1))],
        as_of=date(2026, 6, 1),
    )
    assert pos["lots"] == []
    assert pos["long_quantity"] == Decimal("0")
    assert pos["realised_long"] == Decimal("500")


def test_a_re_bought_position_lots_from_the_new_buy_date() -> None:
    pos = build_lots(
        [
            _tx("buy", "10", "100", date(2024, 1, 1)),
            _tx("sell", "10", "150", date(2025, 6, 1)),
            _tx("buy", "10", "200", date(2026, 5, 1)),
        ],
        as_of=date(2026, 6, 1),
    )
    assert [(lot["acquired"], lot["long_term"]) for lot in pos["lots"]] == [(date(2026, 5, 1), False)]


def test_the_split_still_sums_after_rounding_to_cents() -> None:
    # An exact 50/50 split of an odd number of cents: rounding each half on its
    # own reports 4.50 + 4.50 against a gain of 9.01.
    ledger = [
        _tx("buy", "1", "10", date(2025, 1, 1)),
        _tx("buy", "1", "20", date(2026, 1, 1)),
        _tx("sell", "2", "20", date(2026, 6, 1), fee="0.99"),
    ]
    body = _serialise(build_lots(ledger, as_of=date(2026, 6, 1)))
    sale = body["sales"][0]
    assert sale["gain"] == 9.01
    assert sale["long_gain"] + sale["short_gain"] == 9.01
    assert body["realised_long"] + body["realised_short"] == 9.01


# ---------------------------------------------------------------------------
# Option contracts: per-contract lots and IRC §1234 (no DB)
# ---------------------------------------------------------------------------


def test_a_lot_of_contracts_is_priced_per_contract() -> None:
    pos = build_lots(
        [_tx("buy", "2", "4.00", date(2024, 12, 17), fee="0.06")],
        as_of=date(2024, 12, 31),
        asset_type="option",
    )
    lot = pos["lots"][0]
    assert lot["quantity"] == Decimal("2")
    assert lot["unit_price"] == Decimal("400.030000")
    assert lot["cost"] == Decimal("800.06")
    assert lot["written"] is False


def test_the_contract_split_still_sums_back_to_the_ledgers_realised_gain() -> None:
    ledger = [
        _tx("buy", "2", "1.25", date(2025, 1, 2), fee="0.06"),
        _tx("buy", "1", "2.05", date(2026, 2, 2), fee="0.03"),
        _tx("sell", "3", "3.10", date(2026, 3, 2), fee="0.11"),
    ]
    pos = build_lots(ledger, as_of=date(2026, 3, 2), asset_type="option")
    sale = pos["sales"][0]
    assert (sale["long_quantity"], sale["short_quantity"]) == (Decimal("2"), Decimal("1"))
    assert pos["realised_long"] + pos["realised_short"] == _recompute(ledger, asset_type="option")["realized_gain"]


def test_a_written_contract_held_over_a_year_is_still_short_term() -> None:
    """IRC §1234: gain or loss on a written option is short-term however long
    the contract was open. Thirteen months would otherwise read as long.
    """
    ledger = [
        _tx("sell", "1", "4.00", date(2025, 1, 2)),
        _tx("buy", "1", "1.00", date(2026, 2, 2)),
    ]
    pos = build_lots(ledger, as_of=date(2026, 2, 2), asset_type="option")
    sale = pos["sales"][0]
    assert sale["gain"] == Decimal("300")
    assert (sale["long_quantity"], sale["short_quantity"]) == (Decimal("0"), Decimal("1"))
    assert (pos["realised_long"], pos["realised_short"]) == (Decimal("0"), Decimal("300"))


def test_a_written_contract_still_open_never_counts_down_to_long() -> None:
    pos = build_lots(
        [_tx("sell", "2", "1.10", date(2025, 1, 2), fee="0.04")],
        as_of=date(2026, 6, 1),
        asset_type="option",
    )
    lot = pos["lots"][0]
    assert lot["written"] is True
    assert lot["long_term"] is False
    assert lot["days_until_long_term"] == 0
    # The premium the position was opened for, as a magnitude — the sign of a
    # written position lives on the Holding, not on each lot.
    assert lot["unit_price"] == Decimal("109.980000")
    assert pos["short_quantity"] == Decimal("2")
    assert pos["long_quantity"] == Decimal("0")


def test_a_bought_contract_held_over_a_year_is_long_term() -> None:
    """The §1234 rule is about the written side only, so a contract that was
    bought ages exactly as a share does.
    """
    pos = build_lots(
        [
            _tx("buy", "1", "1.00", date(2025, 1, 2)),
            _tx("sell", "1", "4.00", date(2026, 2, 2)),
        ],
        as_of=date(2026, 2, 2),
        asset_type="option",
    )
    assert (pos["realised_long"], pos["realised_short"]) == (Decimal("300"), Decimal("0"))


# ---------------------------------------------------------------------------
# Stock splits (no DB)
# ---------------------------------------------------------------------------


def _split(old: int, new: int, d: date) -> AssetTransaction:
    return AssetTransaction(
        id=uuid.uuid4(),
        asset_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind="split",
        quantity=Decimal(0),
        price=Decimal(0),
        fee=Decimal(0),
        date=d,
        old_units=old,
        new_units=new,
    )


def test_a_split_with_no_later_sale_keeps_each_lots_date_and_cost() -> None:
    ledger = [
        _tx("buy", "10", "100", date(2024, 1, 2)),
        _tx("buy", "5", "120", date(2025, 6, 1)),
        _split(1, 4, date(2025, 9, 1)),
    ]
    pos = build_lots(ledger, as_of=date(2025, 10, 1))
    assert [(lot["acquired"], lot["quantity"], lot["cost"]) for lot in pos["lots"]] == [
        (date(2024, 1, 2), Decimal("40"), Decimal("1000")),
        (date(2025, 6, 1), Decimal("20"), Decimal("600")),
    ]
    assert pos["lots"][0]["unit_price"] == Decimal("25.000000")
    assert pos["sales"] == []
    assert sum(lot["quantity"] for lot in pos["lots"]) == _recompute(ledger)["units"]


def test_a_sale_after_a_split_consumes_the_oldest_lot_in_new_units() -> None:
    ledger = [
        _tx("buy", "10", "100", date(2024, 1, 2)),
        _tx("buy", "10", "200", date(2025, 6, 1)),
        _split(1, 2, date(2025, 7, 1)),
        # The whole first lot (20 new units) and 5 units of the second.
        _tx("sell", "25", "90", date(2025, 8, 1)),
    ]
    pos = build_lots(ledger, as_of=date(2025, 8, 1))
    sale = pos["sales"][0]
    gain = _recompute(ledger)["realized_gain"]
    assert sale["gain"] == gain
    # Average cost 3000 / 40 = 75 per new unit: (90 - 75) * 25.
    assert gain == Decimal("375")
    assert (sale["long_quantity"], sale["short_quantity"]) == (Decimal("20"), Decimal("5"))
    assert sale["long_gain"] + sale["short_gain"] == gain
    assert [(lot["acquired"], lot["quantity"], lot["cost"]) for lot in pos["lots"]] == [
        (date(2025, 6, 1), Decimal("15"), Decimal("1500")),
    ]


def test_a_split_on_the_day_of_a_trade_comes_before_it() -> None:
    ledger = [
        _tx("buy", "10", "100", date(2025, 1, 2)),
        _tx("sell", "20", "60", date(2025, 3, 1)),
        _split(1, 2, date(2025, 3, 1)),
    ]
    pos = build_lots(ledger, as_of=date(2025, 3, 1))
    assert pos["lots"] == []
    assert pos["sales"][0]["quantity"] == Decimal("20")
    assert pos["sales"][0]["gain"] == Decimal("200")


def test_a_reverse_split_that_rounds_neither_creates_nor_loses_units() -> None:
    """Each lot rounded down on its own would leave the lots short of the
    ledger's own rounding of the whole position, and a later sale of
    everything would find units FIFO cannot reach.
    """
    ledger = [
        _tx("buy", "5", "30", date(2025, 1, 2)),
        _tx("buy", "5", "30", date(2025, 1, 3)),
        _split(3, 1, date(2025, 2, 1)),
    ]
    held = _recompute(ledger)["units"]
    pos = build_lots(ledger, as_of=date(2025, 3, 1))
    assert sum(lot["quantity"] for lot in pos["lots"]) == held
    assert sum(lot["cost"] for lot in pos["lots"]) == Decimal("300")

    sold = build_lots([*ledger, _tx("sell", str(held), "100", date(2025, 3, 1))], as_of=date(2025, 3, 1))
    assert sold["lots"] == []
    assert sold["sales"][0]["quantity"] == held


# ---------------------------------------------------------------------------
# Service: tax character gate
# ---------------------------------------------------------------------------


async def _wallet(session, test_user, test_workspace, name: str, treatment: str) -> AssetGroup:
    wallet = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name=name,
        icon="wallet",
        color="#0EA5E9",
        position=0,
        source="manual",
        tax_treatment=treatment,
    )
    session.add(wallet)
    await session.commit()
    return wallet


async def _holding(session, test_user, test_workspace, group_id, *, ticker: str, ledger: list[tuple]) -> Asset:
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name=ticker,
        type="stock",
        currency="USD",
        valuation_method="market_price",
        ticker=ticker,
        group_id=group_id,
        units=Decimal("0"),
        position=0,
    )
    session.add(asset)
    units = Decimal("0")
    for kind, qty, price, when in ledger:
        session.add(
            AssetTransaction(
                id=uuid.uuid4(),
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                kind=kind,
                quantity=Decimal(qty),
                price=Decimal(price),
                fee=Decimal("0"),
                date=when,
                source="manual",
            )
        )
        units += Decimal(qty) if kind == "buy" else -Decimal(qty)
    asset.units = units
    await session.commit()
    return asset


@pytest.mark.asyncio
async def test_taxable_wallet_lists_its_lots(session: AsyncSession, test_workspace: Workspace, test_user: User) -> None:
    wallet = await _wallet(session, test_user, test_workspace, "Brokerage", "taxable")
    asset = await _holding(
        session,
        test_user,
        test_workspace,
        wallet.id,
        ticker="VOO",
        ledger=[("buy", "10", "100", date(2025, 1, 1)), ("buy", "5", "200", date(2026, 3, 1))],
    )

    result = await asset_tax_lots(session, asset.id, test_workspace.id, as_of=date(2026, 6, 1))

    assert result is not None
    assert result["tax_character"] is True
    assert [(lot["acquired"], lot["quantity"], lot["long_term"]) for lot in result["lots"]] == [
        ("2025-01-01", 10.0, True),
        ("2026-03-01", 5.0, False),
    ]
    assert result["long_quantity"] == 10.0
    assert result["short_quantity"] == 5.0
    assert result["lots"][1]["days_until_long_term"] == 273


@pytest.mark.asyncio
@pytest.mark.parametrize("treatment", ["roth", "traditional", "hsa", "other"])
async def test_non_taxable_wallet_surfaces_no_lots(
    session: AsyncSession, test_workspace: Workspace, test_user: User, treatment: str
) -> None:
    wallet = await _wallet(session, test_user, test_workspace, treatment, treatment)
    asset = await _holding(
        session,
        test_user,
        test_workspace,
        wallet.id,
        ticker="VTI",
        ledger=[("buy", "10", "100", date(2025, 1, 1)), ("sell", "4", "150", date(2026, 6, 1))],
    )

    result = await asset_tax_lots(session, asset.id, test_workspace.id, as_of=date(2026, 6, 1))

    assert result is not None
    assert result["tax_character"] is False
    assert result["lots"] == []
    assert result["sales"] == []
    assert result["realised_long"] == 0.0
    assert result["realised_short"] == 0.0


@pytest.mark.asyncio
async def test_holding_in_no_wallet_has_no_tax_character(
    session: AsyncSession, test_workspace: Workspace, test_user: User
) -> None:
    asset = await _holding(
        session,
        test_user,
        test_workspace,
        None,
        ticker="ITOT",
        ledger=[("buy", "10", "100", date(2025, 1, 1))],
    )

    result = await asset_tax_lots(session, asset.id, test_workspace.id, as_of=date(2026, 6, 1))

    assert result is not None
    assert result["tax_character"] is False
    assert result["lots"] == []
    # The reason the view has to say out loud: without this flag the empty
    # result reads as "tax-advantaged wallet", which it is not (#94).
    assert result["no_wallet"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("treatment", ["taxable", "roth"])
async def test_a_holding_in_a_wallet_is_not_flagged_wallet_less(
    session: AsyncSession, test_workspace: Workspace, test_user: User, treatment: str
) -> None:
    wallet = await _wallet(session, test_user, test_workspace, "Brokerage", treatment)
    asset = await _holding(
        session,
        test_user,
        test_workspace,
        wallet.id,
        ticker="ITOT",
        ledger=[("buy", "10", "100", date(2025, 1, 1))],
    )

    result = await asset_tax_lots(session, asset.id, test_workspace.id, as_of=date(2026, 6, 1))

    assert result is not None
    assert result["no_wallet"] is False


@pytest.mark.asyncio
async def test_snapshot_holding_is_flagged_rather_than_dated(
    session: AsyncSession, test_workspace: Workspace, test_user: User
) -> None:
    wallet = await _wallet(session, test_user, test_workspace, "Synced", "taxable")
    asset = await _holding(session, test_user, test_workspace, wallet.id, ticker="SCHD", ledger=[])
    asset.units = Decimal("42")
    await session.commit()

    result = await asset_tax_lots(session, asset.id, test_workspace.id, as_of=date(2026, 6, 1))

    assert result is not None
    assert result["snapshot"] is True
    assert result["lots"] == []


@pytest.mark.asyncio
async def test_missing_asset_is_not_found(session: AsyncSession, test_workspace: Workspace, test_user: User) -> None:
    assert await asset_tax_lots(session, uuid.uuid4(), test_workspace.id) is None
