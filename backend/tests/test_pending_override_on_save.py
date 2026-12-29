"""Saving a pending synced charge takes it from the bank's clean-up only when a financial value changed."""

import json
import uuid
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.transaction import Transaction
from app.schemas.transaction import TransactionUpdate
from app.services.pending_transaction_service import reconcile_pending
from app.services.transaction_service import update_transaction
from tests.test_pending_transaction_service import DAY, NOW, coverage, pending_case

__all__ = ["pending_case"]

# What the web dialog sends for this save; its own test fails when the dialog starts sending something else.
_DIALOG_SAVE = Path(__file__).parents[2] / "frontend/src/test/fixtures/pending-category-save.json"
_STORED: dict[str, object] = {"amount_primary": Decimal("20.00"), "fx_rate_used": Decimal("0.2000000000")}

Case = tuple[BankConnection, Account, Transaction]


def _claimed(row: Transaction) -> bool:
    return bool((row.sync_metadata or {}).get("pending_manual_override"))


async def _save(session: AsyncSession, row: Transaction, changes: dict[str, Any]) -> Transaction:
    saved = await update_transaction(
        session,
        row.id,
        row.workspace_id,
        row.user_id,
        TransactionUpdate.model_validate(changes),
    )
    assert saved is not None
    return saved


async def test_the_dialogs_category_save_leaves_the_charge_to_be_retired(
    session: AsyncSession, client: AsyncClient, auth_headers: dict[str, str], pending_case: Case
) -> None:
    _, account, row = pending_case
    category = Category(
        id=uuid.uuid4(),
        user_id=row.user_id,
        workspace_id=row.workspace_id,
        name="Dining",
        icon="tag",
        color="#000000",
    )
    session.add(category)
    await session.commit()
    payload = json.loads(_DIALOG_SAVE.read_text()) | {"category_id": str(category.id)}

    response = await client.patch(f"/api/transactions/{row.id}", json=payload, headers=auth_headers)

    assert response.status_code == 200
    await session.refresh(row)
    assert row.category_id == category.id
    assert not _claimed(row)
    await reconcile_pending(session, account.id, [], coverage(NOW))
    await reconcile_pending(session, account.id, [], coverage(NOW + timedelta(days=2)))
    assert row.is_ignored


@pytest.mark.parametrize(
    "changes",
    [
        {"notes": "Another #tag"},
        {"description": "Lunch"},
        {"is_ignored": False, "exclude_from_pnl": False},
        {"effective_bill_date": None},
        {"amount": "100"},
        {"amount": 100.0},
        {"date": DAY.isoformat(), "type": "debit", "currency": "brl", "status": "pending"},
        _STORED,
        {"amount_primary": 20.0, "fx_rate_used": "0.2"},
        {"splits": {"share_type": "equal", "splits": []}},
    ],
)
async def test_a_value_sent_back_unchanged_does_not_claim_the_charge(
    session: AsyncSession, pending_case: Case, changes: dict[str, Any]
) -> None:
    row = pending_case[2]
    row.amount_primary, row.fx_rate_used = Decimal("20.00"), Decimal("0.2000000000")
    await session.commit()

    assert not _claimed(await _save(session, row, changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"is_ignored": True},
        {"exclude_from_pnl": True},
        {"effective_bill_date": date(2026, 11, 10).isoformat()},
        {"type": "credit"},
        {"currency": "USD"},
        {"status": "posted"},
        {"amount_primary": "21.00"},
        {"fx_rate_used": "0.21"},
        {"amount_primary": None, "fx_rate_used": None},
    ],
)
async def test_a_changed_financial_value_claims_the_charge(
    session: AsyncSession, pending_case: Case, changes: dict[str, Any]
) -> None:
    row = pending_case[2]
    row.amount_primary, row.fx_rate_used = Decimal("20.00"), Decimal("0.2000000000")
    await session.commit()

    assert _claimed(await _save(session, row, changes))


async def test_moving_the_charge_claims_it_and_resending_its_account_does_not(
    session: AsyncSession, pending_case: Case
) -> None:
    _, account, row = pending_case
    other = Account(
        id=uuid.uuid4(),
        user_id=row.user_id,
        workspace_id=row.workspace_id,
        name="Wallet",
        type="checking",
        balance=Decimal(0),
        currency="BRL",
    )
    session.add(other)
    await session.commit()

    assert not _claimed(await _save(session, row, {"account_id": str(account.id)}))
    assert _claimed(await _save(session, row, {"account_id": str(other.id)}))


async def test_splitting_the_charge_claims_it(session: AsyncSession, pending_case: Case) -> None:
    row = pending_case[2]
    group = Group(id=uuid.uuid4(), user_id=row.user_id, workspace_id=row.workspace_id, name="Flat")
    session.add(group)
    member = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=row.workspace_id, name="Alex")
    session.add(member)
    await session.commit()

    saved = await _save(
        session,
        row,
        {"splits": {"share_type": "equal", "splits": [{"group_member_id": str(member.id)}]}},
    )

    assert _claimed(saved)


@pytest.mark.parametrize(
    ("stored", "sent"),
    [(None, None), (Decimal("0.1234567891"), 0.1234567891)],
    ids=["no-conversion", "ten-decimal-rate"],
)
async def test_resending_a_stored_rate_does_not_claim_the_charge(
    session: AsyncSession, pending_case: Case, stored: Decimal | None, sent: float | None
) -> None:
    row = pending_case[2]
    row.amount_primary, row.fx_rate_used = None, stored
    await session.commit()

    assert not _claimed(await _save(session, row, {"fx_rate_used": sent}))


_SPLITS: dict[str, list[dict[str, str]]] = {
    "equal": [{}, {}],
    "exact": [{"share_amount": "60.00"}, {"share_amount": "40.00"}],
    "percent": [{"share_pct": "60"}, {"share_pct": "40"}],
}


async def _split_charge(
    session: AsyncSession, row: Transaction, share_type: str, typed: list[dict[str, str]] | None = None
) -> list[dict[str, str]]:
    """Split the charge between people, then forget that splitting claimed it."""
    typed = typed or _SPLITS[share_type]
    group = Group(id=uuid.uuid4(), user_id=row.user_id, workspace_id=row.workspace_id, name="Flat")
    session.add(group)
    members = [
        GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=row.workspace_id, name=name)
        for name in ("Alex", "Sam", "Kim")[: len(typed)]
    ]
    session.add_all(members)
    await session.commit()
    shares = [{"group_member_id": str(m.id)} | share for m, share in zip(members, typed, strict=True)]
    await _save(session, row, {"splits": {"share_type": share_type, "splits": shares}})
    row.sync_metadata = {k: v for k, v in (row.sync_metadata or {}).items() if k != "pending_manual_override"}
    await session.commit()
    return shares


@pytest.mark.parametrize("share_type", list(_SPLITS))
async def test_resending_the_stored_splits_in_any_order_does_not_claim_the_charge(
    session: AsyncSession, pending_case: Case, share_type: str
) -> None:
    row = pending_case[2]
    shares = await _split_charge(session, row, share_type)

    saved = await _save(session, row, {"notes": "Shared", "splits": {"share_type": share_type, "splits": shares[::-1]}})

    assert not _claimed(saved)


async def test_resending_percentages_finer_than_the_column_does_not_claim_the_charge(
    session: AsyncSession, pending_case: Case
) -> None:
    row = pending_case[2]
    thirds = [{"share_pct": "33.333"}, {"share_pct": "33.333"}, {"share_pct": "33.334"}]
    shares = await _split_charge(session, row, "percent", thirds)

    assert not _claimed(await _save(session, row, {"splits": {"share_type": "percent", "splits": shares}}))


@pytest.mark.parametrize(
    ("share_type", "sent_type", "sent"),
    [
        ("equal", "equal", lambda shares: shares[:1]),
        ("equal", "equal", lambda _: []),
        ("equal", "percent", lambda shares: [s | {"share_pct": "50"} for s in shares]),
        ("exact", "exact", lambda shares: [s | {"share_amount": "50.00"} for s in shares]),
        ("percent", "percent", lambda shares: [s | {"share_pct": "50"} for s in shares]),
        # The same figures, as percentages of the 100.00 charge instead of amounts.
        (
            "exact",
            "percent",
            lambda shares: [{"group_member_id": s["group_member_id"], "share_pct": s["share_amount"]} for s in shares],
        ),
    ],
    ids=["a-member-left", "removed", "another-rule", "other-amounts", "other-percentages", "same-figures"],
)
async def test_changing_the_splits_claims_the_charge(
    session: AsyncSession,
    pending_case: Case,
    share_type: str,
    sent_type: str,
    sent: Callable[[list[dict[str, str]]], list[dict[str, str]]],
) -> None:
    row = pending_case[2]
    shares = await _split_charge(session, row, share_type)

    saved = await _save(session, row, {"splits": {"share_type": sent_type, "splits": sent(shares)}})

    assert _claimed(saved)


async def test_splitting_the_charge_across_categories_claims_it(session: AsyncSession, pending_case: Case) -> None:
    row = pending_case[2]
    categories = [
        Category(
            id=uuid.uuid4(),
            user_id=row.user_id,
            workspace_id=row.workspace_id,
            name=name,
            icon="tag",
            color="#000000",
        )
        for name in ("Dining", "Travel")
    ]
    session.add_all(categories)
    await session.commit()
    lines = [{"category_id": str(c.id), "amount": "50.00"} for c in categories]

    saved = await _save(session, row, {"category_lines": {"share_type": "exact", "lines": lines}})

    assert _claimed(saved)


async def test_recording_a_payback_on_an_incoming_charge_claims_it(session: AsyncSession, pending_case: Case) -> None:
    row = pending_case[2]
    row.type = "credit"
    group = Group(id=uuid.uuid4(), user_id=row.user_id, workspace_id=row.workspace_id, name="Flat")
    session.add(group)
    me, payer = (
        GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=row.workspace_id, name=name, is_self=is_self)
        for name, is_self in (("Alex", True), ("Sam", False))
    )
    session.add_all([me, payer])
    await session.commit()
    payback = {
        "group_id": str(group.id),
        "to_member_id": str(me.id),
        "payers": [{"member_id": str(payer.id), "amount": "100.00"}],
    }

    assert _claimed(await _save(session, row, {"payback": payback}))
