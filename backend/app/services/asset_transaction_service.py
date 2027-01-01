"""Buy/sell ledger for market-priced holdings (issue #235).

Transactions are the source of truth; a holding's `units`, `average_price`
(preço médio), cost basis and realized gain are *derived* by replaying the
ledger in date order and cached on the asset row so list views stay cheap.

Average price uses the weighted-average method (the Brazilian preço médio
convention), not FIFO/LIFO: a sell realizes `(price - avg) * qty` and lowers
the cost basis proportionally, leaving the per-unit average unchanged.

A stock split changes how many units there are, not what they cost: it is
applied before that day's trades and leaves the cost basis and realized gain
alone, so the average price moves by the inverse ratio (issue #944).
"""
import logging
import uuid
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_timezone, app_today
from app.models.asset import ASSET_QUANTITY_DECIMALS, Asset
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.providers.market_price import MarketPriceProvider, get_market_price_provider
from app.schemas.asset import (
    AssetBuyCreate,
    AssetRead,
    AssetTransactionCreate,
    AssetTransactionRead,
    AssetTransactionUpdate,
)
from app.schemas.asset_group import REPORTABLE_TAX_TREATMENTS
from app.services import asset_service
from app.services.asset_group_service import ensure_group_in_workspace
from app.services.cash_equivalent import CASH_EQUIVALENT_TYPE, is_cash_equivalent_ticker
from app.services.movement_replay import KINDS as MOVEMENT_KINDS
from app.services.option_contract import (
    OPTION_TYPE,
    describe,
    expiry_of,
    is_option,
    is_option_symbol,
    multiplier_for,
)

logger = logging.getLogger(__name__)

_VALID_KINDS = {"buy", "sell", "split"}
# Every kind the ledger holds: the ones entered here, and the reviewed
# transfers and fee movements `owned_transfer_service` records.
LEDGER_KINDS = frozenset(_VALID_KINDS | MOVEMENT_KINDS)

# Whole units on each side of a split. Real splits stay in the hundreds, so a
# side past this is a typo.
_MAX_SPLIT_UNITS = 1_000_000

# The most assets.units, assets.average_price and asset_transactions.quantity
# hold: all are Numeric(38, 18).
_MAX_STORED_UNITS = Decimal("99999999999999999999.999999999999999999")
# The most asset_values.amount can hold: it is Numeric(19, 6).
_MAX_STORED_VALUE = Decimal("999999999.999999")
# assets.purchase_price holds the cost basis, assets.realized_gain what sales made.
_MAX_STORED_COST = Decimal("9999999999999.99")
_MAX_STORED_GAIN = Decimal("9999999999999999.99")
_MAX_QUANTITY = _MAX_STORED_UNITS

# The scale of asset_transactions.price and assets.average_price.
LEDGER_PRICE_DECIMALS = 18

_TOO_LARGE_DETAIL = (
    "This would leave the holding too large to store. "
    "Check the quantity, price and ratio."
)


def _d(value) -> Decimal:
    return Decimal(str(value or 0))


# PostgreSQL would round excess decimals on insert. Check the ledger with
# the same quantity that the database will store.
_QUANTITY_QUANTUM = Decimal(1).scaleb(-ASSET_QUANTITY_DECIMALS)
# Room for every digit of a Numeric(38, 18): the default context keeps 28.
_STORED_DIGITS = 40


def fmt_units(value: Decimal) -> str:
    return f"{value:.{ASSET_QUANTITY_DECIMALS}f}".rstrip("0").rstrip(".")


def quantity_too_large(value: Decimal) -> bool:
    """Whether a quantity has more digits than the column (and its scale) holds.

    `stored_quantity` cannot even round a number this size: `quantize` needs
    more digits of precision than the decimal context keeps, and raises instead
    of answering. The caller reports it as too large, the way the size check
    reports the ledgers that the asset's own columns cannot hold.
    """
    return abs(value) > _MAX_QUANTITY


def stored_quantity(value: Decimal) -> Decimal:
    """The quantity as the ledger stores it, so checks and storage agree."""
    if quantity_too_large(value):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_TOO_LARGE_DETAIL,
        )
    with localcontext(prec=_STORED_DIGITS):
        return value.quantize(_QUANTITY_QUANTUM, rounding=ROUND_HALF_UP)


def _created(tx: AssetTransaction) -> datetime:
    """When the row was entered, comparable whether or not the driver kept the time zone."""
    created = tx.created_at or datetime.min
    return created if created.tzinfo else created.replace(tzinfo=timezone.utc)


def _replay_order(tx: AssetTransaction) -> tuple[date, int, datetime, bool, Decimal, Decimal, Decimal]:
    """Ledger replay order: by date, a split before that day's trades, then
    in the order the entries were made.

    Migration 059 wrote a sold holding's buy and sell with the same
    `created_at`. On such a tie a buy comes before a sell, as a sale can't
    precede its purchase, so the replay doesn't hang on the order the
    database returns the rows in.
    """
    # Two buys or two sells of one second have no order of their own. Their figures give one that also
    # survives a new import, which the id does not.
    figures = (tx.price or Decimal(0), tx.quantity, tx.fee or Decimal(0))
    return (tx.date, 0 if tx.kind == "split" else 1, _created(tx), tx.kind != "buy", *figures)


def _units_after_split(qty: Decimal, tx: AssetTransaction) -> Decimal:
    # The table's check constraint guarantees a split row carries its ratio.
    assert tx.old_units is not None and tx.new_units is not None
    return asset_service.split_units(
        qty, tx.old_units, tx.new_units, legacy_precision=bool(tx.legacy_quantity_precision),
    )


def _split_trade(
    signed_q: Decimal, position: Decimal, *, allow_short: bool
) -> tuple[Decimal, Decimal]:
    """How much of a trade closes the position and how much opens one.

    A trade running the way the position already does is all opening; one
    running against it closes what is there and, beyond that, turns the
    position around. Where the position may not go negative that turn-around
    half is dropped rather than booked — the clamp this ledger has always
    applied to an over-sell, expressed once so the lot replay in `tax_lots`
    can reach the same verdict from the same rule.
    """
    if position == 0 or (position > 0) == (signed_q > 0):
        closing, opening = Decimal("0"), abs(signed_q)
    else:
        closing = min(abs(signed_q), abs(position))
        opening = abs(signed_q) - closing
    if opening and signed_q < 0 and not allow_short:
        opening = Decimal("0")
    return closing, opening


def _recompute(
    transactions: list[AssetTransaction], *, asset_type: Optional[str] = None
) -> dict:
    """Replay a holding's ledger in date order → derived position.

    Returns units (negative for a written option), average_price (per unit,
    None when flat), cost_basis (of the held units — negative for a written
    option, where it is a credit received rather than a cost), realized_gain,
    first_open/last_close dates, and realized_events — the per-closing
    (date, gain) pairs the cumulative figure is made of, so a caller can
    restrict the gain to a tax year.

    It also returns what the closings covered: sold_units (in the units held
    after later splits), gross_sales (price x quantity), sale_proceeds (net of
    fees) and sold_cost (average cost of the units closed). Closing a written
    option is a buy, so there the premium is the sale and the buy-back the cost.

    `asset_type` carries the two ways an option contract differs: a unit is a
    hundred shares, so cost and average are per *contract* against a price the
    broker quotes per share; and the position may run negative, because
    writing a contract is a position rather than an over-sell. Every other
    asset class multiplies by one and is refused a negative position, which is
    what makes this identical to the buy-and-hold replay it replaces.
    """
    if any(tx.kind in {"move_in", "move_out", "fee"} for tx in transactions):
        from app.services.movement_replay import replay
        return replay(transactions)
    multiplier = multiplier_for(asset_type)
    allow_short = is_option(asset_type)
    txs = sorted(transactions, key=_replay_order)
    qty = Decimal("0")
    cost = Decimal("0")
    realized = Decimal("0")
    realized_events: list[tuple[date, Decimal]] = []
    first_open: Optional[date] = None
    last_close: Optional[date] = None
    sold_units = Decimal("0")
    gross_sales = Decimal("0")
    proceeds = Decimal("0")
    sold_cost = Decimal("0")

    for tx in txs:
        if tx.kind == "split":
            # A split changes how many units there are, not what they cost: the
            # cost basis and realized gain stay, so the average price moves by
            # the inverse ratio. It closes and opens nothing.
            qty = _units_after_split(qty, tx)
            # Exact, so per-unit prices of earlier sells land on the new scale.
            assert tx.old_units is not None and tx.new_units is not None
            sold_units = sold_units * _d(tx.new_units) / _d(tx.old_units)
            continue
        q = _d(tx.quantity)
        p = _d(tx.price) * multiplier
        fee = _d(tx.fee)
        signed = q if tx.kind == "buy" else -q
        closing, opening = _split_trade(signed, qty, allow_short=allow_short)
        traded = closing + opening
        # Split in the proportion each half was of the trade. A sell the clamp
        # swallowed whole traded nothing and still cost its fee.
        fee_close = fee if traded == 0 else fee * closing / traded

        if closing or traded == 0:
            side = Decimal("1") if qty > 0 else Decimal("-1")
            avg = (cost / qty) if qty else Decimal("0")
            # Long: sold above average. Short: bought back below the premium.
            gain = side * (p - avg) * closing - fee_close
            realized += gain
            realized_events.append((tx.date, gain))
            sold_units += closing
            if side < 0 and closing:
                gross_sales += avg * closing
                proceeds += avg * closing
                sold_cost += p * closing + fee_close
            else:
                gross_sales += p * closing
                proceeds += p * closing - fee_close
                sold_cost += avg * closing
            cost -= side * avg * closing
            qty -= side * closing
            last_close = tx.date
        if opening:
            side = Decimal("1") if signed > 0 else Decimal("-1")
            # A written contract opens for a credit, so its cost is negative
            # and the fee eats into it from the same side a buy's fee adds to.
            cost += side * opening * p + (fee - fee_close)
            qty += side * opening
            if first_open is None:
                first_open = tx.date

    return {
        "units": qty,
        "average_price": (cost / qty) if qty else None,
        "cost_basis": cost if qty else Decimal("0"),
        "realized_gain": realized,
        "realized_events": realized_events,
        "first_open": first_open,
        "last_close": last_close,
        "sold_units": sold_units,
        "gross_sales": gross_sales,
        "sale_proceeds": proceeds,
        "sold_cost": sold_cost,
    }


def closed_position(
    transactions: list[AssetTransaction],
    realized_gain: Decimal | None = None,
    *,
    asset_type: str | None = None,
) -> Optional[dict[str, Decimal]]:
    """What a closed holding's sold units cost and brought in, from its ledger.

    None when nothing was sold, or when a reviewed movement left the cost of a
    sale unknown. Per-unit prices are in the units held after the last split,
    so a sell from before a split reads at the same scale as the rest.
    `sold_cost` is taken as proceeds minus `realized_gain`, the holding's stored
    one, so the three figures on screen add up to the cent; the average buy
    price comes from the unrounded cost, which a cent would skew on a fraction
    of a unit. The stored gain is passed in rather than replayed: a gain stored
    before the ledger was replayed again can be a cent away from a replay.
    """
    pos = _recompute(transactions, asset_type=asset_type)
    sold_units = pos["sold_units"]
    if sold_units <= 0 or pos["sold_cost"] is None:
        return None
    cent = Decimal("0.01")
    proceeds = pos["sale_proceeds"].quantize(cent, rounding=ROUND_HALF_UP)
    realized = (
        realized_gain if realized_gain is not None else pos["realized_gain"]
    ).quantize(cent)
    cost = proceeds - realized
    price = Decimal(1).scaleb(-LEDGER_PRICE_DECIMALS)
    with localcontext(prec=_STORED_DIGITS):
        return {
            "average_buy_price": (pos["sold_cost"] / sold_units).quantize(price, rounding=ROUND_HALF_UP),
            "average_sell_price": (pos["gross_sales"] / sold_units).quantize(
                price, rounding=ROUND_HALF_UP
            ),
            "sold_cost": cost,
            "sale_proceeds": proceeds,
        }


def _detect_oversell(
    transactions: list[AssetTransaction], *, asset_type: Optional[str] = None
) -> Optional[tuple[Decimal, Decimal]]:
    """Replay the ledger in date order and return the first sell that exceeds
    the units held at that point as (attempted, available), else None.

    We keep the portfolio buy-and-hold: a position can't go negative (no
    shorting), so an over-sell is rejected rather than silently clamped.

    An option contract is the one exception. Selling one the ledger does not
    hold is writing it — a covered call, a cash-secured put — which is a
    position the user opened deliberately, not a sell of units that were never
    there. There is no such thing as an over-sell of a contract.
    """
    if is_option(asset_type):
        return None
    from app.services.movement_replay import KINDS, ordered
    txs = ordered(transactions) if any(tx.kind in KINDS for tx in transactions) else sorted(
        transactions, key=_replay_order
    )
    qty = Decimal("0")
    for tx in txs:
        q = _d(tx.quantity)
        if tx.kind == "buy":
            qty += q
        elif tx.kind in {"sell", "move_out", "fee"}:
            if q > qty:
                return (q, qty)
            qty -= q
        elif tx.kind == "move_in":
            qty += q
        elif tx.kind == "split":
            qty = _units_after_split(qty, tx)
    return None


async def _load_txs(
    session: AsyncSession, asset_id: uuid.UUID, *, refresh: bool = False,
) -> list[AssetTransaction]:
    """The holding's ledger. ``refresh`` is for a read that follows a lock: a
    row this session already loaded would otherwise come back with the values
    it had then, and the checks would run on a ledger somebody has since
    edited."""
    statement = select(AssetTransaction).where(AssetTransaction.asset_id == asset_id)
    if refresh:
        statement = statement.execution_options(populate_existing=True)
    result = await session.execute(statement)
    return list(result.scalars().all())


# Sources whose rows the user owns. Any other source is a connected
# provider: its sync rewrites those rows from what the provider reports, so
# an edit there would be silently undone.
_USER_SOURCES = frozenset({"manual", "import"})


def _raise_if_provider_trade(tx: AssetTransaction, asset: Asset) -> None:
    if tx.source not in _USER_SOURCES and asset.connection_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This trade comes from a connected bank and its sync keeps it up to date.",
        )


async def _reload_transaction(
    session: AsyncSession, tx_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[AssetTransaction]:
    """The row as it stands in the database, or None when it is no longer there.

    A reselect rather than `session.refresh`: if another request deleted this
    entry while this one waited for the holding lock, `refresh` raises and the
    request answers 500 where the row is simply gone.
    """
    result = await session.execute(
        select(AssetTransaction)
        .where(
            AssetTransaction.id == tx_id, AssetTransaction.workspace_id == workspace_id
        )
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


def _raise_if_oversell(
    transactions: list[AssetTransaction], *, asset_type: Optional[str] = None
) -> None:
    """Reject a ledger that would drive the position negative (no shorting).

    Checked in-memory on the prospective ledger before any insert, so a
    rejected transaction never touches the DB.
    """
    over = _detect_oversell(transactions, asset_type=asset_type)
    if over is not None:
        attempted, available = over
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"Cannot sell {fmt_units(attempted)} units — "
                f"only {fmt_units(available)} held at that date. "
                "Short positions aren't supported."
            ),
        )


def nothing_held_before(transactions: list[AssetTransaction], on: date) -> bool:
    """Whether the ledger holds no units just before `on`, where a split would apply.

    Strictly before: a split is applied ahead of the trades on its own date.
    """
    return _recompute([t for t in transactions if t.date < on])["units"] <= 0


def split_not_allowed(asset: Asset) -> bool:
    """Splits live in the ledger of holdings tracked here. A synced holding
    takes its units from the provider, which reflects the split itself."""
    return asset.valuation_method != "market_price" or asset.connection_id is not None


def too_large_to_store(transactions: list[AssetTransaction], asset: Asset) -> bool:
    """Whether the ledger would leave more units, more value at the current
    price, a higher average price, or more cost or realized gain than the
    asset's columns hold.

    The ledger's own limits don't rule this out, and the database would only
    say so while saving. A quote from before a split is never stored against
    the new quantity, so it doesn't count.
    """
    position = _recompute(transactions, asset_type=asset.type)
    # Magnitudes, because a written option holds a negative position.
    units = abs(position["units"])
    value = (
        Decimal("0")
        if _quote_predates_a_split(asset, transactions)
        else units * _d(asset.last_price) * multiplier_for(asset.type)
    )
    # A closed position stores no cost.
    cost = position["cost_basis"] if units else None
    gain = position["realized_gain"]
    return (
        units > _MAX_STORED_UNITS
        or value > _MAX_STORED_VALUE
        or abs(_d(position["average_price"])) > _MAX_STORED_UNITS
        or (cost is not None and abs(cost) > _MAX_STORED_COST)
        or (gain is not None and abs(gain) > _MAX_STORED_GAIN)
    )


def _raise_if_nothing_held_before(transactions: list[AssetTransaction], on: date) -> None:
    """A split needs units to split: reject one dated before the holding's
    first buy, or while the position is closed. Without this, a split on a
    holding whose units predate the ledger (a "no cost" holding) would
    recompute its units to zero.
    """
    if nothing_held_before(transactions, on):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"No units are held before {on.isoformat()}. "
                "Record the buys before the split first."
            ),
        )


def _raise_if_split_in_future(on: date) -> None:
    # The ledger applies an entry as soon as it exists, but the quote only
    # moves on the split's date. Recorded ahead of it, the holding would show
    # the new units at the old price until then.
    if on > app_today():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "A split can't be dated in the future. "
                "Record it once the holding trades at the new price."
            ),
        )


def _raise_if_split_not_allowed(asset: Asset) -> None:
    if split_not_allowed(asset):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Splits can only be recorded on market-priced holdings "
                "that aren't synced from a bank connection."
            ),
        )


def _raise_if_movements_in_ledger(transactions: list[AssetTransaction]) -> None:
    # Reviewed movements replay through `movement_replay`, whose recorded lot
    # allocations are quantities from before any split; it has no split rule.
    from app.services.movement_replay import KINDS
    if any(tx.kind in KINDS for tx in transactions):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Splits can't be recorded on a holding with reviewed transfers "
                "or fee movements in its ledger."
            ),
        )


def _quote_predates_a_split(asset: Asset, transactions: list[AssetTransaction]) -> bool:
    """Whether the cached quote can be per unit from before a recorded split.

    A quote from a day before the split is. One from the split day itself is
    too, unless it was stored after the split was recorded: every refresh path
    then made sure it came from the split day's session, while a
    quote stored earlier that day may still be the previous session's close.
    """
    quoted_at = asset.last_price_at
    if quoted_at is None:
        return False
    if quoted_at.tzinfo is None:
        quoted_at = quoted_at.replace(tzinfo=timezone.utc)
    quoted_on = quoted_at.astimezone(app_timezone()).date()
    for tx in transactions:
        if tx.kind != "split" or tx.date < quoted_on:
            continue
        if tx.date > quoted_on:
            return True
        recorded_at = tx.created_at
        if recorded_at is None:
            return True
        if recorded_at.tzinfo is None:
            recorded_at = recorded_at.replace(tzinfo=timezone.utc)
        if quoted_at <= recorded_at:
            return True
    return False


def _raise_if_too_large_to_store(transactions: list[AssetTransaction], asset: Asset) -> None:
    if too_large_to_store(transactions, asset):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_TOO_LARGE_DETAIL,
        )


async def recompute_and_cache(
    session: AsyncSession,
    asset: Asset,
    *,
    from_sync: bool = False,
    provider_units: Optional[Decimal] = None,
) -> None:
    """Recompute the derived position from the ledger and cache it on the asset.

    Keeps `purchase_price` as the cost basis of the held units so the existing
    `gain_loss = current_value - purchase_price` math reads as the unrealized
    gain, and refreshes today's AssetValue so the portfolio chart matches the
    new quantity.

    A synced holding keeps the units its provider reports, and is never closed
    by its ledger, unless the sync itself asks for the replay (`from_sync`).
    The sync passes the position the provider reports as `provider_units`: the
    trades match it only within a tolerance, and the holding and today's value
    both take the provider's count.
    """
    from app.services.movement_replay import KINDS
    from app.services.owned_transfer_service import prepare_replay
    await prepare_replay(session, asset.workspace_id, if_movements=True)
    keeps_units = asset.connection_id is not None and not from_sync and bool(asset.units)
    reported_units = asset.units
    result = await session.execute(
        select(AssetTransaction).where(AssetTransaction.asset_id == asset.id)
    )
    txs = list(result.scalars().all())
    pos = _recompute(txs, asset_type=asset.type)

    if asset.connection_id and any(tx.kind in KINDS for tx in txs) and (pos["units"] != asset.units or not pos.get("settlement_complete", True)):
        # A reviewed history is not authority to replace a provider snapshot.
        asset.average_price = asset.purchase_price = asset.realized_gain = None
        return

    if provider_units is not None:
        asset.units = provider_units
    else:
        asset.units = reported_units if keeps_units else pos["units"]
    asset.average_price = pos["average_price"]
    asset.realized_gain = pos["realized_gain"].quantize(Decimal("0.01")) if pos["realized_gain"] is not None else None
    # Open in either direction, so a written contract caches the credit it was
    # opened for as a negative basis and `gain_loss` still reads as the
    # unrealized gain: buying it back cheaper than the premium is a profit.
    asset.purchase_price = (
        pos["cost_basis"].quantize(Decimal("0.01")) if pos["units"] and pos["cost_basis"] is not None else None
    )
    asset.purchase_date = pos["first_open"]

    if pos["units"]:
        # Re-opened position (or still open): clear any prior full-exit marker.
        asset.sell_date = None
        asset.sell_price = None
    elif not keeps_units and txs and pos["last_close"] is not None:
        # Fully exited — mark sold so it drops out of the active portfolio. The
        # trade that closes a written contract is a buy, so this is the date
        # the position went flat, not the date of the last sell.
        asset.sell_date = pos["last_close"]

    # Keep today's chart point in step with the new quantity. A quote from before
    # a split is per pre-split unit, so it waits for the next refresh instead.
    if (
        asset.valuation_method == "market_price"
        and asset.last_price is not None
        and not _quote_predates_a_split(asset, txs)
    ):
        await asset_service.upsert_today_value(session, asset, Decimal(str(asset.last_price)))


def _tx_to_read(tx: AssetTransaction, asset: Optional[Asset] = None) -> AssetTransactionRead:
    return AssetTransactionRead(
        id=tx.id,
        asset_id=tx.asset_id,
        kind=tx.kind,
        quantity=float(tx.quantity),
        quantity_exact=str(tx.quantity) if tx.kind in MOVEMENT_KINDS else None,
        price=float(tx.price) if tx.price is not None else None,
        fee=float(tx.fee or 0),
        date=tx.date,
        source=tx.source,
        notes=tx.notes,
        movement_application_id=(tx.movement or {}).get("application_id"),
        transfer_id=(tx.movement or {}).get("transfer_id"),
        source_leg_id=(tx.movement or {}).get("leg_id"),
        old_units=tx.old_units,
        new_units=tx.new_units,
        asset_name=asset.name if asset else None,
        ticker=asset.ticker if asset else None,
        currency=asset.currency if asset else None,
        logo_url=asset.logo_url if asset else None,
    )


async def _load_asset(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[Asset]:
    result = await session.execute(
        select(Asset).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    )
    return result.scalar_one_or_none()


async def _lock_asset(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[Asset]:
    """Load the holding under FOR UPDATE, for callers that write its ledger.

    Every ledger write takes the Asset lock before touching transaction rows,
    the same order delete_asset uses: a refresh holding the Asset cannot end up
    in a lock cycle with an edit or a delete of one of its entries, which would
    make PostgreSQL abort one of them. The order import takes it too: two
    writers landing together would otherwise each pass on the ledger they read
    and the later one would commit over the other's units.

    `populate_existing` because, after waiting for the lock, the row is what is
    stored now, not the copy this session loaded before.
    """
    result = await session.execute(
        select(Asset)
        .where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def list_asset_transactions(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[list[AssetTransactionRead]]:
    asset = await _load_asset(session, asset_id, workspace_id)
    if asset is None:
        return None
    result = await session.execute(
        select(AssetTransaction)
        .where(AssetTransaction.asset_id == asset_id)
        .order_by(AssetTransaction.date.desc(), AssetTransaction.created_at.desc())
    )
    return [_tx_to_read(tx, asset) for tx in result.scalars().all()]


async def list_workspace_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    asset_id: Optional[uuid.UUID] = None,
    ticker: Optional[str] = None,
    kind: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    limit: int = 500,
) -> list[AssetTransactionRead]:
    """All ledger transactions in a workspace — powers the Transactions tab.

    Every filter is applied in SQL before the limit, so narrowing a range
    returns the newest rows *inside* it rather than filtering a page that
    was already truncated.
    """
    query = (
        select(AssetTransaction, Asset)
        .join(Asset, AssetTransaction.asset_id == Asset.id)
        .where(AssetTransaction.workspace_id == workspace_id)
    )
    if asset_id is not None:
        query = query.where(AssetTransaction.asset_id == asset_id)
    if ticker:
        query = query.where(Asset.ticker == ticker.upper())
    if kind in LEDGER_KINDS:
        query = query.where(AssetTransaction.kind == kind)
    if from_date is not None:
        query = query.where(AssetTransaction.date >= from_date)
    if to_date is not None:
        query = query.where(AssetTransaction.date <= to_date)
    query = query.order_by(
        AssetTransaction.date.desc(), AssetTransaction.created_at.desc()
    ).limit(limit)
    result = await session.execute(query)
    return [_tx_to_read(tx, asset) for tx, asset in result.all()]


async def reportable_gain(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    start: Optional[date] = None,
    end: Optional[date] = None,
) -> dict:
    """Reportable Gain for a workspace: the Realised Gain arising in Taxable
    Wallets, and nothing else. The only gain figure a tax calculation may
    consume (CONTEXT.md).

    `start`/`end` bound the sell dates (end exclusive) so a tax year can be
    asked for; the whole ledger is replayed regardless, because the average
    cost a sell books against depends on every buy before it.

    `non_reportable_gain` is the rest of the Realised Gain — tax-advantaged
    wallets, `other`, and holdings sitting in no wallet — reported so a caller
    can say what it left out instead of silently dropping it.

    Tax character is read from the wallet a holding sits in *now*, so moving a
    holding between wallets re-characterises gains already closed in earlier
    years. Fixing that needs the wallet a trade happened in, which the ledger
    does not record.
    """
    from app.services.owned_transfer_service import prepare_replay
    await prepare_replay(session, workspace_id, if_movements=True)
    rows = (
        await session.execute(
            select(AssetTransaction, AssetGroup.tax_treatment, Asset.type)
            .join(Asset, AssetTransaction.asset_id == Asset.id)
            .outerjoin(
                AssetGroup,
                (Asset.group_id == AssetGroup.id)
                & (AssetGroup.workspace_id == workspace_id),
            )
            .where(AssetTransaction.workspace_id == workspace_id)
        )
    ).all()

    ledgers: dict[uuid.UUID, list[AssetTransaction]] = {}
    treatments: dict[uuid.UUID, Optional[str]] = {}
    types: dict[uuid.UUID, Optional[str]] = {}
    for tx, treatment, asset_type in rows:
        ledgers.setdefault(tx.asset_id, []).append(tx)
        treatments[tx.asset_id] = treatment
        types[tx.asset_id] = asset_type

    reportable = Decimal("0")
    non_reportable = Decimal("0")
    complete = non_reportable_complete = True
    for asset_id, txs in ledgers.items():
        position = _recompute(txs, asset_type=types[asset_id])
        incomplete = not position.get("settlement_complete", True) or any(
            g is None and (start is None or d >= start) and (end is None or d < end)
            for d, g in position["realized_events"]
        )
        if incomplete:
            if treatments[asset_id] in REPORTABLE_TAX_TREATMENTS:
                complete = False
            else:
                non_reportable_complete = False
        gain = sum(
            (
                g
                for d, g in position["realized_events"]
                if g is not None and (start is None or d >= start) and (end is None or d < end)
            ),
            Decimal("0"),
        )
        if treatments[asset_id] in REPORTABLE_TAX_TREATMENTS:
            reportable += gain
        else:
            non_reportable += gain

    return {
        "reportable_gain": float(reportable.quantize(Decimal("0.01"))) if complete else None,
        "known_reportable_gain": float(reportable.quantize(Decimal("0.01"))),
        "basis_complete": complete,
        "non_reportable_gain": float(non_reportable.quantize(Decimal("0.01"))) if non_reportable_complete else None,
        "known_non_reportable_gain": float(non_reportable.quantize(Decimal("0.01"))),
        "non_reportable_basis_complete": non_reportable_complete,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }


def split_ratio_in_range(old_units: Optional[int], new_units: Optional[int]) -> bool:
    """Both sides of a split are whole numbers from 1 to `_MAX_SPLIT_UNITS`."""
    return (
        old_units is not None
        and new_units is not None
        and 0 < old_units <= _MAX_SPLIT_UNITS
        and 0 < new_units <= _MAX_SPLIT_UNITS
    )
def _validate(
    kind: str,
    quantity: Optional[Decimal],
    price: Optional[Decimal],
    *,
    fee: Optional[Decimal] = None,
    old_units: Optional[int] = None,
    new_units: Optional[int] = None,
) -> None:
    if kind not in _VALID_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="kind must be 'buy', 'sell' or 'split'",
        )
    if kind == "split":
        if not split_ratio_in_range(old_units, new_units):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "old_units and new_units must be whole numbers "
                    f"from 1 to {_MAX_SPLIT_UNITS}"
                ),
            )
        if old_units == new_units:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="old_units and new_units must differ",
            )
        if any(v is not None and v != 0 for v in (quantity, price, fee)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="a split has no quantity, price or fee",
            )
        return
    if old_units is not None or new_units is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="old_units and new_units only apply to a split",
        )
    if quantity is None or quantity <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="quantity must be > 0",
        )
    if price is None or price < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="price must be >= 0",
        )


async def add_transaction(
    session: AsyncSession,
    asset_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: AssetTransactionCreate,
) -> Optional[AssetRead]:
    from app.services.owned_transfer_service import guard_asset_mutation
    await guard_asset_mutation(session, workspace_id, {asset_id}, before_date=data.date)
    asset = await _lock_asset(session, asset_id, workspace_id)
    if asset is None:
        return None
    is_split = data.kind == "split"
    # Only a trade is rounded: a split must state no quantity at all, and that
    # is a fact about what was entered. Rounding a tiny nonzero quantity
    # first could make it pass as "no quantity".
    quantity = None if data.quantity is None else (
        data.quantity if is_split else stored_quantity(data.quantity)
    )
    _validate(
        data.kind, quantity, data.price,
        fee=data.fee, old_units=data.old_units, new_units=data.new_units,
    )
    if is_split:
        _raise_if_split_not_allowed(asset)
        _raise_if_split_in_future(data.date)
    new_tx = AssetTransaction(
        asset_id=asset.id,
        workspace_id=workspace_id,
        kind=data.kind,
        quantity=Decimal("0") if is_split else quantity,
        price=Decimal("0") if is_split else data.price,
        fee=Decimal("0") if is_split else (data.fee or Decimal("0")),
        date=data.date,
        source="manual",
        notes=data.notes,
        old_units=data.old_units,
        new_units=data.new_units,
        created_at=datetime.now(timezone.utc),
    )
    ledger = await _load_txs(session, asset.id)
    if is_split:
        _raise_if_movements_in_ledger(ledger)
        _raise_if_nothing_held_before(ledger, data.date)
    if data.kind in ("sell", "split"):
        # A reverse split can leave a later sell short of units, like a sell can.
        _raise_if_oversell(ledger + [new_tx], asset_type=asset.type)
    _raise_if_too_large_to_store(ledger + [new_tx], asset)
    session.add(new_tx)
    await session.flush()
    await recompute_and_cache(session, asset)
    await session.commit()
    return await asset_service.get_asset(session, asset.id, workspace_id)


async def update_transaction(
    session: AsyncSession,
    tx_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: AssetTransactionUpdate,
) -> Optional[AssetRead]:
    result = await session.execute(
        select(AssetTransaction).where(
            AssetTransaction.id == tx_id, AssetTransaction.workspace_id == workspace_id
        )
    )
    tx = result.scalar_one_or_none()
    if tx is None:
        return None
    from app.services.owned_transfer_service import guard_asset_mutation
    await guard_asset_mutation(
        session, workspace_id, {tx.asset_id}, transaction_ids={tx.id}, before_date=min(tx.date, data.date or tx.date)
    )
    # Resolve and lock the holding before anything is read off the row or
    # mutated: a buy this request only adds a note to may have been edited down
    # to fewer units while it waited, and the checks below have to see the units
    # that are stored, not the ones this session loaded earlier. Bailing out
    # after the setattr loop would also leave the edits pending in the session,
    # so a later commit in the same request would persist an update we reported
    # failed. The lock is taken before the ledger is read, so nothing lands
    # between the checks and the write.
    asset = await _lock_asset(session, tx.asset_id, workspace_id)
    if asset is None:
        return None
    # The row and the ledger it is measured against, as they stand once the
    # holding is locked (`populate_existing`): an instance already in the
    # identity map would otherwise come back with the values it had then.
    tx = await _reload_transaction(session, tx_id, workspace_id)
    if tx is None:
        return None
    _raise_if_provider_trade(tx, asset)
    fields = data.model_dump(exclude_unset=True)
    kind = fields.get("kind", tx.kind)
    if fields.get("quantity") is not None and kind != "split":
        # The checks below and the row that is written have to hold the same
        # number after rounding to the column's scale. A split
        # is left as stated, so a quantity on it is refused rather than
        # rounded down to the zero that "no quantity" looks like.
        fields["quantity"] = stored_quantity(fields["quantity"])
    if (kind == "split") != (tx.kind == "split"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "A split can't become a buy or a sell, or the other way round. "
                "Delete it and add a new entry."
            ),
        )
    # Validate the prospective ledger before mutating the row — editing a buy
    # down or a sell up could drive the position negative.
    edited = AssetTransaction(
        asset_id=tx.asset_id,
        kind=kind,
        quantity=fields.get("quantity", tx.quantity),
        price=fields.get("price", tx.price),
        fee=fields.get("fee", tx.fee),
        date=fields.get("date", tx.date),
        old_units=fields.get("old_units", tx.old_units),
        new_units=fields.get("new_units", tx.new_units),
        legacy_quantity_precision=tx.legacy_quantity_precision,
        created_at=tx.created_at,
    )
    _validate(
        edited.kind, edited.quantity, edited.price,
        fee=edited.fee, old_units=edited.old_units, new_units=edited.new_units,
    )

    others = [t for t in await _load_txs(session, tx.asset_id, refresh=True) if t.id != tx.id]
    if kind == "split":
        _raise_if_split_in_future(edited.date)
        _raise_if_movements_in_ledger(others)
        _raise_if_nothing_held_before(others, edited.date)
    _raise_if_oversell(others + [edited], asset_type=asset.type)
    _raise_if_too_large_to_store(others + [edited], asset)
    if kind == "split":
        # These stay 0 on a split; validation let through a null, which the
        # columns would reject.
        for key in ("quantity", "price", "fee"):
            fields.pop(key, None)
    elif edited.quantity != tx.quantity:
        tx.legacy_quantity_precision = False
    for key, value in fields.items():
        setattr(tx, key, value)
    await session.flush()
    await recompute_and_cache(session, asset)
    await session.commit()
    return await asset_service.get_asset(session, asset.id, workspace_id)


async def delete_transaction(
    session: AsyncSession, tx_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[AssetRead]:
    result = await session.execute(
        select(AssetTransaction).where(
            AssetTransaction.id == tx_id, AssetTransaction.workspace_id == workspace_id
        )
    )
    tx = result.scalar_one_or_none()
    if tx is None:
        return None
    from app.services.owned_transfer_service import guard_asset_mutation
    await guard_asset_mutation(session, workspace_id, {tx.asset_id}, transaction_ids={tx.id}, before_date=tx.date)
    # Asset lock first, as in update_transaction and delete_asset: the delete
    # of the entry flushes after it, never before.
    asset = await _lock_asset(session, tx.asset_id, workspace_id)
    if asset is None:
        return None
    # What is deleted and what the delete is measured against, as they stand
    # once the holding is locked: the row this session loaded may have been
    # edited into (or out of) a split since.
    tx = await _reload_transaction(session, tx_id, workspace_id)
    if tx is None:
        return None
    _raise_if_provider_trade(tx, asset)
    others = [t for t in await _load_txs(session, tx.asset_id, refresh=True) if t.id != tx.id]
    # The recompute would clamp a sell that needed the entry's units, which
    # changes the realized gain and can close the holding.
    if tx.kind in ("buy", "split") and _detect_oversell(others, asset_type=asset.type) is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"This {tx.kind} can't be deleted because a later sell depends on its units. "
                "Delete or edit that sell first."
            ),
        )
    _raise_if_oversell(others, asset_type=asset.type)
    _raise_if_too_large_to_store(others, asset)
    await session.delete(tx)
    await session.flush()
    await recompute_and_cache(session, asset)
    await session.commit()
    return await asset_service.get_asset(session, asset.id, workspace_id)


def _holding_to_buy_into(matches: list[Asset], ticker: str) -> Optional[Asset]:
    """The holding a buy by ticker consolidates onto, or None for a new one.

    A wallet can hold the same ticker twice, e.g. one typed by hand next to
    one a bank connection syncs. The buy goes to the hand-kept one, and to the
    synced one only when there is no other, where it adds to its history and
    the units stay the provider's. Two hand-kept ones leave no right answer,
    so the person records the buy on the holding they mean.
    """
    manual = [asset for asset in matches if asset.connection_id is None]
    if len(manual) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This wallet has {len(manual)} holdings of {ticker}. "
                "Record the buy on the holding itself."
            ),
        )
    return next(iter(manual or matches), None)


async def buy_into_holding(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetBuyCreate,
    *,
    market_provider: Optional[MarketPriceProvider] = None,
) -> AssetRead:
    """Record a buy, consolidating onto the existing ticker holding in the
    chosen wallet (`group_id`) or creating a new market-priced holding."""
    quantity = stored_quantity(data.quantity)
    _validate("buy", quantity, data.price)
    await ensure_group_in_workspace(session, data.group_id, workspace_id)
    ticker = data.ticker.upper()

    result = await session.execute(
        select(Asset)
        .where(
            Asset.workspace_id == workspace_id,
            Asset.ticker == ticker,
            Asset.valuation_method == "market_price",
            Asset.group_id == data.group_id,
            # An archived holding is put away: a buy never lands in it.
            Asset.is_archived.is_(False),
        )
        # Locked like the other ledger writes: its units are read below and
        # written after the quote lookup. By id, like the order import, so two
        # writers matching the same holdings never take them in opposite order.
        .order_by(Asset.id)
        .with_for_update()
    )
    asset = _holding_to_buy_into(list(result.scalars().all()), ticker)
    ledger = [] if asset is None else await _load_txs(session, asset.id)

    if asset is None:
        provider = market_provider or get_market_price_provider()
        quote = await provider.get_quote(ticker)
        if quote is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not fetch quote for {ticker}",
            )
        asset = Asset(
            user_id=user_id,
            workspace_id=workspace_id,
            # A contract names itself better than a quote feed does, and the
            # expiry is already in the symbol — `maturity_date` is where the
            # rest of the app looks for it.
            name=data.name or describe(ticker) or quote.name or ticker,
            type=_type_from_quote(quote.quote_type, ticker),
            maturity_date=expiry_of(ticker),
            currency=quote.currency,
            valuation_method="market_price",
            group_id=data.group_id,
            ticker=ticker,
            ticker_exchange=quote.exchange,
            last_price=Decimal(str(quote.price)),
            last_price_at=datetime.now(timezone.utc),
            logo_url=quote.logo_url,
            source="yfinance",
        )

    new_tx = AssetTransaction(
        workspace_id=workspace_id,
        kind="buy",
        quantity=quantity,
        price=data.price,
        fee=data.fee or Decimal("0"),
        date=data.date,
        source="manual",
        notes=data.notes,
        created_at=datetime.now(timezone.utc),
    )
    _raise_if_too_large_to_store(ledger + [new_tx], asset)
    session.add(asset)
    await session.flush()
    from app.services.owned_transfer_service import guard_asset_mutation
    await guard_asset_mutation(session, workspace_id, {asset.id}, before_date=data.date)
    new_tx.asset_id = asset.id
    session.add(new_tx)
    await session.flush()
    await recompute_and_cache(session, asset)
    await session.commit()
    result = await asset_service.get_asset(session, asset.id, workspace_id)
    if result is None:
        raise RuntimeError("Asset disappeared after ledger transaction")
    return result


def _type_from_quote(quote_type: Optional[str], ticker: Optional[str] = None) -> str:
    """Mirror the frontend's quoteType → asset type mapping so a holding
    created from the ledger lands on a sensible icon/type."""
    # An OCC symbol says what the instrument is on its face, and no quote type
    # can contradict it — a provider that does not recognise the contract sends
    # none at all, which is the usual case.
    if is_option_symbol(ticker):
        return OPTION_TYPE
    if is_cash_equivalent_ticker(ticker):
        return CASH_EQUIVALENT_TYPE
    mapping = {
        "EQUITY": "stock",
        "ETF": "etf",
        "CRYPTOCURRENCY": "crypto",
        "MUTUALFUND": "fund",
        "INDEX": "fund",
        "MONEYMARKET": CASH_EQUIVALENT_TYPE,
    }
    return mapping.get((quote_type or "").upper(), "investment")
