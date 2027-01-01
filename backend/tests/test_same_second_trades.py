"""Trades of one second give one holding, whichever of them the database returns first."""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import ColumnElement, Select, event
from sqlalchemy.orm import ORMExecuteState, Session

from app.models.asset_transaction import AssetTransaction
from tests.test_investment_evidence_integration import (
    _api_row,
    _confirm,
    _csv_row,
    _evidence,
    _json,
    _record,
    _upload,
)
from tests.test_investment_evidence_integration import venue as venue

pytestmark = pytest.mark.asyncio

EARLIER = "2026-01-01T12:00:00Z"
LATER = "2026-01-03T12:00:00Z"


@contextmanager
def returned_first(order: ColumnElement[Any]) -> Generator[None]:
    """Settle the order of ledger rows wherever a query leaves it to the database.

    PostgreSQL may return any: a row written later can land in front of an older one, in space a deleted row left.
    """

    def settle(state: ORMExecuteState) -> None:
        query = state.statement
        if isinstance(query, Select) and any(part["expr"] is AssetTransaction for part in query.column_descriptions):
            state.statement = query.order_by(order)

    event.listen(Session, "do_orm_execute", settle)
    try:
        yield
    finally:
        event.remove(Session, "do_orm_execute", settle)


@pytest.fixture(params=["buy", "sell"])
def either_first(request: pytest.FixtureRequest) -> Iterator[None]:
    with returned_first(AssetTransaction.kind != request.param):
        yield


async def _apply(v: SimpleNamespace, *sources: str) -> None:
    for source in sources:
        preview = await _evidence(v)
        record = _record(preview, source)
        decision = {"observation_ref": record["observation_ref"], "leg_key": record["leg_key"], "action": "apply"}
        await _confirm(v, preview, [decision])


async def _holding(v: SimpleNamespace) -> dict[str, Any]:
    response = await v.client.get("/api/assets", headers=v.headers)
    assert response.status_code == 200, response.text
    (holding,) = response.json()
    return holding


async def _tax_lots(v: SimpleNamespace, holding: dict[str, Any]) -> dict[str, Any]:
    return _json(await v.client.get(f"/api/assets/{holding['id']}/tax-lots", headers=v.headers))


async def _assert_bought_before_sold(v: SimpleNamespace, sold: int) -> None:
    """10 units at 5 and 10 at 8 cost 6.5 each, and `sold` of them went at 10."""
    left = 20 - sold
    holding = await _holding(v)
    assert Decimal(str(holding["units"])) == left
    assert Decimal(str(holding["realized_gain"])) == Decimal("3.5") * sold
    assert Decimal(str(holding["purchase_price"] or 0)) == Decimal("6.5") * left
    lots = await _tax_lots(v, holding)
    assert sum(lot["quantity"] for lot in lots["lots"]) == left
    assert [sale["gain"] for sale in lots["sales"]] == [3.5 * sold]


@pytest.mark.parametrize("sold", [10, 15, 20])
@pytest.mark.usefixtures("either_first")
async def test_imported_buy_and_sale_of_one_second(venue: SimpleNamespace, sold: int) -> None:
    rows = [
        _csv_row("held", Quantity="10", Price="5", Date=EARLIER),
        _csv_row("bought", Quantity="10", Price="8"),
        _csv_row("sold", Kind="Sell", Quantity=f"-{sold}", Price="10"),
    ]
    await _upload(venue, rows)
    await _apply(venue, "held", "bought", "sold")
    await _assert_bought_before_sold(venue, sold)


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("sold", [10, 15])
@pytest.mark.usefixtures("either_first")
async def test_synced_buy_and_sale_of_one_second(venue: SimpleNamespace, sold: int, newest_first: bool) -> None:
    history = [
        _api_row("held", quantity="10", amount="50", created_at=EARLIER),
        _api_row("bought", quantity="10", amount="80"),
        _api_row("sold", quantity=f"-{sold}", amount=f"-{sold * 10}", kind="sell"),
    ]
    (wallet,) = venue.history
    venue.history[wallet] = history[::-1] if newest_first else history
    venue.accounts[0]["balance"]["amount"] = str(20 - sold)
    venue.connection.settings = {"sync_assets": True}
    await venue.session.commit()
    for _ in range(2):
        _json(await venue.client.post(f"/api/connections/{venue.connection.id}/sync", headers=venue.headers))
        await _assert_bought_before_sold(venue, sold)


async def test_the_lot_left_of_two_buys_of_one_second(venue: SimpleNamespace) -> None:
    rows = [
        _csv_row("cheap", Quantity="10", Price="5"),
        _csv_row("dear", Quantity="10", Price="8"),
        _csv_row("sold", Kind="Sell", Quantity="-10", Price="10", Date=LATER),
    ]
    await _upload(venue, rows)
    await _apply(venue, "cheap", "dear", "sold")
    holding = await _holding(venue)
    left = []
    for order in (AssetTransaction.price.asc(), AssetTransaction.price.desc()):
        with returned_first(order):
            left.append((await _tax_lots(venue, holding))["lots"])
    assert left[0] == left[1]
