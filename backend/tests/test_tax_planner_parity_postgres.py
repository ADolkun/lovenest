"""The tax planner reads the ledger with its own SQL (extras/tax): on the same rows it says what the dashboard says.

PostgreSQL only: the planner's queries are written for it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import random
import re
import sys
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.models.account import Account
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import dashboard_service

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator, Mapping
    from types import ModuleType

    from sqlalchemy import Connection, Result
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from sqlalchemy.orm import Session

_PLANNER = Path(__file__).resolve().parents[2] / "extras" / "tax"
_MONTH = date(2026, 3, 1)
# One cent: the dashboard takes a split row's lines in whole cents, the planner sums them unrounded.
_ROUNDING = 0.015
# Even seeds make plain ledgers, whose write-offs are compared too; odd ones add a foreign
# currency and expenses paid back beyond their amount.
_SEEDS = range(8)


def _load(name: str, as_name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(as_name, _PLANNER / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[as_name] = module
    spec.loader.exec_module(module)
    return module


# Its module is named `app`, like this package, so it is loaded by path.
_load("tax_engine", "tax_engine")
planner = _load("app", "tax_planner")


class _Cursor:
    """A psycopg cursor's surface over the test's own SQLAlchemy connection."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._result: Result[Any]

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, query: str, params: Mapping[str, object]) -> None:
        values = {
            key: date.fromisoformat(str(value)) if key in {"start", "end"} else value for key, value in params.items()
        }
        named = re.sub(r"%\((\w+)\)s", r":\1", query).replace("%%", "%")
        self._result = self._connection.execute(text(named), values)

    def fetchone(self) -> object:
        return self._result.fetchone()

    def fetchall(self) -> object:
        return self._result.fetchall()


def _planner_says(session: Session, workspace_id: uuid.UUID) -> tuple[float, dict[str, float]]:
    connection = session.connection()
    # The test's schema is mapped by SQLAlchemy, which SQL text does not go through.
    schema = connection.get_execution_options()["schema_translate_map"][None]
    connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
    # Without statistics Postgres picks a plan for the allocation join that takes minutes.
    for table in ("accounts", "categories", "reimbursement_allocations", "transaction_category_lines", "transactions"):
        connection.execute(text(f'ANALYZE "{schema}".{table}'))
    cursor = _Cursor(connection)

    class _Connection:
        def cursor(self) -> _Cursor:
            return cursor

    @contextlib.contextmanager
    def connect() -> Generator[_Connection]:
        yield _Connection()

    auth = {"X-Workspace-Id": str(workspace_id)}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(planner, "DATABASE_URL", "postgresql://test")
        patch.setattr(planner, "HUB_WORKSPACE_ID", str(workspace_id))
        patch.setattr(planner, "db_conn", connect)
        patch.setattr(planner, "_ytd_end", lambda: "2027-01-01")
        patch.setattr(planner, "_reportable_gain", lambda _auth: {})
        patch.setattr(planner, "_reportable_income", lambda _auth: {})
        income, writeoffs = planner.prefill(auth), planner.writeoffs(auth)
    assert "error" not in income
    assert "error" not in writeoffs
    return income["total_income"], {row["category"]: row["total"] for row in writeoffs["schedule_c"]}


class _Ledger:
    def __init__(self, seed: int, user: User, workspace: Workspace) -> None:
        self.random = random.Random(seed)
        self.plain = seed % 2 == 0
        self.owner = {"user_id": user.id, "workspace_id": workspace.id}
        business = CategoryGroup(id=uuid.uuid4(), name="Business / Schedule C", **self.owner)
        self.categories = {
            name: Category(id=uuid.uuid4(), name=name, **self.owner, **kind)
            for name, kind in {
                "Salary": {"is_income": True},
                "Bonus": {"is_income": True},
                "Dining": {"is_income": False},
                "Software": {"group_id": business.id},
                "Travel": {"group_id": business.id},
                "Moves": {"treat_as_transfer": True},
                "Hidden": {"is_ignored": True},
            }.items()
        }
        self.accounts = [
            Account(id=uuid.uuid4(), name=kind, type=kind, currency="USD", **self.owner)
            for kind in ("checking", "credit_card")
        ]
        self.first = [business]
        self.rows: list[Transaction] = list[Transaction]()
        self.parts: list[TransactionCategoryLine | ReimbursementAllocation] = []

    def fill(self) -> None:
        for _ in range(14):
            self._row()
        self._link()

    def _row(self) -> None:
        kind = self.random.choice(["credit", "debit"])
        account = self.random.choice(self.accounts)
        amount = Decimal(self.random.randrange(1000, 9900)) / 100
        rate = Decimal(1) if self.plain else self.random.choice([Decimal(1), Decimal("1.17")])
        names = list(self.categories)
        lines = self.random.sample(names, self.random.choice([2, 3])) if self.random.random() < 0.5 else []
        category = None if lines else self.random.choice([None, *names])
        card_credit = kind == "credit" and account.type == "credit_card"
        row = Transaction(
            id=uuid.uuid4(),
            account_id=account.id,
            category_id=self.categories[category].id if category else None,
            description=self.random.choice(["SHOP", "PAYMENT THANKS", "REFUND X", "AUTOPAY PAYMENT", "INTEREST"]),
            amount=amount,
            currency="USD" if rate == 1 else "EUR",
            amount_primary=(amount * rate).quantize(Decimal("0.01")),
            date=date(2026, 3, 5),
            effective_date=date(2026, 3, 5),
            type=kind,
            source="manual",
            status="posted",
            has_category_lines=bool(lines),
            card_credit_kind=self.random.choice([None, "payment", "refund"]) if card_credit else None,
            **self.owner,
        )
        self.rows.append(row)
        left = amount
        for position, name in enumerate(lines):
            part = left if position == len(lines) - 1 else (amount / len(lines)).quantize(Decimal("0.01"))
            left -= part
            self.parts.append(
                TransactionCategoryLine(
                    id=uuid.uuid4(),
                    workspace_id=row.workspace_id,
                    transaction_id=row.id,
                    category_id=self.categories[name].id,
                    amount=part,
                    share_type="exact",
                    position=position,
                )
            )

    def _link(self) -> None:
        paybacks = [row for row in self.rows if row.type == "credit"]
        unspent = {row.id: row.amount for row in paybacks}
        for expense in (row for row in self.rows if row.type == "debit"):
            payback = self.random.choice(paybacks) if paybacks else None
            if payback is None or self.random.random() < 0.3:
                continue
            most = unspent[payback.id] if not self.plain else min(unspent[payback.id], expense.amount)
            amount = (most * self.random.choice([Decimal(1), Decimal("0.5"), Decimal("0.3")])).quantize(Decimal("0.01"))
            if not amount:
                continue
            unspent[payback.id] -= amount
            self.parts.append(
                ReimbursementAllocation(
                    id=uuid.uuid4(),
                    workspace_id=expense.workspace_id,
                    anchor_id=expense.id,
                    counterpart_id=payback.id,
                    amount=amount,
                )
            )


async def _compare(session: AsyncSession, seed: int) -> list[str]:
    user = User(id=uuid.uuid4(), email=f"{seed}@example.com", hashed_password="x")  # noqa: S106 -- never signed in
    user.preferences = {"currency_display": "USD"}
    session.add(user)
    await session.flush()
    workspace = Workspace(id=uuid.uuid4(), name=f"Ledger {seed}", created_by_user_id=user.id)
    session.add(workspace)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role="owner"))
    ledger = _Ledger(seed, user, workspace)
    ledger.fill()
    for batch in (ledger.first, [*ledger.categories.values(), *ledger.accounts], ledger.rows, ledger.parts):
        session.add_all(batch)
        await session.flush()

    summary = await dashboard_service.get_summary(session, workspace.id, user.id, month=_MONTH)
    spending = await dashboard_service.get_spending_by_category(session, workspace.id, user.id, month=_MONTH)
    income, deductions = await session.run_sync(_planner_says, workspace.id)

    found = []
    if abs(income - summary.monthly_income_primary) > _ROUNDING:
        found.append(f"seed {seed} income: planner {income}, dashboard {summary.monthly_income_primary}")
    # Paid back beyond its amount, an expense still comes off the other write-offs, unlike the dashboard's spending.
    if ledger.plain:
        spent = {row.category_name: row.total for row in spending}
        for name in ("Software", "Travel"):
            expected = max(spent.get(name, 0), 0)
            if abs(deductions.get(name, 0) - expected) > _ROUNDING:
                found.append(f"seed {seed} {name}: planner {deductions.get(name, 0)}, dashboard {expected}")
    return found


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.mark.asyncio
async def test_the_planner_agrees_with_the_dashboard(session: AsyncSession) -> None:
    assert [line for seed in _SEEDS for line in await _compare(session, seed)] == []
