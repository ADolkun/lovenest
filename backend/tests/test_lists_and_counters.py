"""Every list holds what the figure that opens it counts.

Each kind of row of `test_query_filters` sits in one month, and each card,
counter and statement cell is read beside its list: the same rows, the same
amount for each row and the same total. A reader that decides "transfer",
"income", "money back" or "uncategorized" on its own disagrees here.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal, Unpack

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typing_extensions import TypedDict

from app.core.workspace_context import WorkspaceContext
from app.models.group import Group, GroupMember
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.models.workspace import WorkspaceMember
from app.schemas.report import CategoryStatementResponse
from app.services import accountant_export_service, category_fallback_service, dashboard_service
from app.services._query_filters import line_cents_after_share, part_pnl_direction
from app.services.category_statement_service import get_category_statement
from app.services.transaction_service import get_transactions
from tests.test_query_filters import (
    DAY,
    GRID,
    LINE_SETS,
    VARIANTS,
    Book,
    Kind,
    loaded,
    seed_book,
    seed_kinds,
    seed_parts,
)

FIRST = date(2025, 3, 1)
LAST = date(2025, 3, 31)
SIDES = ("income", "expense")
ZERO = Decimal(0)


@dataclass(frozen=True)
class Part:
    category: uuid.UUID | None
    side: str
    native: Decimal
    """Signed as its total takes it: money back is negative."""
    primary: Decimal


@dataclass
class Month:
    book: Book
    parts: dict[uuid.UUID, list[Part]]
    """What each row puts in the totals; a row in none has no parts."""
    moves: set[uuid.UUID]
    """Rows that are a transfer whatever their category."""
    plain_uncategorized: set[uuid.UUID]
    everything: set[uuid.UUID]
    split: set[uuid.UUID]

    def ids(self, side: str) -> set[uuid.UUID]:
        return {row for row, parts in self.parts.items() if any(part.side == side for part in parts)}

    def total(self, *, side: str, row: uuid.UUID | None = None, category: object = ...) -> Decimal:
        rows = self.parts if row is None else {row: self.parts.get(row, [])}
        return sum(
            (
                part.primary if row is None else part.native
                for parts in rows.values()
                for part in parts
                if part.side == side and category in (..., part.category)
            ),
            ZERO,
        )


def _signed(amount: Decimal, *, side: str, row_type: str) -> Decimal:
    return -amount if side == "expense" and row_type == "credit" else amount


def _plain_part(tx: Transaction, kind: Kind) -> list[Part]:
    if kind.direction is None:
        return []
    value = _signed(tx.amount, side=kind.direction, row_type=tx.type)
    return [Part(tx.category_id, kind.direction, value, value)]


def _line_parts(tx: Transaction) -> list[Part]:
    stamp = tx.amount_primary if tx.amount_primary is not None else tx.amount
    primary = line_cents_after_share(tx, stamp)
    return [
        Part(
            line.category_id,
            side,
            _signed(line.amount, side=side, row_type=tx.type),
            _signed(cents, side=side, row_type=tx.type),
        )
        for line, cents in zip(tx.category_lines, primary, strict=True)
        if (side := part_pnl_direction(tx, line.category))
    ]


async def _seed_month(session: AsyncSession, *, foreign_too: Sequence[bool] = (False, True)) -> Month:
    book = await seed_book(session)
    seeded = await seed_kinds(session, book, [*GRID, *VARIANTS])
    split_ids = await seed_parts(session, book, line_sets=[*LINE_SETS, ("income", "income")], foreign_too=foreign_too)
    # Every row is stamped, as a saved one is: the cards sum the stamps.
    await session.execute(
        update(Transaction)
        .where(Transaction.workspace_id == book.workspace.id, Transaction.amount_primary.is_(None))
        .values(amount_primary=Transaction.amount)
    )
    await session.commit()
    month = Month(book, {}, set(), set(), set(seeded) | set(split_ids), set(split_ids))
    rows = {tx.id: tx for tx in await loaded(session, [*seeded, *split_ids])}
    for row_id, kind in seeded.items():
        month.parts[row_id] = _plain_part(rows[row_id], kind)
        if kind.pair == "paired" or kind.payment:
            month.moves.add(row_id)
        elif kind.category is None:
            month.plain_uncategorized.add(row_id)
    for row_id in split_ids:
        month.parts[row_id] = _line_parts(rows[row_id])
        if part_pnl_direction(rows[row_id], None) is None:
            month.moves.add(row_id)
    return month


class Filters(TypedDict, total=False, closed=True):
    from_date: date | None
    to_date: date | None
    txn_type: str
    pnl_group: Literal["income", "expenses"]
    category_ids: list[uuid.UUID]
    uncategorized: bool
    shared_as_uncategorized: bool
    workspace_only: bool
    open_accounts_only: bool
    exclude_transfers: bool
    user_pnl_only: bool


async def _list(
    session: AsyncSession, month: Month, **filters: Unpack[Filters]
) -> tuple[dict[uuid.UUID, Transaction], dict[str, Decimal]]:
    filters = Filters(from_date=FIRST, to_date=LAST) | filters
    rows, total, summary = await get_transactions(
        session,
        month.book.workspace.id,
        month.book.user.id,
        limit=10_000,
        include_summary=True,
        primary_currency="BRL",
        **filters,
    )
    assert total == len(rows)
    assert summary is not None
    # The other side of each pair is a row of its own, outside the grid.
    return {tx.id: tx for tx in rows if tx.id in month.everything}, summary


def _listed(tx: Transaction) -> Decimal:
    matched = getattr(tx, "matched_amount", None)
    return tx.amount if matched is None else Decimal(matched)


def _cents(value: object) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _differences(expected: set[uuid.UUID], listed: set[uuid.UUID]) -> str:
    return f"{len(expected - listed)} rows missing, {len(listed - expected)} too many"


async def _check_cards(session: AsyncSession, month: Month) -> None:
    ws, user = month.book.workspace.id, month.book.user.id
    summary = await dashboard_service.get_summary(session, ws, user, FIRST)
    cards = {"income": summary.monthly_income_primary, "expense": summary.monthly_expenses_primary}
    for side in SIDES:
        rows, footer = await _list(session, month, txn_type=side, user_pnl_only=True)
        assert set(rows) == month.ids(side), f"{side} card: {_differences(month.ids(side), set(rows))}"
        wrong = [
            (tx.description, tx.type, tx.category_id, _listed(tx), month.total(side=side, row=row_id))
            for row_id, tx in rows.items()
            if _signed(_listed(tx), side=side, row_type=tx.type) != month.total(side=side, row=row_id)
        ]
        assert not wrong, f"{side} card list, {len(wrong)} amounts, first: {wrong[:3]}"
        assert footer[side] == month.total(side=side) == _cents(cards[side])
        grouped, _ = await _list(
            session, month, pnl_group="income" if side == "income" else "expenses", user_pnl_only=True
        )
        assert set(grouped) == month.ids(side)
        # The transactions page's filter lists ignored and excluded rows too,
        # but of the split rows only those with a line on its side.
        filtered, _ = await _list(session, month, txn_type=side)
        assert month.ids(side) <= set(filtered)
        other_side_only = month.split & month.ids("expense" if side == "income" else "income") - month.ids(side)
        assert not other_side_only & set(filtered)


def _net(month: Month, category: uuid.UUID | None) -> Decimal:
    return month.total(side="income", category=category) - month.total(side="expense", category=category)


def _cell(statement: CategoryStatementResponse, key: str) -> Decimal:
    rows = [*statement.income.rows, *statement.expenses.rows]
    return sum((_cents(row.values[0]) for row in rows if row.key == key), ZERO)


async def _check_categories(session: AsyncSession, month: Month) -> None:
    ws, user = month.book.workspace.id, month.book.user.id
    statement = await get_category_statement(session, ws, user, FIRST, months=1, primary_currency="BRL")
    spending = {
        item.category_id: _cents(item.total)
        for item in await dashboard_service.get_spending_by_category(session, ws, user, FIRST)
    }
    for category in filter(None, month.book.categories.values()):
        in_category = {row for row, parts in month.parts.items() if any(p.category == category.id for p in parts)}
        rows, footer = await _list(session, month, category_ids=[category.id], user_pnl_only=True)
        assert in_category <= set(rows), f"{category.name}: {_differences(in_category, set(rows))}"
        assert all(_listed(rows[row]) == 0 for row in set(rows) - in_category), category.name
        assert footer["income"] - footer["expense"] == _net(month, category.id), category.name
        assert _cell(statement, str(category.id)) == _net(month, category.id), category.name
        _, footer = await _list(session, month, category_ids=[category.id], txn_type="expense", user_pnl_only=True)
        card = spending.get(str(category.id), ZERO)
        assert card == month.total(side="expense", category=category.id), category.name
        assert footer["expense"] == card, category.name

    for side, key in (("income", "uncategorized-credit"), ("expense", "uncategorized-debit")):
        rows, footer = await _list(
            session, month, uncategorized=True, shared_as_uncategorized=True, txn_type=side, user_pnl_only=True
        )
        expected = {
            row for row, parts in month.parts.items() if any(p.category is None and p.side == side for p in parts)
        }
        assert set(rows) == expected, f"uncategorized {side}: {_differences(expected, set(rows))}"
        section = statement.income if side == "income" else statement.expenses
        value = sum((_cents(row.values[0]) for row in section.rows if row.kind == "uncategorized"), ZERO)
        assert (
            value
            == (footer["income"] - footer["expense"])
            == (month.total(side=side, category=None) * (1 if side == "income" else -1))
        ), key


async def _check_uncategorized(session: AsyncSession, month: Month) -> None:
    waiting = {row for row in month.plain_uncategorized if month.parts[row]}
    rows, _ = await _list(
        session,
        month,
        from_date=None,
        to_date=None,
        uncategorized=True,
        workspace_only=True,
        open_accounts_only=True,
        user_pnl_only=True,
    )
    assert set(rows) == waiting, f"counter list: {_differences(waiting, set(rows))}"
    count = await dashboard_service.count_pending_categorization(session, month.book.workspace.id)
    assert count == len(waiting)

    # The agent reads what waits for a category, closed accounts' rows too.
    never_sent = category_fallback_service._NEVER_SENT_SOURCES  # noqa: SLF001 -- as the service leaves them out
    sendable = set(
        await session.scalars(
            select(Transaction.id).where(
                Transaction.id.in_(month.plain_uncategorized),
                Transaction.is_ignored.is_(False),
                Transaction.source.not_in(never_sent),
            )
        )
    )
    candidates = category_fallback_service._candidates_query(month.book.workspace.id)  # noqa: SLF001 -- what is sent
    found = set(await session.scalars(candidates.with_only_columns(Transaction.id))) & month.everything
    assert found == sendable, f"agent: {_differences(sendable, found)}"

    rows, _ = await _list(session, month, uncategorized=True)
    assert set(rows) == month.plain_uncategorized, _differences(month.plain_uncategorized, set(rows))
    rows, _ = await _list(session, month, exclude_transfers=True)
    assert set(rows) == month.everything - month.moves, _differences(month.everything - month.moves, set(rows))


async def _check_lists(session: AsyncSession) -> None:
    month = await _seed_month(session)
    await _check_cards(session, month)
    await _check_categories(session, month)
    await _check_uncategorized(session, month)


@pytest.mark.usefixtures("clean_db")
async def test_every_list_holds_what_its_figure_counts(session: AsyncSession) -> None:
    await _check_lists(session)


async def test_every_list_holds_what_its_figure_counts_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        await _check_lists(session)


async def _check_export(session: AsyncSession) -> None:
    # One currency: the export converts at stored rates, the cards read the stamp.
    month = await _seed_month(session, foreign_too=(False,))
    member = WorkspaceMember(workspace_id=month.book.workspace.id, user_id=month.book.user.id, role="owner")
    ctx = WorkspaceContext(month.book.workspace, member, month.book.user)
    rows = await accountant_export_service._profit_and_loss_rows(session, ctx, FIRST, LAST, "cash")  # noqa: SLF001 -- the rows before they become a file
    totals = {
        side: sum((Decimal(amount.replace(",", ".")) for section, _, amount, _ in rows if section == side), ZERO)
        for side in SIDES
    }
    assert totals == {side: month.total(side=side) for side in SIDES}


@pytest.mark.usefixtures("clean_db")
async def test_the_accountant_export_books_what_the_cards_count(session: AsyncSession) -> None:
    await _check_export(session)


async def test_the_accountant_export_books_what_the_cards_count_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        await _check_export(session)


# Another workspace's row, as its owner filed it: account, direction, category
# and what the viewer's 4.00 of it does to their uncategorized expenses.
SHARED = [
    ("checking", "debit", None, "4.00"),
    ("checking", "credit", None, "0"),
    ("credit_card", "credit", None, "-4.00"),
    ("credit_card", "credit", "spending", "-4.00"),
    ("checking", "credit", "spending", "-4.00"),
    ("checking", "credit", "income", "0"),
    ("checking", "debit", "spending", "4.00"),
    ("credit_card", "credit", "transfer", "-4.00"),
]


async def _share(session: AsyncSession, viewer: Book, account: str, type_: str, category: str | None) -> Transaction:
    owner = await seed_book(session)
    # Names the viewer has no category for, so the row stays uncategorized.
    for found in filter(None, owner.categories.values()):
        found.name = f"their {found.name}"
    row = owner.row(account, type_, category, amount_primary=Decimal("10.00"))
    session.add(row)
    group = Group(user_id=owner.user.id, workspace_id=owner.workspace.id, name="Friends")
    session.add(group)
    await session.flush()
    members = [
        GroupMember(group_id=group.id, workspace_id=owner.workspace.id, name="Them", is_self=True),
        GroupMember(group_id=group.id, workspace_id=owner.workspace.id, name="Viewer", linked_user_id=viewer.user.id),
    ]
    session.add_all(members)
    await session.flush()
    session.add_all(
        TransactionSplit(
            transaction_id=row.id,
            workspace_id=owner.workspace.id,
            group_member_id=member.id,
            share_amount=Decimal(share),
        )
        for member, share in zip(members, ("6.00", "4.00"), strict=True)
    )
    await session.commit()
    return row


async def _check_shared(session: AsyncSession) -> None:
    for account, type_, category, expected in SHARED:
        viewer = await seed_book(session)
        row = await _share(session, viewer, account, type_, category)
        statement = await get_category_statement(
            session, viewer.workspace.id, viewer.user.id, FIRST, months=1, primary_currency="BRL"
        )
        value = -sum((_cents(r.values[0]) for r in statement.expenses.rows if r.kind == "uncategorized"), ZERO)
        rows, _, footer = await get_transactions(
            session,
            viewer.workspace.id,
            viewer.user.id,
            from_date=DAY,
            to_date=DAY,
            uncategorized=True,
            shared_as_uncategorized=True,
            txn_type="expense",
            user_pnl_only=True,
            include_summary=True,
            primary_currency="BRL",
        )
        assert footer is not None
        kind = (account, type_, category)
        assert value == Decimal(expected), kind
        assert footer["expense"] == Decimal(expected), kind
        assert [tx.id for tx in rows] == ([row.id] if Decimal(expected) else []), kind


@pytest.mark.usefixtures("clean_db")
async def test_a_shared_row_is_listed_where_the_statement_counts_it(session: AsyncSession) -> None:
    await _check_shared(session)


async def test_a_shared_row_is_listed_where_the_statement_counts_it_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        await _check_shared(session)
