"""A recurring rule counts where the row it will post counts.

The month summary of the Recurring page, the projections behind the dashboard
and the budgets, the calendar and the upcoming list each read the same rule.
What they should say is what `test_query_filters` says of the posted row.
"""

import itertools
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.recurring_transaction import RecurringTransaction
from app.models.recurring_transaction_category_line import RecurringTransactionCategoryLine
from app.services import admin_service, dashboard_service
from app.services.credit_card_service import compute_effective_date
from app.services.recurring_transaction_service import get_month_summary
from app.services.transaction_calendar_service import get_transaction_calendar
from tests.test_query_filters import CATEGORY_KINDS, Book, Kind, seed_book

ZERO = Decimal(0)
ACCOUNTS = ("checking", "credit_card")
TYPES = ("debit", "credit")
# (bank's card payment marker, payment in words only); words alone count for a
# card credit filed under a transfer category.
WORDINGS = ((False, False), (True, False), (False, True))
LINE_SETS = (("spending", "income"), ("transfer", "spending"), ("ignored", "spending"))


@dataclass(frozen=True)
class Rule:
    """One rule: a plain one has a single part with the whole amount."""

    parts: tuple[tuple[Kind, Decimal], ...]

    @property
    def kind(self) -> Kind:
        return self.parts[0][0]


RULES = [
    Rule(((Kind(account, type_, category, payment_text=marker, says_payment=words), Decimal("10.00")),))
    for account, type_, category, (marker, words) in itertools.product(ACCOUNTS, TYPES, CATEGORY_KINDS, WORDINGS)
] + [
    Rule(
        tuple(
            (Kind(account, type_, category, payment_text=marker, says_payment=words), Decimal(amount))
            for category, amount in zip(categories, ("6.00", "4.00"), strict=True)
        )
    )
    for account, type_, categories, (marker, words) in itertools.product(ACCOUNTS, TYPES, LINE_SETS, WORDINGS[:2])
]


@dataclass(frozen=True)
class Figures:
    income: Decimal = ZERO
    expense: Decimal = ZERO


def _expected(rule: Rule) -> Figures:
    totals = {"income": ZERO, "expense": ZERO}
    for kind, amount in rule.parts:
        if kind.direction:
            totals[kind.direction] += -amount if kind.direction == "expense" and kind.type == "credit" else amount
    return Figures(**totals)


def _moved(rule: Rule) -> Decimal:
    """The signed amount of the rule's transfer parts."""
    moved = sum((amount for kind, amount in rule.parts if kind.transfer and kind.category != "ignored"), ZERO)
    return moved if rule.kind.type == "credit" else -moved


def _balance_change(rule: Rule) -> Decimal:
    """What the posted row does to the balance: transfers move money too."""
    amount = sum((amount for kind, amount in rule.parts if kind.category != "ignored"), ZERO)
    return amount if rule.kind.type == "credit" else -amount


def _day(index: int) -> date:
    return date(2030 + index // 12, index % 12 + 1, 10)


def _money(value: object) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _add(session: AsyncSession, book: Book, rule: Rule, day: date) -> None:
    split = len(rule.parts) > 1
    kind = rule.kind
    category = None if split else book.categories[kind.category]
    template = RecurringTransaction(
        id=uuid.uuid4(),
        user_id=book.user.id,
        workspace_id=book.workspace.id,
        account_id=book.accounts[kind.account].id,
        category_id=category.id if category else None,
        description=kind.description,
        amount=sum((amount for _, amount in rule.parts), ZERO),
        currency="BRL",
        type=kind.type,
        frequency="monthly",
        start_date=day,
        end_date=day,
        next_occurrence=day,
        has_category_lines=split,
    )
    if split:
        for position, (part, amount) in enumerate(rule.parts):
            line_category = book.categories[part.category]
            assert line_category is not None
            template.category_lines.append(
                RecurringTransactionCategoryLine(
                    workspace_id=book.workspace.id,
                    category_id=line_category.id,
                    amount=amount,
                    position=position,
                )
            )
    session.add(template)


async def _summary(session: AsyncSession, book: Book, day: date) -> tuple[Figures, bool]:
    summary = await get_month_summary(session, book.workspace.id, day, "BRL")
    return Figures(_money(summary.income), _money(summary.expenses)), bool(summary.transfer_count)


async def _projections(session: AsyncSession, book: Book, day: date) -> Figures:
    totals = {"income": ZERO, "expense": ZERO}
    first = day.replace(day=1)
    for row in await dashboard_service._get_recurring_projections(  # noqa: SLF001 -- what every total sums
        session, book.workspace.id, first, first.replace(day=28)
    ):
        if row["type"] == "debit":
            totals["expense"] += _money(row["amount"])
        elif row["money_back"]:
            totals["expense"] -= _money(row["amount"])
        else:
            totals["income"] += _money(row["amount"])
    return Figures(**totals)


async def _calendar(session: AsyncSession, book: Book, day: date) -> tuple[Figures, Decimal]:
    calendar = await get_transaction_calendar(session, book.workspace.id, book.user.id, day.replace(day=1))
    found = next(found for found in calendar.days if found.date == day)
    return (
        Figures(_money(found.projected_income), _money(found.projected_expense)),
        _money(found.projected_transfer_net),
    )


async def _chart_changes(session: AsyncSession, book: Book, month: date) -> dict[int, Decimal]:
    """The days on which the month's balance chart moves, and by how much."""
    history = await dashboard_service.get_balance_history(session, book.workspace.id, book.user.id, month=month)
    levels = [_money(history.opening_balance), *(_money(point.balance) for point in history.current)]
    return {day: after - before for day, (before, after) in enumerate(itertools.pairwise(levels), 1) if after != before}


async def _chart(session: AsyncSession, book: Book, day: date) -> Decimal:
    return (await _chart_changes(session, book, day.replace(day=1))).get(day.day, ZERO)


async def _upcoming(session: AsyncSession, book: Book, day: date) -> Figures:
    totals = {"income": ZERO, "expense": ZERO}
    rows = await dashboard_service.get_projected_transactions(
        session, book.workspace.id, book.user.id, day.replace(day=1)
    )
    for row in rows:
        parts = (
            [(line.pnl_direction, line.treat_as_transfer, line.amount) for line in row.category_lines]
            if row.has_category_lines
            else [(row.pnl_direction, row.category_treat_as_transfer, row.amount)]
        )
        for direction, transfer, amount in parts:
            if not transfer:
                sign = -1 if direction == "expense" and row.type == "credit" else 1
                totals[direction] += sign * _money(amount)
    return Figures(**totals)


async def _check(session: AsyncSession) -> None:
    book = await seed_book(session)
    for index, rule in enumerate(RULES):
        _add(session, book, rule, _day(index))
    await session.commit()

    wrong: list[tuple[str, object, object, object]] = []
    for index, rule in enumerate(RULES):
        day, expected, moved = _day(index), _expected(rule), _moved(rule)
        plain_ignored = len(rule.parts) == 1 and rule.kind.category == "ignored"
        found = {
            "month summary": await _summary(session, book, day),
            "projections": await _projections(session, book, day),
            "calendar": await _calendar(session, book, day),
            "balance chart": await _chart(session, book, day),
        }
        wanted = {
            "month summary": (expected, bool(moved)),
            "projections": expected,
            "calendar": (expected, ZERO if plain_ignored else moved),
            "balance chart": _balance_change(rule),
        }
        # An ignored rule is listed nowhere upcoming.
        if not plain_ignored:
            found["upcoming list"] = await _upcoming(session, book, day)
            wanted["upcoming list"] = expected
        wrong += [
            (reader, rule.parts, wanted[reader], value) for reader, value in found.items() if value != wanted[reader]
        ]
    assert not wrong, f"{len(wrong)} readings differ, first: {wrong[:4]}"


@pytest.mark.usefixtures("clean_db")
async def test_every_reader_counts_a_rule_as_its_posted_row(session: AsyncSession) -> None:
    await _check(session)


async def test_every_reader_counts_a_rule_as_its_posted_row_on_postgresql(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        await _check(session)


@pytest.mark.usefixtures("clean_db")
async def test_the_balance_chart_dates_a_rule_as_its_pending_row_in_accrual_mode(session: AsyncSession) -> None:
    """A purchase waits for its bill's due date, a payment moves the card on its own day."""
    await admin_service.set_app_setting(session, "credit_card_accounting_mode", "accrual")
    rules, rows = await seed_book(session), await seed_book(session)
    plain = [rule for rule in RULES if len(rule.parts) == 1]
    for book in (rules, rows):
        book.accounts["credit_card"].statement_close_day = 5
        book.accounts["credit_card"].payment_due_day = 25
    for index, rule in enumerate(plain):
        day, kind = _day(index), rule.kind
        _add(session, rules, rule, day)
        due = compute_effective_date(day, 5, 25) if kind.account == "credit_card" else day
        session.add(
            rows.row(
                kind.account,
                kind.type,
                kind.category,
                description=kind.description,
                date=day,
                effective_date=due,
                status="pending",
            )
        )
    await session.commit()

    months = [_day(index).replace(day=1) for index in range(len(plain) + 2)]
    wanted = {month: await _chart_changes(session, rows, month) for month in months}
    found = {month: await _chart_changes(session, rules, month) for month in months}

    assert {day for changes in wanted.values() for day in changes} == {10, 25}
    assert found == wanted
