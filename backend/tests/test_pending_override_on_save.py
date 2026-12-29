"""Saving a pending synced charge takes it from the bank's clean-up only when a financial value changed."""

import json
import uuid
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
