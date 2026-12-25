"""What the fork adds to upstream's reimbursement links.

A card payment or a transfer leg can't be linked, a leg whose other side is
gone can, links follow their rows to another workspace, and a split saved
while a link is being saved sees the link.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.account import Account
from app.models.category import Category
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.group import GroupCreate, GroupMemberCreate
from app.schemas.reimbursement import ReimbursementAllocationInput
from app.schemas.transaction_split import TransactionSplitInput, TransactionSplitsInput
from app.services import group_service, reimbursement_service, split_service, transaction_service
from app.services.reimbursement_netting import reimbursement_offset_parts

DAY = date(2025, 9, 10)
BANK_PAYMENT_TEXT = "CHASE CREDIT CRD AUTOPAY"
CARD_PAYMENT_TEXT = "AUTOMATIC PAYMENT - THANK YOU"


@dataclass
class Household:
    session: AsyncSession
    user: User
    workspace: Workspace

    async def account(self, kind: str = "checking", workspace: Workspace | None = None) -> Account:
        account = Account(
            id=uuid.uuid4(),
            user_id=self.user.id,
            workspace_id=(workspace or self.workspace).id,
            name=kind,
            type=kind,
            balance=Decimal(0),
            currency="BRL",
        )
        self.session.add(account)
        await self.session.flush()
        return account

    async def row(self, account: Account, type_: str, amount: str = "100", **extra: object) -> Transaction:
        values: dict[str, object] = {
            "id": uuid.uuid4(),
            "user_id": self.user.id,
            "workspace_id": account.workspace_id,
            "account_id": account.id,
            "description": "Row",
            "amount": Decimal(amount),
            "currency": "BRL",
            "date": DAY,
            "effective_date": DAY,
            "type": type_,
            "source": "manual",
            "status": "posted",
        }
        transaction = Transaction(**(values | extra))
        self.session.add(transaction)
        await self.session.flush()
        return transaction


async def _household(session: AsyncSession) -> Household:
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex}@example.com",
        hashed_password="x",
        is_active=True,
        is_superuser=False,
        is_verified=True,
        preferences={"currency_display": "BRL"},
    )
    session.add(user)
    await session.flush()
    workspace = await _workspace(session, user, "Home")
    return Household(session, user, workspace)


async def _workspace(session: AsyncSession, user: User, name: str) -> Workspace:
    workspace = Workspace(id=uuid.uuid4(), name=name, created_by_user_id=user.id, default_currency="BRL")
    session.add(workspace)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=workspace.id, user_id=user.id, role="owner"))
    await session.flush()
    return workspace


async def _link(session: AsyncSession, anchor: Transaction, counterpart: Transaction, amount: str) -> None:
    await reimbursement_service.replace_allocations(
        session, anchor, [ReimbursementAllocationInput(counterpart_id=counterpart.id, amount=Decimal(amount))]
    )


async def _offered(session: AsyncSession, row: Transaction) -> set[uuid.UUID]:
    found = await reimbursement_service.find_candidates(session, row, looking_for="counterparts")
    return {candidate.id for candidate in found}


async def _netted(home: Household) -> Decimal:
    parts = await reimbursement_offset_parts(
        home.session, home.user.id, DAY, DAY + timedelta(days=1), workspace_id=home.workspace.id
    )
    return sum((part.amount for part in parts), Decimal(0))


@pytest.mark.parametrize(
    ("account", "type_", "text"),
    [
        pytest.param("checking", "debit", BANK_PAYMENT_TEXT, id="the-bank-debit"),
        pytest.param("credit_card", "credit", CARD_PAYMENT_TEXT, id="the-card-credit"),
    ],
)
@pytest.mark.usefixtures("clean_db")
async def test_a_card_payment_cannot_be_linked(session: AsyncSession, account: str, type_: str, text: str) -> None:
    home = await _household(session)
    payment = await home.row(await home.account(account), type_, description=text)
    other = await home.row(await home.account(), "credit" if type_ == "debit" else "debit")

    with pytest.raises(ValueError, match="transfer"):
        await _link(session, other, payment, "100")
    with pytest.raises(ValueError, match="transfer"):
        await _link(session, payment, other, "100")
    assert payment.id not in await _offered(session, other)


@pytest.mark.usefixtures("clean_db")
async def test_a_leg_of_a_transfer_cannot_be_linked(session: AsyncSession) -> None:
    home = await _household(session)
    pair = uuid.uuid4()
    sent = await home.row(await home.account(), "debit", transfer_pair_id=pair)
    received = await home.row(await home.account("savings"), "credit", transfer_pair_id=pair)
    bought = await home.row(await home.account(), "debit")

    with pytest.raises(ValueError, match="transfer"):
        await _link(session, bought, received, "100")
    with pytest.raises(ValueError, match="transfer"):
        await _link(session, sent, await home.row(await home.account(), "credit"), "100")
    assert received.id not in await _offered(session, bought)


@pytest.mark.usefixtures("clean_db")
async def test_a_leg_whose_other_side_is_gone_can_be_linked(session: AsyncSession) -> None:
    home = await _household(session)
    checking = await home.account()
    bought = await home.row(checking, "debit")
    orphan = await home.row(checking, "credit", "60", transfer_pair_id=uuid.uuid4())

    assert orphan.id in await _offered(session, bought)
    await _link(session, bought, orphan, "60")

    assert await _netted(home) != 0


async def _becomes_a_transfer_leg(home: Household, row: Transaction) -> None:
    row.transfer_pair_id = uuid.uuid4()
    other = "credit" if row.type == "debit" else "debit"
    await home.row(await home.account("savings"), other, transfer_pair_id=row.transfer_pair_id)


async def _reads_as_a_card_payment(home: Household, row: Transaction) -> None:
    if row.type == "debit":
        row.description = BANK_PAYMENT_TEXT
    else:
        row.account_id = (await home.account("credit_card")).id
        row.description = CARD_PAYMENT_TEXT


async def _moves_to_a_transfer_category(home: Household, row: Transaction) -> None:
    moved = Category(
        id=uuid.uuid4(),
        user_id=home.user.id,
        workspace_id=home.workspace.id,
        name="Moved",
        treat_as_transfer=True,
    )
    home.session.add(moved)
    await home.session.flush()
    row.category_id = moved.id


@pytest.mark.parametrize("leave", [_becomes_a_transfer_leg, _reads_as_a_card_payment, _moves_to_a_transfer_category])
@pytest.mark.parametrize("side", [0, 1], ids=["anchor", "counterpart"])
@pytest.mark.usefixtures("clean_db")
async def test_a_side_that_becomes_a_transfer_nets_nothing(
    session: AsyncSession, side: int, leave: Callable[[Household, Transaction], Awaitable[None]]
) -> None:
    home = await _household(session)
    checking = await home.account()
    rows = (await home.row(checking, "debit"), await home.row(checking, "credit", "60"))
    await _link(session, rows[0], rows[1], "60")
    assert await _netted(home) != 0

    await leave(home, rows[side])
    await session.flush()

    assert await _netted(home) == 0


@pytest.mark.usefixtures("clean_db")
async def test_a_link_still_nets_after_its_account_closes(session: AsyncSession) -> None:
    home = await _household(session)
    closing = await home.account()
    bought = await home.row(await home.account(), "debit")
    repaid = await home.row(closing, "credit", "60")
    await _link(session, bought, repaid, "60")
    counted = await _netted(home)

    closing.is_closed = True
    await session.flush()

    assert await _netted(home) == counted


async def _check_rehoming(session: AsyncSession) -> None:
    home = await _household(session)
    card, checking = await home.account("credit_card"), await home.account()
    charge = await home.row(card, "debit", "80")
    repayment = await home.row(checking, "credit", "50")
    handout = await home.row(await home.account("wallet"), "credit", "15")
    await reimbursement_service.replace_allocations(
        session,
        charge,
        [
            ReimbursementAllocationInput(counterpart_id=repayment.id, amount=Decimal(50)),
            ReimbursementAllocationInput(counterpart_id=handout.id, amount=Decimal(15)),
        ],
    )
    elsewhere = await _workspace(session, home.user, "Elsewhere")
    moved = [card.id, checking.id]
    await session.execute(update(Account).where(Account.id.in_(moved)).values(workspace_id=elsewhere.id))
    await session.execute(
        update(Transaction).where(Transaction.account_id.in_(moved)).values(workspace_id=elsewhere.id)
    )

    await reimbursement_service.rehome_links_for_accounts(session, moved)
    await session.commit()

    remaining = await session.execute(
        select(ReimbursementAllocation.counterpart_id, ReimbursementAllocation.workspace_id)
    )
    assert remaining.all() == [(repayment.id, elsewhere.id)]


@pytest.mark.usefixtures("clean_db")
async def test_links_follow_accounts_that_move_workspace(session: AsyncSession) -> None:
    await _check_rehoming(session)


async def test_links_follow_accounts_that_move_workspace_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        await _check_rehoming(session)


@pytest.mark.parametrize("side", [0, 1], ids=["anchor", "counterpart"])
async def test_a_split_saved_while_a_link_is_saved_sees_the_link_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession], side: int
) -> None:
    async with postgres_sessions() as setup:
        home = await _household(setup)
        checking = await home.account()
        rows = (await home.row(checking, "debit"), await home.row(checking, "credit", "60"))
        group = await group_service.create_group(setup, home.workspace.id, home.user.id, GroupCreate(name="Trip"))
        member = await group_service.create_member(setup, group.id, home.workspace.id, GroupMemberCreate(name="Bo"))
        assert member is not None
        await setup.commit()
    splits = TransactionSplitsInput(share_type="equal", splits=[TransactionSplitInput(group_member_id=member.id)])

    async with postgres_sessions() as linker, postgres_sessions() as splitter:

        async def locked(session: AsyncSession, row: Transaction) -> Transaction:
            # Every writer of links or splits on an existing row loads it so.
            found = await transaction_service.get_transaction(session, row.id, home.workspace.id, for_update=True)
            assert found is not None
            return found

        async def split() -> None:
            await split_service.replace_splits(splitter, await locked(splitter, rows[side]), splits, home.user.id)

        anchor = await locked(linker, rows[0])
        await _link(linker, anchor, rows[1], "60")
        waiting = asyncio.create_task(split())
        done, _pending = await asyncio.wait({waiting}, timeout=1)
        assert not done, "the split did not wait for the link"
        await linker.commit()

        with pytest.raises(ValueError, match="Unlink the reimbursements"):
            await asyncio.wait_for(waiting, timeout=10)
