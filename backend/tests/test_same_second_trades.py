"""Trades of one second give one holding, whichever of them the database returns first."""

import io
import json
import uuid
import zipfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import permutations
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import ColumnElement, Select, event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from app.models.asset_transaction import AssetTransaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services import backup_service
from app.services.asset_transaction_service import _detect_oversell, _recompute
from app.services.tax_lots import build_lots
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


@pytest.fixture(params=["buy", "sell", None])
def either_first(request: pytest.FixtureRequest) -> Iterator[None]:
    """Return buys first, sales first, or what the database itself makes of it."""
    with returned_first(AssetTransaction.kind != request.param) if request.param else nullcontext():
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
            lots = (await _tax_lots(venue, holding))["lots"]
            left.append([(lot["quantity"], lot["unit_price"]) for lot in lots])
    assert left == [[(10, 8)], [(10, 8)]]


def _row(kind: str, quantity: int = 0, price: int = 0, *, day: int = 2, **more: int) -> AssetTransaction:
    when = datetime(2026, 1, day, 12, tzinfo=UTC)
    return AssetTransaction(
        kind=kind, quantity=Decimal(quantity), price=Decimal(price), date=when.date(), created_at=when, **more
    )


HELD = _row("buy", 20, 5, day=1)
TIED: dict[str, tuple[str, list[AssetTransaction], list[tuple[int, int]]]] = {
    "buys": ("crypto", [_row("buy", 10, 5), _row("buy", 10, 8), _row("sell", 10, 10, day=3)], [(10, 35)]),
    "buys with a fee": (
        "crypto",
        [_row("buy", 10, 5), _row("buy", 10, 5, fee=10), _row("sell", 10, 10, day=3)],
        [(10, 45)],
    ),
    "sells": ("crypto", [HELD, _row("sell", 10, 10), _row("sell", 5, 12)], [(10, 50), (5, 35)]),
    "sells at a price": ("crypto", [HELD, _row("sell", 10, 10), _row("sell", 5, 10)], [(5, 25), (10, 50)]),
    "sells past zero": ("crypto", [HELD, _row("sell", 20, 10), _row("sell", 20, 20)], [(20, 100), (0, 0)]),
    "split": (
        "stock",
        [_row("buy", 10, 10, day=1), _row("split", old_units=1, new_units=2), _row("buy", 5, 6), _row("sell", 5, 7)],
        [(5, 9)],
    ),
    "option there and back": ("option", [_row("sell", 1, 3), _row("buy", 1, 1)], [(1, 200)]),
    "option past zero": ("option", [_row("buy", 1, 5, day=1), _row("sell", 1, 10), _row("sell", 1, 20)], [(1, 500)]),
}


@pytest.mark.parametrize("case", TIED)
async def test_every_order_of_the_rows_replays_alike(case: str) -> None:
    asset_type, rows, sold = TIED[case]
    seen = set()
    for order in map(list, permutations(rows)):
        position = _recompute(order, asset_type=asset_type)
        lots = build_lots(order, as_of=date(2026, 2, 1), asset_type=asset_type)
        assert [(sale["quantity"], sale["gain"]) for sale in lots["sales"]] == sold
        assert position["realized_gain"] == sum(gain for _, gain in sold)
        seen.add(str((position, lots, _detect_oversell(order, asset_type=asset_type))))
    assert len(seen) == 1


def _old_archive(workspace: Workspace, entity: str = "asset_orders", **more: list[dict[str, Any]]) -> bytes:
    """Build an archive of an order import whose rows share one entry time: all sold before more is bought that day."""
    trades = [
        ("held", "buy", "5", "2024-12-01"),
        ("sold", "sell", "10", "2024-12-02"),
        ("again", "buy", "8", "2024-12-02"),
    ]
    imported = {"asset_id": _archived("holding"), "source": "import", "import_id": _archived("file"), "quantity": "10"}
    rows = [
        {"id": _archived(name), "kind": kind, "price": price, "date": day, "fee": "0", **imported}
        | {"created_at": "2026-08-30T09:15:00.123456+00:00", "movement": None}
        for name, kind, price, day in trades
    ]
    holding = {"id": _archived("holding"), "name": "S", "type": "crypto", "currency": "USD"}
    log = {"id": _archived("file"), "filename": "o.csv", "format": "csv", "transaction_count": 3}
    return backup_service.build_backup_archive(
        {
            "metadata.json": {
                "format_version": backup_service.FORMAT_VERSION,
                "content": "data",
                "workspace_id": str(workspace.id),
                "workspace_name": workspace.name,
                "entity_counts": {"assets": 1, "import_logs": 1, "asset_transactions": 3},
            },
            "assets.json": [{**holding, "valuation_method": "market_price"}],
            "import_logs.json": [{**log, "entity": entity}],
            "asset_transactions.json": rows + more.pop("asset_transactions", []),
            **{f"{name}.json": entries for name, entries in more.items()},
        }
    )


def _archived(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, name))


async def test_an_archive_from_before_migration_195_keeps_the_order_of_its_file(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    result = await backup_service.restore_backup_bytes(
        session,
        data=_old_archive(test_workspace),
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.data,
        mode=backup_service.BackupRestoreMode.new_workspace,
    )
    restored = select(AssetTransaction).where(AssetTransaction.workspace_id == result.workspace_id)
    for order in map(list, permutations(await session.scalars(restored))):
        assert _recompute(order)["realized_gain"] == 50


@pytest.mark.parametrize(
    ("more", "places"),
    [
        ({}, {"held": 0, "sold": 1, "again": 2}),
        ({"entity": "asset_evidence"}, {}),
        ({"investment_legs": [{"asset_transaction_id": _archived("sold")}]}, {}),
        *(
            ({"asset_transactions": [{"asset_id": _archived("holding"), "kind": kind}]}, {})
            for kind in ("move_in", "move_out", "fee")
        ),
    ],
    ids=["orders", "evidence", "a linked sale", "a transfer in", "a transfer out", "a fee"],
)
async def test_what_a_restore_leaves_as_it_was(
    test_workspace: Workspace, more: dict[str, Any], places: dict[str, int]
) -> None:
    with zipfile.ZipFile(io.BytesIO(_old_archive(test_workspace, **more))) as archive:
        rows = json.loads(archive.read("asset_transactions.json"))
        found = backup_service._places_in_order_files(archive, rows)  # noqa: SLF001 -- the restore's own helper
    assert found == {_archived(name): place for name, place in places.items()}
