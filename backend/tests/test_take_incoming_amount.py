"""The stored money figures of a row follow the amount its bank or file reports."""

import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services import fx_rate_service
from app.services.transaction_match_service import take_incoming_amount

DAY = date(2025, 6, 15)
# Units per USD: one USD is 5 BRL, one EUR is 1.25 USD.
RATES = {"BRL": Decimal("5"), "EUR": Decimal("0.8")}


async def _row(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    *,
    account_currency: str = "BRL",
    currency: str = "USD",
    stored: dict[str, object] | None = None,
) -> Transaction:
    account = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Account",
        type="checking",
        currency=account_currency,
        balance=Decimal("0"),
    )
    values: dict[str, object] = {"amount": Decimal("10.00"), "type": "debit", "source": "sync", **(stored or {})}
    row = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        account_id=account.id,
        currency=currency,
        date=DAY,
        description="Shop",
        **values,
    )
    session.add_all([account, row])
    session.add_all(
        FxRate(base_currency="USD", quote_currency=code, date=DAY, rate=rate, source="test")
        for code, rate in RATES.items()
    )
    await session.commit()
    return row


def _money(row: Transaction) -> tuple[object, ...]:
    return (
        row.amount,
        row.amount_primary,
        row.amount_primary_typed,
        row.amount_primary_typed_currency,
        row.amount_account,
        row.amount_account_source,
    )


def _typed(figure: str) -> dict[str, object]:
    return {
        "amount_primary": Decimal(figure),
        "amount_primary_typed": Decimal(figure),
        "amount_primary_typed_currency": "BRL",
    }


@pytest.mark.parametrize(
    ("account_currency", "currency", "stored", "incoming", "expected"),
    [
        pytest.param(
            "BRL",
            "USD",
            {**_typed("47.00"), "amount_account": Decimal("47.00"), "amount_account_source": "user"},
            "20.00",
            ("20.00", "100.00", None, None, "100.00", None),
            id="typed figure for the old amount goes",
        ),
        pytest.param(
            "BRL",
            "USD",
            {"amount_primary": Decimal("51.00"), "amount_account": Decimal("51.00"), "amount_account_source": "bank"},
            "20.00",
            ("20.00", "100.00", None, None, "100.00", None),
            id="bank figure for the old amount goes",
        ),
        pytest.param(
            "USD",
            "EUR",
            {"amount_primary": Decimal("62.50"), "amount_account": Decimal("13.00"), "amount_account_source": "bank"},
            "20.00",
            ("20.00", "125.00", None, None, "25.00", None),
            id="account in a third currency",
        ),
        # No rate to XAU is stored, so the row's earlier one converts.
        pytest.param(
            "BRL",
            "XAU",
            {"amount_primary": Decimal("50.00"), "fx_rate_used": Decimal("5")},
            "20.00",
            ("20.00", "100.00", None, None, "100.00", None),
            id="no rate at hand",
        ),
        pytest.param(
            "BRL",
            "XAU",
            {**_typed("47.00"), "fx_rate_used": Decimal("4.7")},
            "20.00",
            ("20.00", "94.00", None, None, "94.00", None),
            id="no rate at hand, typed figure",
        ),
        pytest.param(
            "BRL",
            "BRL",
            {"amount_primary": Decimal("10.00")},
            "20.00",
            ("20.00", "20.00", None, None, None, None),
            id="row in the account's currency",
        ),
        pytest.param(
            "BRL",
            "USD",
            {**_typed("47.00"), "amount_account": Decimal("47.00"), "amount_account_source": "user"},
            "10.00",
            ("10.00", "47.00", "47.00", "BRL", "47.00", "user"),
            id="same amount keeps what was typed",
        ),
        pytest.param(
            "BRL",
            "USD",
            {**_typed("47.00"), "amount_account": Decimal("47.00"), "amount_account_source": "user"},
            "10.0000001",
            ("10.00", "47.00", "47.00", "BRL", "47.00", "user"),
            id="same cents keeps what was typed",
        ),
    ],
)
async def test_money_figures_follow_the_new_amount(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    account_currency: str,
    currency: str,
    stored: dict[str, object],
    incoming: str,
    expected: tuple[str | None, ...],
) -> None:
    row = await _row(
        session, test_user, test_workspace, account_currency=account_currency, currency=currency, stored=stored
    )

    await take_incoming_amount(session, row, Decimal(incoming))
    await session.commit()
    await session.refresh(row)

    figures = [None if value is None else str(value) for value in _money(row)]
    assert figures == list(expected)


async def test_a_conversion_past_the_column_does_not_stop_the_sync(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    row = await _row(session, test_user, test_workspace, stored=_typed("47.00"))

    await take_incoming_amount(session, row, Decimal("5000000000000.00"))
    await session.commit()
    await session.refresh(row)

    assert (row.amount, row.amount_primary, row.amount_primary_typed) == (
        Decimal("5000000000000.00"),
        Decimal("47.00"),
        None,
    )


async def test_a_rate_fetched_for_the_new_amount_is_stored_by_the_callers_commit(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    row = await _row(session, test_user, test_workspace, currency="JPY")
    held: list[bool] = []

    async def fetch(_session: AsyncSession, _day: date) -> int:
        held.append(fx_rate_service._caller_commits.get())
        return 0

    with patch.object(fx_rate_service, "sync_rates", fetch):
        await take_incoming_amount(session, row, Decimal("20.00"))

    assert held == [True]
