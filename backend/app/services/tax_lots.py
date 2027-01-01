"""Tax Lots, Holding Period and Realised Gain split by holding period (#65).

Lots are derived by replaying the trade ledger and never stored (Lovenest ADR 0002), so
a Holding with no Trades — a Snapshot Holding — has no Lots at all, which is a
different answer from "one Lot of unknown date".

Two conventions meet here and neither wins outright:

- *How much* a sell gained is the weighted average (preço médio) figure the rest
  of the app already books, so a sale has exactly one Realised Gain regardless
  of who asks (CONTEXT.md, `asset_transaction_service._recompute`).
- *Which* units a sell consumed is FIFO, because holding period is per-lot and
  the average blends dates away. FIFO is the broker default and the only order
  that needs no input from the user.

So a sale's gain is the average-cost gain, attributed to long and short in the
proportion of the quantity FIFO consumed from each. The parts always sum back to
the Realised Gain the ledger reports. See Lovenest ADR 0003.
"""

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, cast

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.bank_connection import BankConnection
from app.models.investment_evidence import InvestmentLeg, InvestmentObservation
from app.schemas.asset_group import REPORTABLE_TAX_TREATMENTS
from app.services import owned_transfer_service
from app.services.asset_service import split_units
from app.services.asset_transaction_service import (
    _d,
    _detect_oversell,
    _recompute,
    _replay_order,
    _split_trade,
    _units_after_split,
)
from app.services.connection_service import LEDGER_RECONCILE_TOLERANCE
from app.services.movement_replay import replay
from app.services.option_contract import is_option, multiplier_for

# Per-unit prices are carried at the scale `Asset.average_price` is stored at,
# so a lot price divided out of a fee is not reported to 28 digits.
_UNIT_PRICE = Decimal("0.000001")


def long_term_on(acquired: date) -> date:
    """The first day a lot bought on `acquired` reads as long-term.

    One year *or more* is long (CONTEXT.md), so the anniversary itself counts.
    29 February has no anniversary in a common year; 1 March is then the first
    day a full year has passed.
    """
    try:
        return acquired.replace(year=acquired.year + 1)
    except ValueError:
        return date(acquired.year + 1, 3, 1)


def is_long_term(acquired: date, as_of: date) -> bool:
    return as_of >= long_term_on(acquired)


def days_until_long_term(acquired: date, as_of: date) -> int:
    """How many days the lot still has to be held. Zero once it is long-term."""
    return max((long_term_on(acquired) - as_of).days, 0)


def _lot_view(acquired: date, quantity: Decimal, unit_price: Decimal, as_of: date, *, written: bool) -> dict[str, Any]:
    return {
        "acquired": acquired,
        "quantity": quantity,
        "unit_price": unit_price.quantize(_UNIT_PRICE),
        # From the unrounded price, so a partially sold lot still reports the
        # cost of what is left of it rather than a rounded multiple. A written
        # lot states the premium it was opened for, as a magnitude — the sign
        # of the position lives on the Holding, not on each lot.
        "cost": quantity * unit_price,
        # A buy dated in the future has been held no time at all, not a
        # negative one; `days_until_long_term` still counts from its own date.
        "holding_days": max((as_of - acquired).days, 0),
        "written": written,
        # IRC §1234: gain or loss on a written option is short-term however
        # long the contract was open, so there is no anniversary to report and
        # no wait to count down to. `written` is what tells the two zeroes
        # apart from a lot that simply has not aged yet.
        "long_term": not written and is_long_term(acquired, as_of),
        "days_until_long_term": 0 if written else days_until_long_term(acquired, as_of),
    }


def _split_lots(open_lots: list[dict[str, Any]], tx: AssetTransaction) -> list[dict[str, Any]]:
    """The open lots after a stock split: a split is not a disposal, so each
    lot keeps its date and its cost and only its units change.

    Each lot takes the difference between the split running totals before and
    after it, so the lots still add up to exactly the units the ledger's own
    split of the whole position leaves, however the ratio rounds. A lot of
    dust rounded to nothing hands its cost to the lot after it rather than
    letting the cost leave the holding.
    """
    assert tx.old_units is not None  # noqa: S101 -- a split row carries both counts, by a table constraint
    assert tx.new_units is not None  # noqa: S101 -- a split row carries both counts, by a table constraint
    split: list[dict[str, Any]] = []
    before = after = carried = Decimal("0")
    for lot in open_lots:
        cost = lot["quantity"] * lot["unit_price"] + carried
        before += lot["quantity"]
        units = (
            split_units(
                before,
                tx.old_units,
                tx.new_units,
                legacy_precision=tx.legacy_quantity_precision,
            )
            - after
        )
        after += units
        if not units:
            carried = cost
            continue
        carried = Decimal("0")
        split.append({**lot, "quantity": units, "unit_price": cost / units})
    if carried and split:
        last = split[-1]
        last["unit_price"] += carried / last["quantity"]
    return split


def build_lots(transactions: list[AssetTransaction], *, as_of: date, asset_type: str | None = None) -> dict[str, Any]:
    """Replay a Holding's ledger → its open Lots and its realised gain by
    holding period.

    Open lots are measured against `as_of` (today, for a position still open);
    a sale is measured against its own sell date. Fees are folded into the unit
    price of the lot they were paid on, matching how the ledger books cost.

    A written option opens its lots with a *sell* and closes them with a buy,
    so "which lot did this trade consume" is a question about the direction the
    position runs rather than about the word on the row. `_split_trade` decides
    that once, for this replay and for the ledger's, so the two cannot drift.

    Returns open `lots` oldest-first, the long/short split of the open quantity
    and cost, and one record per `sale`.
    """
    if any(tx.kind in {"move_in", "move_out", "fee"} for tx in transactions):
        with localcontext(prec=128):
            return _movement_lots(transactions, as_of)
    multiplier = multiplier_for(asset_type)
    allow_short = is_option(asset_type)
    # Two buys of one second have no order of their own: the id keeps first-in, first-out on the same one every time.
    txs = sorted(transactions, key=lambda tx: (_replay_order(tx), str(tx.id)))
    # The ledger owns what a trade gained; this replay only decides which units
    # it took. Both sort on `_replay_order` and split each trade the same
    # way, so the nth closing trade reached here is the nth realised event —
    # asserted below rather than assumed.
    realised = _recompute(txs, asset_type=asset_type)["realized_events"]
    open_lots: list[dict[str, Any]] = []  # {acquired, quantity, unit_price, written}
    sales: list[dict[str, Any]] = []
    position = Decimal("0")

    for tx in txs:
        if tx.kind == "split":
            open_lots = _split_lots(open_lots, tx)
            position = _units_after_split(position, tx)
            continue
        q = _d(tx.quantity)
        fee = _d(tx.fee)
        signed = q if tx.kind == "buy" else -q
        closing, opening = _split_trade(signed, position, allow_short=allow_short)
        traded = closing + opening
        fee_close = fee if traded == 0 else fee * closing / traded

        if closing or traded == 0:
            sold_on, gain = realised[len(sales)]
            assert sold_on == tx.date, "ledger and lot replay disagree on sell order"  # noqa: S101 -- stop before a sale is priced on the wrong date

            remaining = closing
            long_qty = Decimal("0")
            short_qty = Decimal("0")
            while remaining > 0 and open_lots:
                lot = open_lots[0]
                taken = min(lot["quantity"], remaining)
                # §1234 again: a written lot never ages into the long column,
                # however many anniversaries it sat through.
                if not lot["written"] and is_long_term(lot["acquired"], tx.date):
                    long_qty += taken
                else:
                    short_qty += taken
                lot["quantity"] -= taken
                remaining -= taken
                if lot["quantity"] == 0:
                    open_lots.pop(0)

            # What FIFO could actually take — the ledger clamps an oversell the
            # same way, by holding the position at zero rather than going short.
            sell_qty = long_qty + short_qty
            long_gain = (gain * long_qty / sell_qty) if sell_qty > 0 else Decimal("0")
            sales.append(
                {
                    "date": tx.date,
                    "quantity": sell_qty,
                    "gain": gain,
                    "long_quantity": long_qty,
                    "short_quantity": short_qty,
                    "long_gain": long_gain,
                    # Subtracted rather than computed, so the two parts always sum
                    # back to the gain even where the ratio does not divide evenly.
                    "short_gain": gain - long_gain,
                }
            )
            position -= (Decimal("1") if position > 0 else Decimal("-1")) * closing
        if opening:
            side = Decimal("1") if signed > 0 else Decimal("-1")
            # The magnitude the position was opened at: cost plus fee for a
            # buy, premium less fee for a written contract.
            gross = side * (side * opening * _d(tx.price) * multiplier + (fee - fee_close))
            open_lots.append(
                {
                    "acquired": tx.date,
                    "quantity": opening,
                    "unit_price": gross / opening,
                    "written": side < 0,
                }
            )
            position += side * opening

    lots = [
        _lot_view(lot["acquired"], lot["quantity"], lot["unit_price"], as_of, written=lot["written"])
        for lot in open_lots
    ]
    return {
        "as_of": as_of,
        "lots": lots,
        "long_quantity": sum((lot["quantity"] for lot in lots if lot["long_term"]), Decimal("0")),
        "short_quantity": sum((lot["quantity"] for lot in lots if not lot["long_term"]), Decimal("0")),
        "long_cost": sum((lot["cost"] for lot in lots if lot["long_term"]), Decimal("0")),
        "short_cost": sum((lot["cost"] for lot in lots if not lot["long_term"]), Decimal("0")),
        "sales": sales,
        "realised_long": sum((s["long_gain"] for s in sales), Decimal("0")),
        "realised_short": sum((s["short_gain"] for s in sales), Decimal("0")),
    }


def _money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01")))


def _split_to_cents(total: Decimal, long_part: Decimal) -> tuple[float, float]:
    """Round a gain and its long half to cents, then take the short half as
    what is left — so the two parts still add up to the whole after rounding.
    Rounding each half on its own loses a cent on any 50/50 split of an odd
    number of them, which is the invariant Lovenest ADR 0003 rests on.
    """
    whole = _money(total)
    long_cents = _money(long_part)
    return long_cents, round(whole - long_cents, 2)


def _serialise(position: dict[str, Any]) -> dict[str, Any]:
    if "basis_complete" in position:
        return cast("dict[str, Any]", _exact_serialise(position))
    realised_long, realised_short = _split_to_cents(
        sum((sale["gain"] for sale in position["sales"]), Decimal("0")),
        position["realised_long"],
    )
    sales = []
    for sale in position["sales"]:
        long_gain, short_gain = _split_to_cents(sale["gain"], sale["long_gain"])
        sales.append(
            {
                "date": sale["date"].isoformat(),
                "quantity": float(sale["quantity"]),
                "gain": _money(sale["gain"]),
                "long_quantity": float(sale["long_quantity"]),
                "short_quantity": float(sale["short_quantity"]),
                "long_gain": long_gain,
                "short_gain": short_gain,
            }
        )
    return {
        "as_of": position["as_of"].isoformat(),
        "lots": [
            {
                "acquired": lot["acquired"].isoformat(),
                "quantity": float(lot["quantity"]),
                "unit_price": float(lot["unit_price"]),
                "cost": _money(lot["cost"]),
                "holding_days": lot["holding_days"],
                "written": lot["written"],
                "long_term": lot["long_term"],
                "days_until_long_term": lot["days_until_long_term"],
            }
            for lot in position["lots"]
        ],
        "long_quantity": float(position["long_quantity"]),
        "short_quantity": float(position["short_quantity"]),
        "long_cost": _money(position["long_cost"]),
        "short_cost": _money(position["short_cost"]),
        "sales": sales,
        "realised_long": realised_long,
        "realised_short": realised_short,
    }


_EMPTY: dict[str, Any] = {
    "lots": [],
    "long_quantity": 0.0,
    "short_quantity": 0.0,
    "long_cost": 0.0,
    "short_cost": 0.0,
    "sales": [],
    "realised_long": 0.0,
    "realised_short": 0.0,
}


def _exact_serialise(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return [_exact_serialise(item) for item in value]
    if isinstance(value, dict):
        return {key: _exact_serialise(item) for key, item in value.items()}
    return value


def _movement_lots(transactions: list[AssetTransaction], as_of: date) -> dict[str, Any]:
    pos = replay(transactions)

    def view(lot: dict[str, Any], on: date) -> dict[str, Any]:
        acquired = date.fromisoformat(lot["acquired"]) if lot.get("acquired") else None
        quantity, cost = lot["quantity"], lot["acquisition_cost"]
        return {
            **lot,
            "acquired": acquired,
            "cost": cost,
            "unit_price": cost / quantity if cost is not None and quantity else None,
            "holding_days": max(0, (on - acquired).days) if acquired else None,
            "written": False,
            "long_term": is_long_term(acquired, on) if acquired else None,
            "days_until_long_term": days_until_long_term(acquired, on) if acquired else None,
            "basis_complete": cost is not None,
        }

    lots = [view(lot, as_of) for lot in sorted(pos["lots"], key=lambda lot: (lot.get("acquired") or "", lot["lot_id"]))]
    sales = []
    for sale in pos["sales"]:
        pieces = [view(lot, sale["date"]) for lot in sale["lots"]]
        long_qty = sum((lot["quantity"] for lot in pieces if lot["long_term"] is True), Decimal(0))
        short_qty = sum((lot["quantity"] for lot in pieces if lot["long_term"] is False), Decimal(0))
        period_known = long_qty + short_qty == sale["quantity"]
        long_gain = (
            sale["gain"] * long_qty / sale["quantity"]
            if sale["gain"] is not None and period_known and sale["quantity"]
            else None
        )
        sales.append(
            {
                **sale,
                "lots": pieces,
                "long_quantity": long_qty,
                "short_quantity": short_qty,
                "long_gain": long_gain,
                "short_gain": sale["gain"] - long_gain if long_gain is not None else None,
            }
        )
    return {
        "as_of": as_of,
        "lots": lots,
        "sales": sales,
        "long_quantity": sum((lot["quantity"] for lot in lots if lot["long_term"] is True), Decimal(0)),
        "short_quantity": sum((lot["quantity"] for lot in lots if lot["long_term"] is False), Decimal(0)),
        "long_cost": sum(
            (lot["cost"] for lot in lots if lot["long_term"] is True and lot["cost"] is not None), Decimal(0)
        ),
        "short_cost": sum(
            (lot["cost"] for lot in lots if lot["long_term"] is False and lot["cost"] is not None), Decimal(0)
        ),
        "realised_long": sum((s["long_gain"] for s in sales if s["long_gain"] is not None), Decimal(0))
        if all(s["long_gain"] is not None for s in sales)
        else None,
        "realised_short": sum((s["short_gain"] for s in sales if s["short_gain"] is not None), Decimal(0))
        if all(s["short_gain"] is not None for s in sales)
        else None,
        **{
            key: pos[key]
            for key in (
                "known_basis_quantity",
                "unknown_basis_quantity",
                "known_acquisition_cost",
                "basis_complete",
                "settlement_complete",
                "unknown_disposition_quantity",
                "missing_links",
            )
        },
    }


def _quantity_qualification(
    asset: Asset,
    connection: BankConnection | None,
    txs: list[AssetTransaction],
    position: dict[str, Any],
    sources: Sequence[Row[tuple[InvestmentObservation, uuid.UUID | None]]],
) -> dict[str, Any]:
    """Compare the last collected report with all recorded transactions, read-only.

    Agreement supports this quantity equation only. Neither a collection receipt
    nor matching quantities establishes current ownership or complete tax history.
    """
    reasons = {"lifetime_history_unverified"}
    metadata = asset.external_metadata or {}
    observation = metadata.get("provider_quantity_observation")
    observation = observation if isinstance(observation, dict) else {}
    reported = None
    try:
        if observation.get("quantity") is not None:
            reported = Decimal(str(observation["quantity"]))
            if not reported.is_finite():
                reported = None
    except InvalidOperation, ValueError:
        pass
    collected_at = observation.get("collected_at")
    if not observation:
        reasons.add("quantity_observation_missing")
    if reported is None:
        reasons.add("reported_quantity_unavailable")
    settings = (connection.settings or {}) if connection is not None else {}
    if asset.source in {"manual", "import", "csv", "ofx", "qif", "camt"}:
        reasons.add("independent_quantity_unavailable")
    elif connection is None or connection.provider != asset.source:
        reasons.add("connection_unavailable")
    elif connection.status != "active":
        reasons.add("refresh_failed")
    if not collected_at or collected_at != settings.get("holdings_quantity_attempt_at"):
        reasons.add("quantity_observation_stale")
    if asset.is_archived:
        reasons.add("holding_archived")
    if asset.sell_date is not None:
        reasons.add("holding_closed")
    # A cycle marker is the only quantity receipt. Account/quote/value times
    # cannot turn retained units into a current provider quantity.
    comparable = not (reasons - {"lifetime_history_unverified"})
    replayed = sum(((-lot["quantity"] if lot["written"] else lot["quantity"]) for lot in position["lots"]), Decimal(0))
    discrepancy = tolerance = None
    comparison = "not_comparable"
    if comparable and reported is not None:
        discrepancy = replayed - reported
        tolerance = abs(reported) * LEDGER_RECONCILE_TOLERANCE
        comparison = (
            "exact_match" if discrepancy == 0 else "within_tolerance" if abs(discrepancy) <= tolerance else "mismatch"
        )
    if not txs:
        reasons.add("recorded_transactions_missing")
    if _detect_oversell(txs, asset_type=asset.type) is not None:
        reasons.add("oversell")
    if not position.get("settlement_complete", True):
        reasons.add("movement_settlement_unqualified")
    if any(
        not source.is_current or source.payload.get("settlement_status") != "settled"
        for source, applied in sources
        if applied
    ):
        reasons.add("source_activity_unqualified")
    quantity_supported = comparison in {"exact_match", "within_tolerance"} and not reasons & {
        "recorded_transactions_missing",
        "oversell",
        "movement_settlement_unqualified",
        "source_activity_unqualified",
    }
    if not position.get("basis_complete", True) or any(tx.kind == "buy" and tx.price is None for tx in txs):
        reasons.add("acquisition_basis_incomplete")
    if any(source.payload.get("coverage") for source, _ in sources):
        reasons.add("source_coverage_incomplete")
    if (settings.get("holdings_observation") or {}).get("complete") is False:
        reasons.add("partial_refresh")
    return cast(
        "dict[str, Any]",
        _exact_serialise(
            {
                "scope": "latest_reported_vs_recorded",
                "comparison": comparison,
                "quantity_supported": quantity_supported,
                "reported_quantity": reported,
                "stored_quantity": asset.units,
                "replayed_quantity": replayed,
                "discrepancy": discrepancy,
                "tolerance": tolerance,
                "collected_at": collected_at,
                "reason_codes": sorted(reasons),
            }
        ),
    )


async def asset_tax_lots(
    session: AsyncSession,
    asset_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    as_of: date | None = None,
) -> dict[str, Any] | None:
    """The Lots of one Holding, with tax character only where it has one.

    A Holding in a wallet that is not Taxable reports `tax_character: false` and
    no lots: its gains are never Reportable, so a long-versus-short answer there
    is noise dressed as advice. The Lots themselves stay derivable — the Wash
    Sale rule reaches into an IRA (Lovenest ADR 0002) — they just do not surface here.

    `snapshot` marks a Holding whose quantity came from a provider with no
    Trades behind it: Holding Period is *unknown*, not short (Lovenest ADR 0002).

    `no_wallet` separates the third empty case: a Holding in no wallet has no
    treatment to gate on, so it falls into the same silent branch as a
    Tax-Advantaged one while meaning something else entirely.
    """
    await owned_transfer_service.prepare_replay(session, workspace_id, if_movements=True)
    row = (
        await session.execute(
            select(Asset, AssetGroup.tax_treatment)
            .outerjoin(
                AssetGroup,
                (Asset.group_id == AssetGroup.id) & (AssetGroup.workspace_id == workspace_id),
            )
            .where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
        )
    ).first()
    if row is None:
        return None
    asset, treatment = row

    txs = list(
        (
            await session.execute(
                select(AssetTransaction).where(
                    AssetTransaction.asset_id == asset_id,
                    AssetTransaction.workspace_id == workspace_id,
                )
            )
        )
        .scalars()
        .all()
    )
    as_of = as_of or app_today()
    head = {
        "asset_id": str(asset.id),
        "ticker": asset.ticker,
        "tax_character": treatment in REPORTABLE_TAX_TREATMENTS,
        "snapshot": not txs and _d(asset.units) > 0,
        "no_wallet": asset.group_id is None,
    }
    if not head["tax_character"]:
        return {**head, "as_of": as_of.isoformat(), **_EMPTY}
    connection = (
        await session.scalar(
            select(BankConnection).where(
                BankConnection.id == asset.connection_id,
                BankConnection.workspace_id == workspace_id,
            )
        )
        if asset.connection_id
        else None
    )
    sources = (
        await session.execute(
            select(InvestmentObservation, InvestmentLeg.asset_transaction_id)
            .join(InvestmentLeg, InvestmentLeg.observation_id == InvestmentObservation.id)
            .where(
                InvestmentLeg.asset_id == asset.id,
                InvestmentLeg.workspace_id == workspace_id,
                InvestmentObservation.workspace_id == workspace_id,
            )
        )
    ).all()
    with localcontext(prec=128):
        position = build_lots(txs, as_of=as_of, asset_type=asset.type)
        qualification = _quantity_qualification(asset, connection, txs, position, sources)
    return {**head, **_serialise(position), "qualification": qualification}
