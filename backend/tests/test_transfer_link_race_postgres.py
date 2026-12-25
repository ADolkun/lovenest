"""A transfer scan waits for a reimbursement link that is being saved.

The link is saved under a lock on its rows and nothing on those rows changes,
so a scan that only filtered on linked rows in its write would read the state
from before the commit. Real PostgreSQL, two sessions.
"""

import asyncio
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.reimbursement import ReimbursementAllocationInput
from app.services import reimbursement_service, transaction_service
from app.services.transfer_detection_service import detect_transfer_pairs

DAY = date(2025, 9, 10)


async def _household(session: AsyncSession) -> tuple[Transaction, Transaction, Transaction]:
    """Two rows a scan pairs, and a credit that reimburses the debit."""
    user = User(id=uuid.uuid4(), email="race@example.com", hashed_password="x", is_active=True)
    workspace = Workspace(id=uuid.uuid4(), name="Home", created_by_user_id=user.id, default_currency="BRL")
    accounts = [
        Account(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            name=name,
            type="checking",
            balance=Decimal(0),
            currency="BRL",
        )
        for name in ("Checking", "Savings")
    ]
    session.add(user)
    await session.flush()
    session.add(workspace)
    await session.flush()
    session.add_all(accounts)
    await session.flush()

    def row(account: Account, type_: str, description: str) -> Transaction:
        return Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            account_id=account.id,
            description=description,
            amount=Decimal(500),
            currency="BRL",
            date=DAY,
            effective_date=DAY,
            type=type_,
            source="manual",
            status="posted",
        )

    debit = row(accounts[0], "debit", "Transfer debit 500 REF50000")
    credit = row(accounts[1], "credit", "Transfer credit 500 REF50000")
    repayment = row(accounts[1], "credit", "Repayment")
    repayment.amount = Decimal(499)
    session.add_all([debit, credit, repayment])
    await session.commit()
    return debit, credit, repayment


async def test_a_scan_waits_for_the_link_being_saved(postgres_sessions: async_sessionmaker[AsyncSession]) -> None:
    async with postgres_sessions() as session:
        debit, credit, repayment = await _household(session)
    workspace_id = debit.workspace_id

    async with postgres_sessions() as linker, postgres_sessions() as scanner:
        # What the route does: lock the anchor, replace its links, then commit.
        anchor = await transaction_service.get_transaction(linker, debit.id, workspace_id, for_update=True)
        assert anchor is not None
        await reimbursement_service.replace_allocations(
            linker, anchor, [ReimbursementAllocationInput(counterpart_id=repayment.id, amount=Decimal(499))]
        )

        scan = asyncio.create_task(detect_transfer_pairs(scanner, workspace_id))
        done, _pending = await asyncio.wait({scan}, timeout=1.0)
        assert not done, "the scan wrote while the link still held its rows"

        await linker.commit()
        assert await asyncio.wait_for(scan, timeout=10) == 0
        await scanner.commit()

    async with postgres_sessions() as check:
        pairs = await check.scalars(
            select(Transaction.transfer_pair_id).where(Transaction.id.in_((debit.id, credit.id)))
        )
    assert list(pairs) == [None, None]
