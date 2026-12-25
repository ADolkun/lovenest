"""Two charges on one day: the one stored last is the latest, whatever order the rows come back in."""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import Transaction
from app.schemas.forecast import CardRecurringKindEnum
from app.services.card_recurring_service import detect_card_recurring
from app.services.recurring_detector_service import detect_recurring_patterns
from tests.test_card_recurring import _card_workspace

TODAY = date(2026, 6, 20)
STORED = datetime(2026, 6, 20, 12, tzinfo=UTC)


async def _charges(
    session: AsyncSession, *, per_month: int, later_first: bool, plan_months: int = 0
) -> tuple[uuid.UUID, uuid.UUID]:
    """Charges of one size up to June, with a second, smaller one on the last day, beside a monthly plan."""
    user_id, workspace, card, _ = await _card_workspace(session)
    days = [date(2026, month, day) for month in range(1, 7) for day in range(10, 10 + per_month)]
    plan = [(date(2026 - (month > 6), month, 5), "70.00") for month in range(12, 0, -1)][:plan_months]
    charges = [*plan, *((day, "20.00") for day in days), (days[-1], "19.00")]
    rows = [
        Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            workspace_id=workspace.id,
            account_id=card.id,
            description="NETFLIX.COM",
            amount=Decimal(amount),
            amount_primary=Decimal(amount),
            currency="BRL",
            date=day,
            effective_date=day,
            type="debit",
            source="manual",
            status="posted",
            created_at=STORED + timedelta(minutes=number),
        )
        for number, (day, amount) in enumerate(charges)
    ]
    latest = rows[-1].id
    for row in reversed(rows) if later_first else rows:
        session.add(row)
        await session.flush()
    await session.commit()
    return workspace.id, latest


@pytest.mark.asyncio
@pytest.mark.parametrize("later_first", [False, True])
async def test_the_recurring_pattern_ends_with_the_charge_stored_last(session: AsyncSession, later_first: bool) -> None:
    workspace_id, latest = await _charges(session, per_month=1, later_first=later_first)

    found = await detect_recurring_patterns(session, workspace_id, reference_date=TODAY)

    [item] = found.items
    assert item.sample_transaction_ids[-1] == latest


@pytest.mark.asyncio
@pytest.mark.parametrize("later_first", [False, True])
async def test_the_card_row_shows_the_charge_stored_last(session: AsyncSession, later_first: bool) -> None:
    workspace_id, _ = await _charges(session, per_month=4, later_first=later_first)

    found = await detect_card_recurring(session, workspace_id, reference_date=TODAY)

    [item] = found.items
    assert item.last_amount == Decimal("19.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("later_first", [False, True])
async def test_purchases_beside_a_plan_end_with_the_charge_stored_last(
    session: AsyncSession, later_first: bool
) -> None:
    """These rows go through the amount bands, which hand them on sorted by amount."""
    workspace_id, _ = await _charges(session, per_month=1, later_first=later_first, plan_months=12)

    found = await detect_card_recurring(session, workspace_id, reference_date=TODAY)

    purchases = {item.kind: item for item in found.items}[CardRecurringKindEnum.HABIT]
    assert purchases.last_amount == Decimal("19.00")
