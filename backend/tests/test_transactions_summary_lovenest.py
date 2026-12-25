"""The transaction list's footer on the shapes Lovenest reads its own way."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.category import Category
from app.services.transaction_service import get_transactions
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from tests import test_pnl_totals_agree as totals


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repaid", "status", "query", "income", "expense"),
    [
        ("40.00", "posted", {}, 0, 60),
        # What is repaid beyond the expense is income.
        ("120.00", "posted", {}, 20, 0),
        ("40.00", "pending", {}, 0, 60),
        # Picked accounts follow cash.
        ("40.00", "posted", {"account_id": "cash"}, 40, 100),
        ("40.00", "posted", {"type": "expense"}, 0, 60),
        ("40.00", "posted", {"pnl_group": "expenses"}, 0, 60),
        ("40.00", "posted", {"category_id": "dinner"}, 0, 60),
    ],
    ids=[
        "partly",
        "beyond-the-expense",
        "pending-expense",
        "account-filter",
        "expense-type",
        "expense-group",
        "category",
    ],
)
async def test_the_footer_takes_off_what_was_repaid(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    repaid: str,
    status: str,
    query: dict[str, str],
    income: int,
    expense: int,
) -> None:
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Cash",
        type="checking",
        balance=Decimal(0),
        currency="BRL",
    )
    dinner = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Dinner",
        icon="tag",
        color="#000000",
    )
    salary = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Pay",
        icon="tag",
        color="#000000",
        is_income=True,
    )
    session.add_all([account, dinner, salary])
    await session.flush()
    day = app_today() - timedelta(days=1)
    bill, payback = (
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            category_id=category.id,
            description=description,
            amount=Decimal(amount),
            currency="BRL",
            date=day,
            type=type_,
            source="manual",
            status=state,
        )
        for description, type_, amount, category, state in (
            ("DINNER", "debit", "100.00", dinner, status),
            ("PAYBACK", "credit", repaid, salary, "posted"),
        )
    )
    session.add_all([bill, payback])
    await session.flush()
    session.add(
        ReimbursementAllocation(
            workspace_id=test_workspace.id,
            anchor_id=bill.id,
            counterpart_id=payback.id,
            amount=Decimal(repaid),
        )
    )
    await session.commit()
    ids = {"cash": str(account.id), "dinner": str(dinner.id)}

    resp = await client.get(
        "/api/transactions",
        params={name: ids.get(value, value) for name, value in query.items()},
        headers=auth_headers,
    )

    assert resp.status_code == 200
    summary = resp.json()["summary"]
    assert (summary["income"], summary["expense"]) == (income, expense)


@pytest.mark.asyncio
@pytest.mark.parametrize("seat", ["payer", "member"])
async def test_the_footer_gives_each_seat_its_share_of_money_back(
    session: AsyncSession,
    clean_db: None,
    seat: str,
) -> None:
    seats = await totals._shared_workspace_split(session)
    user_id, workspace_id = seats[seat]

    _, _, footer = await get_transactions(session, workspace_id, user_id, user_pnl_only=True, include_summary=True)

    assert footer is not None
    assert (float(footer["expense"]), float(footer["income"])) == (totals.SPLIT_EXPENSES[seat], 0)
