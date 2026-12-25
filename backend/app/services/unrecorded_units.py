"""Units that entered or left a holding with no cash recorded: one-sided movements and unpriced trades.

A return counts them as money in or out at that day's close, so they are neither gain nor loss.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import MARKET_HISTORY_SOURCE, AssetValue, oldest_value_first
from app.services import asset_service

if TYPE_CHECKING:
    import uuid
    from collections.abc import Sequence
    from datetime import date
    from decimal import Decimal

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.asset import Asset

_SIDES = frozenset({"move_in", "move_out"})


def unrecorded(transactions: Sequence[AssetTransaction]) -> list[AssetTransaction]:
    """The rows whose money is unknown. A transfer whose two sides are both here on one day moves none."""
    sides: dict[tuple[object, date], set[str]] = {}
    for tx in transactions:
        sides.setdefault((_transfer(tx), tx.date), set()).add(tx.kind)
    return [
        tx
        for tx in transactions
        if (tx.kind in _SIDES and (_transfer(tx) is None or sides[_transfer(tx), tx.date] < _SIDES))
        or (tx.kind in {"buy", "sell"} and tx.price is None)
    ]


def _transfer(tx: AssetTransaction) -> object:
    return (tx.movement or {}).get("transfer_id")


async def closes(
    session: AsyncSession, assets: list[Asset], rows: Sequence[AssetTransaction]
) -> dict[uuid.UUID, Decimal]:
    """The close of each row's holding on the row's day, by row id, where one is stored."""
    if not rows:
        return {}
    stored = await session.execute(
        select(AssetValue.asset_id, AssetValue.date, AssetValue.price, AssetValue.source)
        .where(
            AssetValue.asset_id.in_({tx.asset_id for tx in rows}),
            AssetValue.date.in_({tx.date for tx in rows}),
            AssetValue.price > 0,
        )
        .order_by(*oldest_value_first())
    )
    counted = await asset_service.filled_prices_counted(session, assets)
    by_day = {
        (asset_id, day): price
        for asset_id, day, price, source in stored.all()
        if source != MARKET_HISTORY_SOURCE or asset_id in counted
    }
    return {tx.id: by_day[tx.asset_id, tx.date] for tx in rows if (tx.asset_id, tx.date) in by_day}


async def without_close(session: AsyncSession, assets: list[Asset], start: date, end: date) -> list[Asset]:
    """The holdings no return can be told for: units moved after `start` on a day with no close."""
    transactions = (
        await session.scalars(
            select(AssetTransaction).where(AssetTransaction.asset_id.in_([asset.id for asset in assets]))
        )
    ).all()
    kept = assets
    while True:
        ids = {asset.id for asset in kept}
        needing = [tx for tx in unrecorded([tx for tx in transactions if tx.asset_id in ids]) if start < tx.date <= end]
        known = await closes(session, kept, needing)
        missing = {tx.asset_id for tx in needing if tx.id not in known}
        # Leaving one side of a transfer out leaves the other side on its own.
        if not missing:
            return [asset for asset in assets if asset.id not in ids]
        kept = [asset for asset in kept if asset.id not in missing]
