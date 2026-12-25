"""Which total a row counts in, asked of SQL and of Python.

`_query_filters` answers twice: SQL filters for queries, and twins for loops
over loaded rows. Every kind of row goes through both, and both must give what
the rules say: upstream's (ADR 0086) with the fork's four inside them.

- A pair whose other leg is gone is not a transfer.
- A card payment recognised by its text is a transfer, paired or not. Under a
  transfer category a card credit's own words are enough.
- An uncategorised card credit that is no payment is money back.
- A card refund filed under a transfer category still lowers spending.
"""

import itertools
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import ColumnElement, case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.models.account import Account
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services._query_filters import (
    card_refund_ids,
    category_counts_as_pnl,
    counts_as_user_pnl,
    counts_as_user_pnl_row,
    counts_on_bill,
    credit_is_money_back,
    forecast_owner_share_fractions,
    in_total_row,
    income_amount,
    is_card_repayment,
    is_money_back,
    is_not_transfer,
    is_paired_card_payment,
    is_transfer,
    is_transfer_row,
    line_amount,
    line_category_id,
    line_primary_or_amount,
    load_pnl_facts,
    money_back_amount,
    owner_split_offset_by_category,
    owner_split_offset_pnl,
    part_is_transfer,
    part_pnl_direction,
    pnl_direction,
    split_by_direction,
    transfer_ids,
    user_pnl_directions,
    user_pnl_parts,
    user_pnl_ratio,
    with_category_lines,
)
from app.services.dashboard_service import _balance_history_date_expr, _balance_history_tx_date
from app.services.reimbursement_netting import reimbursement_share_fractions

DAY = date(2025, 3, 10)
MONTH = (date(2025, 3, 1), date(2025, 4, 1))
ACCOUNT_KINDS = ("checking", "credit_card", "investment", "loan")
CATEGORY_KINDS = (None, "spending", "income", "ignored", "transfer")
BANK_PAYMENT_TEXT = "CHASE CREDIT CRD AUTOPAY"
CARD_PAYMENT_TEXT = "AUTOMATIC PAYMENT - THANK YOU"


@dataclass(frozen=True)
class Kind:
    account: str = "checking"
    type: str = "debit"
    category: str | None = None
    pair: str = "none"  # "paired", or "orphan": a pair id with no second leg
    payment_text: bool = False
    says_payment: bool = False  # a payment in words only, no bank's marker
    bank_says: str | None = None
    ignored: bool = False
    excluded: bool = False
    source: str = "manual"

    @property
    def description(self) -> str:
        if self.says_payment:
            return "Payment thank you"
        if not self.payment_text:
            return "Corner shop"
        return BANK_PAYMENT_TEXT if self.type == "debit" else CARD_PAYMENT_TEXT

    @property
    def on_card(self) -> bool:
        return self.account == "credit_card"

    @property
    def payment(self) -> bool:
        """A side of a card payment: the card's credit or the bank's debit."""
        if self.bank_says is not None and self.type == "credit":
            return self.bank_says == "payment"
        filed = self.says_payment and self.on_card and self.type == "credit" and self.category == "transfer"
        return filed or (self.payment_text and self.on_card == (self.type == "credit"))

    @property
    def refund(self) -> bool:
        return self.on_card and self.type == "credit" and not self.payment

    @property
    def transfer(self) -> bool:
        by_category = self.category == "transfer" and not self.refund
        return self.pair == "paired" or self.payment or by_category

    @property
    def money_back(self) -> bool:
        if self.type != "credit":
            return False
        return self.category not in (None, "income") or (self.category is None and self.refund)

    @property
    def direction(self) -> str | None:
        """The user P&L total the row counts in."""
        left_out = self.ignored or self.excluded or self.source == "settlement" or self.category == "ignored"
        if self.transfer or left_out:
            return None
        return "expense" if self.type == "debit" or self.money_back else "income"

    def on_bill(self, *, net_payments: bool) -> bool:
        credit = self.type == "credit"
        paired = self.pair == "paired"
        netted = net_payments and credit and paired and self.bank_says != "refund"
        pair_allows = not paired or self.bank_says == "refund" or netted
        payment_allows = not credit or not self.payment or netted
        return pair_allows and payment_allows and not (self.ignored or self.category == "ignored")


GRID = [
    Kind(account, type_, category, pair, payment_text)
    for account, type_, category, pair, payment_text in itertools.product(
        ACCOUNT_KINDS, ("debit", "credit"), CATEGORY_KINDS, ("none", "paired", "orphan"), (False, True)
    )
]
CHANGES: list[dict[str, Any]] = [
    {"ignored": True},
    {"excluded": True},
    {"source": "settlement"},
    {"bank_says": "refund", "payment_text": True},
    {"bank_says": "payment"},
    {"bank_says": "refund", "pair": "paired"},
    {"says_payment": True},
    {"says_payment": True, "bank_says": "refund"},
]
VARIANTS = [
    replace(kind, **change)
    for kind in (
        Kind(category="spending"),
        Kind("credit_card", "credit"),
        Kind("credit_card", "credit", "transfer"),
        Kind("checking", "credit", "income"),
    )
    for change in CHANGES
    if "bank_says" not in change or (kind.on_card and kind.type == "credit")
]


@dataclass
class Book:
    user: User
    workspace: Workspace
    accounts: dict[str, Account]
    categories: dict[str | None, Category | None]

    def row(
        self, account: str, type_: str, category: str | None = None, amount: str = "10.00", **extra: object
    ) -> Transaction:
        found = self.categories[category]
        values: dict[str, object] = {
            "id": uuid.uuid4(),
            "user_id": self.user.id,
            "workspace_id": self.workspace.id,
            "account_id": self.accounts[account].id,
            "category_id": found.id if found else None,
            "description": "Corner shop",
            "amount": Decimal(amount),
            "currency": "BRL",
            "date": DAY,
            "effective_date": DAY,
            "type": type_,
            "source": "manual",
            "status": "posted",
        }
        return Transaction(**(values | extra))


async def seed_book(session: AsyncSession) -> Book:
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
    workspace = Workspace(id=uuid.uuid4(), name="Home", created_by_user_id=user.id, default_currency="BRL")
    session.add(workspace)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=workspace.id, user_id=user.id, role="owner"))
    accounts = {
        kind: Account(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            name=kind,
            type=kind,
            balance=Decimal(0),
            currency="BRL",
        )
        for kind in (*ACCOUNT_KINDS, "other_side")
    }
    accounts["other_side"].type = "checking"
    categories = {
        kind: Category(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            name=kind,
            is_income=kind == "income",
            is_ignored=kind == "ignored",
            treat_as_transfer=kind == "transfer",
        )
        for kind in CATEGORY_KINDS
        if kind
    }
    session.add_all([*accounts.values(), *categories.values()])
    await session.flush()
    return Book(user, workspace, accounts, {None: None, **categories})


async def seed_kinds(session: AsyncSession, book: Book, kinds: Sequence[Kind]) -> dict[uuid.UUID, Kind]:
    seeded: dict[uuid.UUID, Kind] = {}
    for kind in kinds:
        pair_id = None if kind.pair == "none" else uuid.uuid4()
        row = book.row(
            kind.account,
            kind.type,
            kind.category,
            description=kind.description,
            transfer_pair_id=pair_id,
            card_credit_kind=kind.bank_says,
            is_ignored=kind.ignored,
            exclude_from_pnl=kind.excluded,
            source=kind.source,
        )
        session.add(row)
        seeded[row.id] = kind
        if kind.pair == "paired":
            other = "credit" if kind.type == "debit" else "debit"
            session.add(book.row("other_side", other, transfer_pair_id=pair_id))
    await session.commit()
    return seeded


async def loaded(session: AsyncSession, ids: Sequence[uuid.UUID]) -> list[Transaction]:
    result = await session.execute(
        select(Transaction)
        .options(selectinload(Transaction.category), selectinload(Transaction.splits))
        .where(Transaction.id.in_(ids))
        .execution_options(populate_existing=True)
    )
    rows = list(result.scalars().all())
    await load_pnl_facts(session, rows)
    return rows


# Transfer, direction, money back, and the bill's four answers.
Answer = tuple[bool, str | None, bool, tuple[bool, bool, bool, bool]]


async def _sql_answers(session: AsyncSession, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Answer]:
    category = Transaction.category_id
    result = await session.execute(
        select(
            Transaction.id,
            Transaction.type,
            is_transfer(category),
            is_not_transfer(category),
            counts_as_user_pnl(category),
            is_money_back(category),
            counts_on_bill(),
            counts_on_bill(net_payments=True),
            is_paired_card_payment(),
            is_card_repayment(),
        ).where(Transaction.id.in_(ids))
    )
    answers = {}
    for row_id, type_, transfer, not_transfer, counts, back, bill, netted, paired_payment, repayment in result:
        direction = None
        if counts:
            direction = "expense" if type_ == "debit" or back else "income"
        assert bool(transfer) is not bool(not_transfer)
        answers[row_id] = (
            bool(transfer),
            direction,
            bool(back),
            (bool(bill), bool(netted), bool(paired_payment), bool(repayment)),
        )
    return answers


def _python_answers(tx: Transaction) -> tuple[bool, set[str | None], bool | None]:
    """The transfer flag, the direction from each twin (one answer when they
    agree) and whether a counted credit is money back."""
    parts = user_pnl_parts(tx)
    income, expense = user_pnl_directions(tx)
    directions = {
        pnl_direction(tx.type, parts[0][1]) if parts else None,
        "income" if income else "expense" if expense else None,
    }
    assert user_pnl_ratio(tx) == bool(parts)
    assert all(
        category_counts_as_pnl(category) or (category is not None and category.treat_as_transfer)
        for _, category, _ in parts
    )
    excluded = tx.is_ignored or tx.exclude_from_pnl or tx.source == "settlement"
    if not excluded:
        directions.add(part_pnl_direction(tx, tx.category))
    back = credit_is_money_back(parts[0][1]) if parts and tx.type == "credit" else None
    return part_is_transfer(tx, tx.category), directions, back


async def _check_every_kind(session: AsyncSession) -> None:
    book = await seed_book(session)
    seeded = await seed_kinds(session, book, [*GRID, *VARIANTS])
    ids = list(seeded)
    sql = await _sql_answers(session, ids)
    wrong: list[tuple[object, ...]] = []
    for tx in await loaded(session, ids):
        kind = seeded[tx.id]
        transfer, direction, back, bill = sql[tx.id]
        if (transfer, direction) != (kind.transfer, kind.direction):
            wrong.append(("sql", kind, transfer, direction))
        if direction is not None and tx.type == "credit" and back is not kind.money_back:
            wrong.append(("sql money back", kind, back))
        py_transfer, py_directions, py_back = _python_answers(tx)
        if (py_transfer, py_directions) != (kind.transfer, {kind.direction}):
            wrong.append(("python", kind, py_transfer, py_directions))
        if py_back is not None and py_back is not kind.money_back:
            wrong.append(("python money back", kind, py_back))
        if kind.on_card:
            credit = kind.type == "credit"
            refunded = kind.bank_says == "refund"
            expected = (
                kind.on_bill(net_payments=False),
                kind.on_bill(net_payments=True),
                credit and kind.pair == "paired" and not refunded,
                credit and not refunded and (kind.pair == "paired" or kind.payment),
            )
            if bill != expected:
                wrong.append(("bill", kind, bill, expected))
    assert not wrong, f"{len(wrong)} rows answer wrongly, first: {wrong[:5]}"


@pytest.mark.usefixtures("clean_db")
async def test_every_kind_of_row_has_one_answer(session: AsyncSession) -> None:
    await _check_every_kind(session)


async def test_every_kind_of_row_has_one_answer_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        await _check_every_kind(session)


@pytest.mark.usefixtures("clean_db")
async def test_a_twin_asked_about_a_row_without_its_facts_refuses(session: AsyncSession) -> None:
    book = await seed_book(session)
    row = book.row("checking", "debit")
    session.add(row)
    await session.commit()
    await session.refresh(row, ["category"])
    with pytest.raises(LookupError, match="load_pnl_facts"):
        user_pnl_parts(row)


async def _check_balance_history_dates(session: AsyncSession) -> None:
    """In accrual mode a card row moves to its bill; money that only changed
    account stays on the day it moved."""
    book = await seed_book(session)
    seeded = await seed_kinds(session, book, [*GRID, *VARIANTS])
    due = date(2025, 4, 12)
    await session.execute(update(Transaction).where(Transaction.id.in_(seeded)).values(effective_date=due))
    await session.commit()
    result = await session.execute(
        select(Transaction.id, _balance_history_date_expr("accrual"))
        .outerjoin(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(Transaction.id.in_(seeded))
    )
    in_sql = dict(result.tuples().all())
    rows = {tx.id: tx for tx in await loaded(session, list(seeded))}
    wrong = []
    for row_id, kind in seeded.items():
        # A card credit under a transfer category keeps its day, as upstream's.
        filed_credit = kind.on_card and kind.type == "credit" and kind.category == "transfer"
        stays = kind.pair == "paired" or kind.payment or filed_credit
        found = (in_sql[row_id], _balance_history_tx_date(rows[row_id], "accrual"))
        if found != ((DAY, DAY) if stays else (due, due)):
            wrong.append((kind, found))
    assert not wrong, f"{len(wrong)} rows misdated, first: {wrong[:4]}"


@pytest.mark.usefixtures("clean_db")
async def test_the_balance_history_dates_a_move_on_its_own_day(session: AsyncSession) -> None:
    await _check_balance_history_dates(session)


async def test_the_balance_history_dates_a_move_on_its_own_day_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        await _check_balance_history_dates(session)


LINE_SETS = [
    ("spending", "income"),
    ("spending", "transfer"),
    ("income", "ignored"),
    ("transfer", "ignored"),
    ("transfer", "transfer"),
    ("spending", "spending"),
]


async def seed_parts(
    session: AsyncSession,
    book: Book,
    line_sets: Sequence[tuple[str, str]] = tuple(LINE_SETS),
    foreign_too: Sequence[bool] = (False, True),
) -> list[uuid.UUID]:
    """Split rows of every shape, in the workspace's currency and in another."""
    ids = []
    for account, type_, lines, foreign, payment_text in itertools.product(
        ("checking", "credit_card"), ("debit", "credit"), line_sets, foreign_too, (False, True)
    ):
        kind = Kind(account, type_, payment_text=payment_text)
        row = book.row(
            account,
            type_,
            amount="10.01",
            description=kind.description,
            has_category_lines=True,
            currency="USD" if foreign else "BRL",
            amount_primary=Decimal("50.07") if foreign else Decimal("10.01"),
        )
        session.add(row)
        await session.flush()
        for position, (category, amount) in enumerate(zip(lines, ("3.34", "6.67"), strict=True)):
            found = book.categories[category]
            assert found is not None
            session.add(
                TransactionCategoryLine(
                    workspace_id=book.workspace.id,
                    transaction_id=row.id,
                    category_id=found.id,
                    amount=Decimal(amount),
                    position=position,
                )
            )
        ids.append(row.id)
    await session.commit()
    return ids


async def _sql_line_totals(
    session: AsyncSession, ids: Sequence[uuid.UUID], amount: ColumnElement[Decimal]
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    category = line_category_id()
    result = await session.execute(
        with_category_lines(
            select(
                Transaction.id,
                func.sum(income_amount(category, amount)),
                func.sum(case((Transaction.type == "debit", amount), else_=0) - money_back_amount(category, amount)),
            ).select_from(Transaction)
        )
        .where(Transaction.id.in_(ids), counts_as_user_pnl(category))
        .group_by(Transaction.id)
    )
    return {row_id: (_cents(income), _cents(expense)) for row_id, income, expense in result}


def _cents(value: object) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


async def _check_parts(session: AsyncSession) -> None:
    book = await seed_book(session)
    ids = await seed_parts(session, book)
    native = await _sql_line_totals(session, ids, line_amount())
    primary = await _sql_line_totals(session, ids, line_primary_or_amount())
    lists = {
        name: set((await session.scalars(select(Transaction.id).where(Transaction.id.in_(ids), condition))).all())
        for name, condition in (
            ("counted", counts_as_user_pnl_row()),
            ("income", counts_as_user_pnl_row() & in_total_row("income")),
            ("expenses", counts_as_user_pnl_row() & in_total_row("expense")),
            ("any transfer", is_transfer_row()),
        )
    }
    badged = await transfer_ids(session, ids)
    for tx in await loaded(session, ids):
        income, expense = split_by_direction(tx, tx.amount)
        assert (_cents(income), _cents(expense)) == native.get(tx.id, (0, 0)), tx.description
        assert tx.amount_primary is not None
        income, expense = split_by_direction(tx, tx.amount_primary)
        assert (_cents(income), _cents(expense)) == primary.get(tx.id, (0, 0)), tx.description

        counted = [(category, pnl_direction(tx.type, category)) for _, category, _ in user_pnl_parts(tx)]
        assert (tx.id in lists["counted"]) is bool(counted)
        assert (tx.id in lists["income"]) is any(direction == "income" for _, direction in counted)
        assert (tx.id in lists["expenses"]) is any(direction == "expense" for _, direction in counted)
        transfers = [part_is_transfer(tx, line.category) for line in tx.category_lines]
        assert (tx.id in lists["any transfer"]) is any(transfers)
        assert (tx.id in badged) is all(transfers)


@pytest.mark.usefixtures("clean_db")
async def test_every_split_row_has_one_answer(session: AsyncSession) -> None:
    await _check_parts(session)


async def test_every_split_row_has_one_answer_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        await _check_parts(session)


async def _totals(session: AsyncSession, book: Book, ids: Sequence[uuid.UUID]) -> tuple[Decimal, Decimal]:
    """Income and expense as the readers build them: whole rows in SQL, less
    the offsets."""
    full = await _sql_line_totals(session, ids, line_amount())
    off_income, off_expense = await owner_split_offset_pnl(
        session, book.user.id, *MONTH, workspace_id=book.workspace.id
    )
    return (
        sum((income for income, _ in full.values()), Decimal(0)) - _cents(off_income),
        sum((expense for _, expense in full.values()), Decimal(0)) - _cents(off_expense),
    )


async def _twin_totals(session: AsyncSession, book: Book, ids: Sequence[uuid.UUID]) -> tuple[Decimal, Decimal]:
    rows = await loaded(session, ids)
    shares = await forecast_owner_share_fractions(session, book.user.id, rows)
    # The forecast's fractions stop at zero; a reimbursement's excess needs
    # the signed one.
    shares |= await reimbursement_share_fractions(session, rows)
    parts = [split_by_direction(tx, tx.amount, shares.get(tx.id, Decimal(1))) for tx in rows]
    return (
        _cents(sum((income for income, _ in parts), Decimal(0))),
        _cents(sum((expense for _, expense in parts), Decimal(0))),
    )


Side = tuple[str, str, str | None]  # account, type, category
# What was bought and what paid it back.
PAYBACKS = [
    pytest.param(("checking", "debit", "spending"), ("checking", "credit", "spending"), id="into-spending"),
    pytest.param(("checking", "debit", "spending"), ("checking", "credit", "income"), id="into-income"),
    pytest.param(("checking", "debit", "spending"), ("checking", "credit", None), id="uncategorised"),
    pytest.param(("credit_card", "debit", "spending"), ("credit_card", "credit", None), id="card-refund"),
]


@pytest.mark.parametrize(("expense", "payback"), PAYBACKS)
@pytest.mark.parametrize("repaid", ["40.00", "100.00"], ids=["in-part", "in-full"])
@pytest.mark.usefixtures("clean_db")
async def test_a_reimbursed_row_has_one_answer(
    session: AsyncSession, expense: Side, payback: Side, repaid: str
) -> None:
    book = await seed_book(session)
    bought = book.row(*expense, amount="100.00")
    paid = book.row(*payback, amount=repaid)
    session.add_all([bought, paid])
    await session.flush()
    session.add(
        ReimbursementAllocation(
            workspace_id=book.workspace.id, anchor_id=bought.id, counterpart_id=paid.id, amount=Decimal(repaid)
        )
    )
    await session.commit()
    ids = [bought.id, paid.id]

    totals = await _totals(session, book, ids)

    assert totals == (0, Decimal(100) - Decimal(repaid))
    assert await _twin_totals(session, book, ids) == totals


@pytest.mark.parametrize(("expense", "payback"), PAYBACKS)
@pytest.mark.usefixtures("clean_db")
async def test_a_row_paid_back_over_keeps_one_net(session: AsyncSession, expense: Side, payback: Side) -> None:
    """The excess is income in the posted totals and negative spending in the
    forecast's signed share, so only the net is one answer."""
    book = await seed_book(session)
    bought = book.row(*expense, amount="100.00")
    paid = book.row(*payback, amount="130.00")
    session.add_all([bought, paid])
    await session.flush()
    session.add(
        ReimbursementAllocation(
            workspace_id=book.workspace.id, anchor_id=bought.id, counterpart_id=paid.id, amount=Decimal(130)
        )
    )
    await session.commit()
    ids = [bought.id, paid.id]

    income, spent = await _totals(session, book, ids)
    twin_income, twin_spent = await _twin_totals(session, book, ids)

    assert (income, spent) == (Decimal(30), 0)
    assert twin_income - twin_spent == income - spent


@pytest.mark.parametrize(
    ("account", "type_", "category", "expected"),
    [
        pytest.param("checking", "debit", "spending", (0, 70), id="expense"),
        pytest.param("checking", "credit", "spending", (0, -70), id="money-back"),
        pytest.param("credit_card", "credit", None, (0, -70), id="card-refund"),
        pytest.param("credit_card", "credit", "transfer", (0, -70), id="refund-filed-as-transfer"),
        pytest.param("checking", "credit", None, (70, 0), id="uncategorised-income"),
    ],
)
# Who paid the row, and whose group it is split in. I owe 70 of it either way.
@pytest.mark.parametrize(
    ("paid_by_me", "my_group"),
    [(True, True), (False, True), (False, False)],
    ids=["paid-by-me", "paid-by-a-friend-in-my-group", "paid-by-a-friend-in-theirs"],
)
@pytest.mark.usefixtures("clean_db")
async def test_a_group_split_row_has_one_answer(
    session: AsyncSession,
    account: str,
    type_: str,
    category: str | None,
    expected: tuple[int, int],
    *,
    paid_by_me: bool,
    my_group: bool,
) -> None:
    book = await seed_book(session)
    payer = User(id=uuid.uuid4(), email="friend@example.com", hashed_password="x")
    session.add(payer)
    await session.flush()
    row = book.row(account, type_, category, amount="100.00")
    if not paid_by_me:
        row.user_id = payer.id
    owner_id = book.user.id if my_group else payer.id
    group = Group(id=uuid.uuid4(), user_id=owner_id, workspace_id=book.workspace.id, name="Friends")
    session.add_all([row, group])
    await session.flush()
    me = GroupMember(
        id=uuid.uuid4(),
        group_id=group.id,
        workspace_id=book.workspace.id,
        name="Me",
        linked_user_id=book.user.id,
        is_self=my_group,
    )
    friend = GroupMember(
        id=uuid.uuid4(),
        group_id=group.id,
        workspace_id=book.workspace.id,
        name="Friend",
        linked_user_id=payer.id,
        is_self=not my_group,
    )
    session.add_all([me, friend])
    await session.flush()
    session.add_all(
        [
            TransactionSplit(
                transaction_id=row.id, workspace_id=book.workspace.id, group_member_id=member.id, share_amount=share
            )
            for member, share in ((me, Decimal(70)), (friend, Decimal(30)))
        ]
    )
    await session.commit()

    totals = await _totals(session, book, [row.id])
    by_category = await owner_split_offset_by_category(session, book.user.id, *MONTH, workspace_id=book.workspace.id)

    assert totals == expected
    assert await _twin_totals(session, book, [row.id]) == totals
    # Money back comes off the category it netted: the offset adds it back.
    assert by_category.get(row.category_id, 0) == (30 if type_ == "debit" else -30 if expected[1] else 0)


@pytest.mark.usefixtures("clean_db")
async def test_only_an_unsplit_uncategorised_card_refund_is_money_back_without_a_category(
    session: AsyncSession,
) -> None:
    book = await seed_book(session)
    refund = book.row("credit_card", "credit")
    rows = [
        refund,
        book.row("credit_card", "credit", "spending"),
        book.row("credit_card", "credit", has_category_lines=True),
        book.row("credit_card", "credit", description=CARD_PAYMENT_TEXT),
        book.row("credit_card", "debit"),
        book.row("checking", "credit"),
    ]
    session.add_all(rows)
    await session.commit()

    assert await card_refund_ids(session, [row.id for row in rows]) == {refund.id}
