"""Service-level tests for transfer_detection_service.

Tests: detect_transfer_pairs, unlink_transfer_pair.
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.category import Category
from app.models.import_log import ImportLog
from app.models.reconciliation import ReconciliationSuggestion
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services import account_service, import_log_service, transfer_detection_service
from app.services._query_filters import counts_as_pnl
from app.services.transfer_detection_service import (
    detect_transfer_pairs,
    unlink_transfer_pair,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_account(
    session: AsyncSession, user_id: uuid.UUID, name: str,
    acc_type: str = "checking",
) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=user_id, name=name,
        type=acc_type, balance=Decimal("0.00"), currency="BRL",
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


async def _add_txn(
    session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID,
    amount: float, txn_type: str, txn_date: date,
    source: str = "manual", description: str | None = None,
    currency: str = "BRL",
) -> Transaction:
    from datetime import datetime, timezone
    txn = Transaction(
        id=uuid.uuid4(), user_id=user_id, account_id=account_id,
        description=description or f"Transfer {txn_type} {amount} REF{int(amount * 100)}",
        amount=Decimal(str(amount)), date=txn_date, type=txn_type,
        source=source, currency=currency,
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()
    await session.refresh(txn)
    return txn


# ---------------------------------------------------------------------------
# detect_transfer_pairs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_detect_basic_pair(session: AsyncSession, test_user, test_workspace):
    """Detects a simple debit-credit pair across two accounts."""
    acc1 = await _make_account(session, test_user.id, "Account A")
    acc2 = await _make_account(session, test_user.id, "Account B")
    today = date.today()

    debit = await _add_txn(session, test_user.id, acc1.id, 500, "debit", today)
    credit = await _add_txn(session, test_user.id, acc2.id, 500, "credit", today)

    pairs_created = await detect_transfer_pairs(session, test_workspace.id)
    await session.commit()
    assert pairs_created == 1

    # Reload and verify
    await session.refresh(debit)
    await session.refresh(credit)
    assert debit.transfer_pair_id is not None
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_detect_with_candidate_ids(session: AsyncSession, test_user, test_workspace):
    """Only considers candidate debits when candidate_ids is provided."""
    acc1 = await _make_account(session, test_user.id, "Cand A")
    acc2 = await _make_account(session, test_user.id, "Cand B")
    today = date.today()

    debit1 = await _add_txn(session, test_user.id, acc1.id, 100, "debit", today)
    debit2 = await _add_txn(session, test_user.id, acc1.id, 200, "debit", today)
    await _add_txn(session, test_user.id, acc2.id, 100, "credit", today)
    await _add_txn(session, test_user.id, acc2.id, 200, "credit", today)

    # Only consider debit1 as candidate
    pairs = await detect_transfer_pairs(session, test_workspace.id, candidate_ids=[debit1.id])
    await session.commit()
    assert pairs == 1

    await session.refresh(debit1)
    await session.refresh(debit2)
    assert debit1.transfer_pair_id is not None
    assert debit2.transfer_pair_id is None


@pytest.mark.asyncio
async def test_detect_no_debits(session: AsyncSession, test_user, test_workspace):
    """Returns 0 when there are no debits."""
    acc = await _make_account(session, test_user.id, "No Debits")
    await _add_txn(session, test_user.id, acc.id, 100, "credit", date.today())

    pairs = await detect_transfer_pairs(session, test_workspace.id)
    assert pairs == 0


@pytest.mark.asyncio
async def test_detect_no_credits(session: AsyncSession, test_user, test_workspace):
    """Returns 0 when there are no credits."""
    acc = await _make_account(session, test_user.id, "No Credits")
    await _add_txn(session, test_user.id, acc.id, 100, "debit", date.today())

    pairs = await detect_transfer_pairs(session, test_workspace.id)
    assert pairs == 0


@pytest.mark.asyncio
async def test_detect_respects_date_tolerance(session: AsyncSession, test_user, test_workspace):
    """Only pairs transactions inside the window the rules ask for.

    The window used to be an argument to this function and is now a
    condition on a rule somebody can read and change. Two days is what
    ships, and what this asserts, because the point of moving it was to
    keep the behaviour and expose the number.
    """
    acc1 = await _make_account(session, test_user.id, "Tol A")
    acc2 = await _make_account(session, test_user.id, "Tol B")
    today = date.today()

    await _add_txn(session, test_user.id, acc1.id, 300, "debit", today)
    # Credit too far away (5 days)
    await _add_txn(session, test_user.id, acc2.id, 300, "credit", today + timedelta(days=5))

    pairs = await detect_transfer_pairs(session, test_workspace.id)
    assert pairs == 0


@pytest.mark.asyncio
async def test_detect_within_tolerance(session: AsyncSession, test_user, test_workspace):
    """Pairs transactions within tolerance."""
    acc1 = await _make_account(session, test_user.id, "In Tol A")
    acc2 = await _make_account(session, test_user.id, "In Tol B")
    today = date.today()

    debit = await _add_txn(session, test_user.id, acc1.id, 400, "debit", today)
    credit = await _add_txn(session, test_user.id, acc2.id, 400, "credit", today + timedelta(days=1))

    pairs = await detect_transfer_pairs(session, test_workspace.id)
    await session.commit()
    assert pairs == 1

    await session.refresh(debit)
    await session.refresh(credit)
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_detect_ignores_same_account(session: AsyncSession, test_user, test_workspace):
    """Does not pair debit and credit in the same account."""
    acc = await _make_account(session, test_user.id, "Same Acc")
    today = date.today()

    await _add_txn(session, test_user.id, acc.id, 100, "debit", today)
    await _add_txn(session, test_user.id, acc.id, 100, "credit", today)

    pairs = await detect_transfer_pairs(session, test_workspace.id)
    assert pairs == 0


@pytest.mark.asyncio
async def test_detect_different_amounts_no_pair(session: AsyncSession, test_user, test_workspace):
    """Does not pair transactions with different amounts."""
    acc1 = await _make_account(session, test_user.id, "Diff A")
    acc2 = await _make_account(session, test_user.id, "Diff B")
    today = date.today()

    await _add_txn(session, test_user.id, acc1.id, 100, "debit", today)
    await _add_txn(session, test_user.id, acc2.id, 200, "credit", today)

    pairs = await detect_transfer_pairs(session, test_workspace.id)
    assert pairs == 0


@pytest.mark.asyncio
async def test_detect_does_not_pair_unrelated_equal_amounts(
    session: AsyncSession, test_user, test_workspace,
):
    checking = await _make_account(session, test_user.id, "Checking")
    card = await _make_account(session, test_user.id, "Card", acc_type="credit_card")
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, card.id, 15, "debit", today,
        description="LINK.COM* SIMPLEFIN BR",
    )
    credit = await _add_txn(
        session, test_user.id, checking.id, 15, "credit", today,
        description="Zelle payment from OMKAR",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 0
    assert debit.transfer_pair_id is None
    assert credit.transfer_pair_id is None


@pytest.mark.asyncio
async def test_detect_requires_compatible_transfer_families(
    session: AsyncSession, test_user, test_workspace,
):
    checking = await _make_account(session, test_user.id, "Checking")
    card = await _make_account(session, test_user.id, "Card", acc_type="credit_card")
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, checking.id, 5, "debit", today,
        description="Acorns Invest Transfer",
    )
    credit = await _add_txn(
        session, test_user.id, card.id, 5, "credit", today,
        description="AUTOMATIC PAYMENT - THANK",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 0
    assert debit.transfer_pair_id is None
    assert credit.transfer_pair_id is None


@pytest.mark.asyncio
async def test_detect_requires_same_reference_within_transfer_family(
    session: AsyncSession, test_user, test_workspace,
):
    first = await _make_account(session, test_user.id, "First Checking")
    second = await _make_account(session, test_user.id, "Second Checking")
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, first.id, 25, "debit", today,
        description="Zelle payment JPM11112222 to Alex",
    )
    credit = await _add_txn(
        session, test_user.id, second.id, 25, "credit", today,
        description="Zelle payment Conf# 99990000 from Sam",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 0
    assert debit.transfer_pair_id is None
    assert credit.transfer_pair_id is None


@pytest.mark.asyncio
async def test_detect_does_not_treat_counterparty_name_as_reference(
    session: AsyncSession, test_user, test_workspace,
):
    first = await _make_account(session, test_user.id, "First Checking")
    second = await _make_account(session, test_user.id, "Second Checking")
    today = date.today()
    await _add_txn(
        session, test_user.id, first.id, 25, "debit", today,
        description="Zelle JPM11112222 to ALEXANDER",
    )
    await _add_txn(
        session, test_user.id, second.id, 25, "credit", today,
        description="Zelle Conf# 99990000 from ALEXANDER",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 0


@pytest.mark.asyncio
async def test_detect_zelle_bac_and_confirmation_reference(
    session: AsyncSession, test_user, test_workspace,
):
    first = await _make_account(session, test_user.id, "Joint Checking")
    second = await _make_account(session, test_user.id, "Student Checking")
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, first.id, 50, "debit", today,
        description="Zelle payment to DOE Conf# fake1234x",
    )
    credit = await _add_txn(
        session, test_user.id, second.id, 50, "credit", today,
        description="Zelle payment from JANE DOE BACfake1234x",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 1
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_detect_generic_deposits_need_apple_cash_account(
    session: AsyncSession, test_user, test_workspace,
):
    first = await _make_account(session, test_user.id, "First Checking")
    second = await _make_account(session, test_user.id, "Second Checking")
    today = date.today()
    await _add_txn(
        session, test_user.id, first.id, 2.64, "debit", today,
        description="Deposit",
    )
    await _add_txn(
        session, test_user.id, second.id, 2.64, "credit", today,
        description="Deposit",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 0


@pytest.mark.asyncio
async def test_detect_apple_cash_deposit_pair(
    session: AsyncSession, test_user, test_workspace,
):
    card = await _make_account(session, test_user.id, "Card")
    apple_cash = await _make_account(session, test_user.id, "Apple Cash")
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, card.id, 2.64, "debit", today,
        description="Deposit",
    )
    credit = await _add_txn(
        session, test_user.id, apple_cash.id, 2.64, "credit", today,
        description="Deposit",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 1
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_detect_card_payment_with_matching_evidence(
    session: AsyncSession, test_user, test_workspace,
):
    checking = await _make_account(session, test_user.id, "Checking")
    card = await _make_account(session, test_user.id, "Card", acc_type="credit_card")
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, checking.id, 100, "debit", today,
        description="CHASE CREDIT CRD AUTOPAY PPD ID: 123",
    )
    credit = await _add_txn(
        session, test_user.id, card.id, 100, "credit", today,
        description="AUTOMATIC PAYMENT - THANK",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 1
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_detect_card_payment_with_asymmetric_capital_one_description(
    session: AsyncSession, test_user, test_workspace,
):
    checking = await _make_account(session, test_user.id, "Checking")
    card = await _make_account(session, test_user.id, "Card", acc_type="credit_card")
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, checking.id, 1500, "debit", today,
        description="CAPITAL ONE",
    )
    credit = await _add_txn(
        session, test_user.id, card.id, 1500, "credit", today,
        description="CAPITAL ONE MOBILE PYMT",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 1
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_detect_card_payments_do_not_cross_issuers(
    session: AsyncSession, test_user, test_workspace,
):
    checking = await _make_account(session, test_user.id, "Checking")
    chase_card = await _make_account(
        session, test_user.id, "Chase Card", acc_type="credit_card"
    )
    capital_one_card = await _make_account(
        session, test_user.id, "Venture X", acc_type="credit_card"
    )
    today = date.today()
    chase_debit = await _add_txn(
        session, test_user.id, checking.id, 200, "debit", today,
        description="CHASE CREDIT CRD AUTOPAY PPD ID: 123",
    )
    capital_one_debit = await _add_txn(
        session, test_user.id, checking.id, 200, "debit", today,
        description="CAPITAL ONE CRCARDPMT",
    )
    capital_one_credit = await _add_txn(
        session, test_user.id, capital_one_card.id, 200, "credit", today,
        description="AUTOMATIC PAYMENT - THANK",
    )
    chase_credit = await _add_txn(
        session, test_user.id, chase_card.id, 200, "credit", today,
        description="AUTOMATIC PAYMENT - THANK",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 2
    assert chase_debit.transfer_pair_id == chase_credit.transfer_pair_id
    assert capital_one_debit.transfer_pair_id == capital_one_credit.transfer_pair_id
    assert chase_debit.transfer_pair_id != capital_one_debit.transfer_pair_id


@pytest.mark.asyncio
async def test_detect_wells_fargo_auto_pay(
    session: AsyncSession, test_user, test_workspace,
):
    checking = await _make_account(session, test_user.id, "Checking")
    card = await _make_account(
        session, test_user.id, "Wells Fargo Card", acc_type="credit_card"
    )
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, checking.id, 90, "debit", today,
        description="WF CREDIT CARD AUTO PAY 1234",
    )
    credit = await _add_txn(
        session, test_user.id, card.id, 90, "credit", today,
        description="AUTOMATIC PAYMENT - THANK",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 1
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_empty_candidate_ids_do_not_scan_history(
    session: AsyncSession, test_user, test_workspace,
):
    first = await _make_account(session, test_user.id, "First Checking")
    second = await _make_account(session, test_user.id, "Second Checking")
    today = date.today()
    debit = await _add_txn(session, test_user.id, first.id, 100, "debit", today)
    credit = await _add_txn(session, test_user.id, second.id, 100, "credit", today)

    assert await detect_transfer_pairs(
        session, test_workspace.id, candidate_ids=[]
    ) == 0
    assert debit.transfer_pair_id is None
    assert credit.transfer_pair_id is None


@pytest.mark.asyncio
async def test_detect_does_not_pair_different_currencies(
    session: AsyncSession, test_user, test_workspace,
):
    acc1 = await _make_account(session, test_user.id, "USD")
    acc2 = await _make_account(session, test_user.id, "EUR")
    today = date.today()
    debit = await _add_txn(
        session, test_user.id, acc1.id, 100, "debit", today, currency="USD"
    )
    credit = await _add_txn(
        session, test_user.id, acc2.id, 100, "credit", today, currency="EUR"
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 0
    assert debit.transfer_pair_id is None
    assert credit.transfer_pair_id is None


@pytest.mark.asyncio
async def test_detect_excludes_opening_balance(session: AsyncSession, test_user, test_workspace):
    """Opening balance transactions are excluded from pairing."""
    acc1 = await _make_account(session, test_user.id, "OB A")
    acc2 = await _make_account(session, test_user.id, "OB B")
    today = date.today()

    await _add_txn(session, test_user.id, acc1.id, 1000, "debit", today, source="opening_balance")
    await _add_txn(session, test_user.id, acc2.id, 1000, "credit", today)

    pairs = await detect_transfer_pairs(session, test_workspace.id)
    assert pairs == 0


@pytest.mark.asyncio
async def test_detect_greedy_closest_date(session: AsyncSession, test_user, test_workspace):
    """Greedy matching picks the closest date first."""
    acc1 = await _make_account(session, test_user.id, "Greedy A")
    acc2 = await _make_account(session, test_user.id, "Greedy B")
    today = date.today()

    debit = await _add_txn(session, test_user.id, acc1.id, 500, "debit", today)
    await _add_txn(session, test_user.id, acc2.id, 500, "credit", today + timedelta(days=2))
    close_credit = await _add_txn(session, test_user.id, acc2.id, 500, "credit", today)

    pairs = await detect_transfer_pairs(session, test_workspace.id)
    await session.commit()
    assert pairs == 1

    await session.refresh(debit)
    await session.refresh(close_credit)
    assert debit.transfer_pair_id == close_credit.transfer_pair_id


# ---------------------------------------------------------------------------
# unlink_transfer_pair
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unlink_transfer_pair(session: AsyncSession, test_user, test_workspace):
    """Unlinks a transfer pair, clearing transfer_pair_id on both."""
    acc1 = await _make_account(session, test_user.id, "Unlink A")
    acc2 = await _make_account(session, test_user.id, "Unlink B")
    today = date.today()

    debit = await _add_txn(session, test_user.id, acc1.id, 250, "debit", today)
    credit = await _add_txn(session, test_user.id, acc2.id, 250, "credit", today)

    await detect_transfer_pairs(session, test_workspace.id)
    await session.commit()
    await session.refresh(debit)
    pair_id = debit.transfer_pair_id
    assert pair_id is not None

    unlinked = await unlink_transfer_pair(session, test_workspace.id,pair_id)
    await session.commit()
    assert unlinked == 2

    await session.refresh(debit)
    await session.refresh(credit)
    assert debit.transfer_pair_id is None
    assert credit.transfer_pair_id is None


@pytest.mark.asyncio
async def test_unlinked_legs_count_in_pnl_until_given_a_transfer_category(
    session: AsyncSession, test_user, test_workspace,
):
    """What the unlink dialog warns about (issue #1160).

    Unlinking only clears the pair id: a leg with no category starts
    counting in income and expense totals, while a leg whose category is
    flagged `treat_as_transfer` keeps it and stays out, and giving a leg
    such a category takes it out again.
    """
    acc1 = await _make_account(session, test_user.id, "Report A")
    acc2 = await _make_account(session, test_user.id, "Report B")
    today = date.today()
    transfers = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Transfers", treat_as_transfer=True,
    )
    session.add(transfers)
    await session.commit()

    debit = await _add_txn(session, test_user.id, acc1.id, 1374.96, "debit", today)
    credit = await _add_txn(session, test_user.id, acc2.id, 1374.96, "credit", today)
    credit.category_id = transfers.id
    await session.commit()
    await detect_transfer_pairs(session, test_workspace.id)
    await session.commit()
    await session.refresh(debit)
    pair_id = debit.transfer_pair_id
    assert pair_id is not None

    async def pnl_ids() -> set[uuid.UUID]:
        rows = await session.execute(
            select(Transaction.id).where(
                Transaction.workspace_id == test_workspace.id,
                counts_as_pnl(Transaction.category_id),
            )
        )
        return set(rows.scalars())

    assert (await pnl_ids()) == set()

    await unlink_transfer_pair(session, test_workspace.id, pair_id)
    await session.commit()
    await session.refresh(debit)
    await session.refresh(credit)

    # Nothing but the link changes: same categories, same amounts.
    assert debit.category_id is None
    assert credit.category_id == transfers.id
    assert debit.amount == credit.amount == Decimal("1374.96")
    assert (await pnl_ids()) == {debit.id}

    debit.category_id = transfers.id
    await session.commit()

    assert (await pnl_ids()) == set()


@pytest.mark.asyncio
async def test_unlink_nonexistent_pair(session: AsyncSession, test_user, test_workspace):
    """Unlinking a nonexistent pair returns 0."""
    unlinked = await unlink_transfer_pair(session, test_workspace.id,uuid.uuid4())
    assert unlinked == 0


# ---------------------------------------------------------------------------
# Reverse-direction candidate_ids detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_candidate_credit_matches_existing_debit(session: AsyncSession, test_user, test_workspace):
    """When candidate_ids contains only a credit, it pairs with an existing debit.

    Simulates: Account A synced first (debit already exists), then Account B
    syncs and imports the matching credit.
    """
    acc1 = await _make_account(session, test_user.id, "Rev A")
    acc2 = await _make_account(session, test_user.id, "Rev B")
    today = date.today()

    # Existing debit (from a previous sync)
    debit = await _add_txn(session, test_user.id, acc1.id, 750, "debit", today)

    # New credit just imported
    credit = await _add_txn(session, test_user.id, acc2.id, 750, "credit", today)

    # Only the credit is in candidate_ids (second sync)
    pairs = await detect_transfer_pairs(session, test_workspace.id, candidate_ids=[credit.id])
    await session.commit()
    assert pairs == 1

    await session.refresh(debit)
    await session.refresh(credit)
    assert debit.transfer_pair_id is not None
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_candidate_debit_matches_existing_credit(session: AsyncSession, test_user, test_workspace):
    """When candidate_ids contains only a debit, it pairs with an existing credit.

    Simulates: Account B synced first (credit already exists), then Account A
    syncs and imports the matching debit.
    """
    acc1 = await _make_account(session, test_user.id, "Fwd A")
    acc2 = await _make_account(session, test_user.id, "Fwd B")
    today = date.today()

    # Existing credit (from a previous sync)
    credit = await _add_txn(session, test_user.id, acc2.id, 600, "credit", today)

    # New debit just imported
    debit = await _add_txn(session, test_user.id, acc1.id, 600, "debit", today)

    # Only the debit is in candidate_ids (second sync)
    pairs = await detect_transfer_pairs(session, test_workspace.id, candidate_ids=[debit.id])
    await session.commit()
    assert pairs == 1

    await session.refresh(debit)
    await session.refresh(credit)
    assert debit.transfer_pair_id is not None
    assert debit.transfer_pair_id == credit.transfer_pair_id


@pytest.mark.asyncio
async def test_reverse_detection_does_not_pair_two_old_transactions(session: AsyncSession, test_user, test_workspace):
    """Reverse detection must not pair two transactions that are both outside candidate_ids."""
    acc1 = await _make_account(session, test_user.id, "Guard A")
    acc2 = await _make_account(session, test_user.id, "Guard B")
    acc3 = await _make_account(session, test_user.id, "Guard C")
    today = date.today()

    # Two old unpaired transactions that could match each other
    old_debit = await _add_txn(session, test_user.id, acc1.id, 300, "debit", today)
    old_credit = await _add_txn(session, test_user.id, acc2.id, 300, "credit", today)

    # A new unrelated credit (different amount) triggers detection
    new_credit = await _add_txn(session, test_user.id, acc3.id, 999, "credit", today)

    pairs = await detect_transfer_pairs(session, test_workspace.id, candidate_ids=[new_credit.id])
    await session.commit()
    assert pairs == 0

    # Old transactions must remain unpaired
    await session.refresh(old_debit)
    await session.refresh(old_credit)
    assert old_debit.transfer_pair_id is None
    assert old_credit.transfer_pair_id is None


@pytest.mark.asyncio
async def test_both_sides_imported_together(session: AsyncSession, test_user, test_workspace):
    """When both debit and credit are new (same sync), both are in candidate_ids."""
    acc1 = await _make_account(session, test_user.id, "Both A")
    acc2 = await _make_account(session, test_user.id, "Both B")
    today = date.today()

    debit = await _add_txn(session, test_user.id, acc1.id, 200, "debit", today)
    credit = await _add_txn(session, test_user.id, acc2.id, 200, "credit", today)

    pairs = await detect_transfer_pairs(
        session, test_workspace.id, candidate_ids=[debit.id, credit.id],
    )
    await session.commit()
    assert pairs == 1

    await session.refresh(debit)
    await session.refresh(credit)
    assert debit.transfer_pair_id == credit.transfer_pair_id


async def _suggestions(session: AsyncSession, workspace_id) -> list[ReconciliationSuggestion]:
    result = await session.execute(
        select(ReconciliationSuggestion).where(
            ReconciliationSuggestion.workspace_id == workspace_id
        )
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_uncorroborated_pair_is_neither_linked_nor_suggested(
    session: AsyncSession, test_user, test_workspace,
):
    """Upstream's rules would link or ask; Lovenest's evidence gate removes
    the candidate before any rule sees it."""
    checking = await _make_account(session, test_user.id, "Checking")
    card = await _make_account(session, test_user.id, "Card", acc_type="credit_card")
    today = app_today()
    debit = await _add_txn(
        session, test_user.id, checking.id, 40, "debit", today, description="VENMO 40.00",
    )
    credit = await _add_txn(
        session, test_user.id, card.id, 40, "credit", today + timedelta(days=1),
        description="AMAZON REFUND 40.00",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 0
    assert debit.transfer_pair_id is None
    assert credit.transfer_pair_id is None
    assert await _suggestions(session, test_workspace.id) == []


@pytest.mark.asyncio
async def test_corroborated_leg_wins_over_an_uncorroborated_rival(
    session: AsyncSession, test_user, test_workspace,
):
    """An evidence-less rival must not make the corroborated pair ambiguous."""
    first = await _make_account(session, test_user.id, "Joint Checking")
    second = await _make_account(session, test_user.id, "Student Checking")
    third = await _make_account(session, test_user.id, "Payroll Checking")
    today = app_today()
    debit = await _add_txn(
        session, test_user.id, first.id, 50, "debit", today,
        description="Zelle payment to DOE Conf# fake1234x",
    )
    credit = await _add_txn(
        session, test_user.id, second.id, 50, "credit", today,
        description="Zelle payment from JANE DOE BACfake1234x",
    )
    rival = await _add_txn(
        session, test_user.id, third.id, 50, "credit", today,
        description="PAYROLL DEPOSIT",
    )

    assert await detect_transfer_pairs(session, test_workspace.id) == 1
    assert debit.transfer_pair_id is not None
    assert debit.transfer_pair_id == credit.transfer_pair_id
    assert rival.transfer_pair_id is None
    assert await _suggestions(session, test_workspace.id) == []


async def _chain(session, user_id, amount=801.56):
    """Money moved A -> B, then B -> C, the same amount on the same day."""
    a, b, c = [await _make_account(session, user_id, name) for name in ("Chain A", "Chain B", "Chain C")]
    today = date.today()
    rows = {
        "a_out": await _add_txn(session, user_id, a.id, amount, "debit", today),
        "b_in": await _add_txn(session, user_id, b.id, amount, "credit", today),
        "b_out": await _add_txn(session, user_id, b.id, amount, "debit", today),
        "c_in": await _add_txn(session, user_id, c.id, amount, "credit", today),
    }
    return rows


async def _pair_of(session, row):
    await session.refresh(row)
    return row.transfer_pair_id


@pytest.mark.asyncio
async def test_a_same_amount_chain_through_one_account_is_paired(session, test_user, test_workspace):
    """A's debit could reach B or C, and C's credit could come from A or B,
    but only one pairing explains all four rows: A to B, then B to C."""
    rows = await _chain(session, test_user.id)

    assert await detect_transfer_pairs(session, test_workspace.id) == 2
    await session.commit()

    assert await _pair_of(session, rows["a_out"]) == await _pair_of(session, rows["b_in"]) is not None
    assert await _pair_of(session, rows["b_out"]) == await _pair_of(session, rows["c_in"]) is not None
    assert rows["a_out"].transfer_pair_id != rows["b_out"].transfer_pair_id


@pytest.mark.asyncio
async def test_a_chain_arriving_in_one_sync_is_paired(session, test_user, test_workspace):
    rows = await _chain(session, test_user.id)

    pairs = await detect_transfer_pairs(
        session, test_workspace.id, candidate_ids=[row.id for row in rows.values()]
    )
    await session.commit()
    assert pairs == 2


@pytest.mark.asyncio
async def test_a_chain_is_not_paired_when_a_contender_was_not_examined(session, test_user, test_workspace):
    """Only A's debit is new: B's debit, which contests C's credit, is not
    among the rows a sync examines, so the cluster is not known whole."""
    rows = await _chain(session, test_user.id)

    pairs = await detect_transfer_pairs(session, test_workspace.id, candidate_ids=[rows["a_out"].id])
    await session.commit()
    assert pairs == 0
    assert await _pair_of(session, rows["a_out"]) is None


@pytest.mark.asyncio
async def test_two_complete_pairings_stay_a_question(session, test_user, test_workspace):
    """Two debits and two credits of one amount on four accounts pair whole
    in two ways, so nothing is linked."""
    accounts = [await _make_account(session, test_user.id, f"Twin {i}") for i in range(4)]
    today = date.today()
    rows = [
        await _add_txn(session, test_user.id, accounts[0].id, 300, "debit", today),
        await _add_txn(session, test_user.id, accounts[1].id, 300, "debit", today),
        await _add_txn(session, test_user.id, accounts[2].id, 300, "credit", today),
        await _add_txn(session, test_user.id, accounts[3].id, 300, "credit", today),
    ]

    assert await detect_transfer_pairs(session, test_workspace.id) == 0
    await session.commit()
    for row in rows:
        assert await _pair_of(session, row) is None


@pytest.mark.asyncio
async def test_a_debit_with_two_credits_and_one_left_over_stays_a_question(session, test_user, test_workspace):
    accounts = [await _make_account(session, test_user.id, f"Spare {i}") for i in range(3)]
    today = date.today()
    debit = await _add_txn(session, test_user.id, accounts[0].id, 300, "debit", today)
    await _add_txn(session, test_user.id, accounts[1].id, 300, "credit", today)
    await _add_txn(session, test_user.id, accounts[2].id, 300, "credit", today)

    assert await detect_transfer_pairs(session, test_workspace.id) == 0
    await session.commit()
    assert await _pair_of(session, debit) is None


@pytest.mark.asyncio
async def test_a_chain_near_a_pair_made_in_pass_one_stays_a_question(session, test_user, test_workspace):
    """E to F pairs on its own, two days before the chain. Its rows were also
    candidates for the chain's, so the chain is not settled by elimination."""
    rows = await _chain(session, test_user.id)
    e, f = [await _make_account(session, test_user.id, name) for name in ("Chain E", "Chain F")]
    earlier = date.today() - timedelta(days=2)
    e_out = await _add_txn(session, test_user.id, e.id, 801.56, "debit", earlier)
    f_in = await _add_txn(session, test_user.id, f.id, 801.56, "credit", earlier)

    assert await detect_transfer_pairs(session, test_workspace.id) == 1
    await session.commit()

    assert await _pair_of(session, e_out) == await _pair_of(session, f_in) is not None
    for row in rows.values():
        assert await _pair_of(session, row) is None


@pytest.mark.parametrize(
    ("leg", "side"),
    [
        pytest.param("debit", "anchor", id="the debit is the anchor"),
        pytest.param("debit", "counterpart", id="the debit is a counterpart"),
        pytest.param("credit", "anchor", id="the credit is the anchor"),
        pytest.param("credit", "counterpart", id="the credit is a counterpart"),
    ],
)
async def test_detect_rechecks_links_saved_before_it_writes_the_pair(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    leg: str,
    side: str,
) -> None:
    checking = await _make_account(session, test_user.id, "Checking")
    savings = await _make_account(session, test_user.id, "Savings")
    day = date.today()
    out = await _add_txn(session, test_user.id, checking.id, 500, "debit", day)
    into = await _add_txn(session, test_user.id, savings.id, 500, "credit", day)
    linked_leg = out if leg == "debit" else into
    other = await _add_txn(
        session, test_user.id, checking.id, 500, "credit" if leg == "debit" else "debit", day - timedelta(days=20)
    )
    anchor, counterpart = (linked_leg, other) if side == "anchor" else (other, linked_leg)
    link_pair = transfer_detection_service._link_pair

    async def link_then_pair(
        db: AsyncSession, workspace_id: uuid.UUID, first: Transaction, second: Transaction
    ) -> uuid.UUID | None:
        db.add(
            ReimbursementAllocation(
                workspace_id=workspace_id,
                anchor_id=anchor.id,
                counterpart_id=counterpart.id,
                amount=Decimal("500.00"),
            )
        )
        await db.flush()
        monkeypatch.setattr(transfer_detection_service, "_link_pair", link_pair)
        return await link_pair(db, workspace_id, first, second)

    monkeypatch.setattr(transfer_detection_service, "_link_pair", link_then_pair)

    assert await detect_transfer_pairs(session, test_workspace.id) == 0
    await session.commit()
    await session.refresh(out)
    await session.refresh(into)
    assert (out.transfer_pair_id, into.transfer_pair_id) == (None, None)
    assert (await session.execute(select(ReconciliationSuggestion))).first() is None


@pytest.mark.parametrize("removal", ["import undo", "account deletion"])
async def test_deleting_one_leg_in_bulk_frees_the_other(
    session: AsyncSession, test_user: User, test_workspace: Workspace, removal: str
) -> None:
    stays = await _make_account(session, test_user.id, "Stays")
    goes = await _make_account(session, test_user.id, "Goes")
    kept = await _add_txn(session, test_user.id, stays.id, 500, "debit", app_today())
    other = await _add_txn(session, test_user.id, goes.id, 500, "credit", app_today())
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=goes.id,
        filename="statement.csv", format="csv", transaction_count=1,
    )
    session.add(log)
    await session.flush()
    other.import_id = log.id
    kept.transfer_pair_id = other.transfer_pair_id = uuid.uuid4()
    await session.commit()

    if removal == "import undo":
        await import_log_service.undo_transaction_import(session, test_workspace.id, log)
    else:
        assert await account_service.delete_account(session, goes.id, test_workspace.id)

    await session.refresh(kept)
    assert kept.transfer_pair_id is None
