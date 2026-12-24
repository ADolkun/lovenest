"""Migration 140 on real PostgreSQL: amount rules keep matching what they did."""

import importlib.util
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.models.rule import Rule
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services import rule_engine
from app.services.rule_engine import evaluate_conditions

_MIGRATION_PATH = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "140_sign_debit_rule_amounts.py"
_SPEC = importlib.util.spec_from_file_location("sign_debit_rule_amounts", _MIGRATION_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)

DEBIT = {"field": "type", "op": "equals", "value": "debit"}

TRANSACTIONS = [
    Transaction(type=kind, amount=Decimal(value), description="SHOP")
    for kind in ("debit", "credit")
    for value in ("5.00", "20.00", "50.00", "75.00", "120.00")
]


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions: async_sessionmaker[AsyncSession]) -> None:
    """The reused user fixture starts in a fresh per-test PostgreSQL schema."""


def _matches(
    conditions_op: str, conditions: list[dict[str, Any]], *, magnitude: bool, monkeypatch: pytest.MonkeyPatch
) -> list[int]:
    with monkeypatch.context() as patch:
        if magnitude:
            patch.setattr(rule_engine, "_signed_amount", lambda tx, raw: rule_engine._to_decimal(raw))
        return [i for i, tx in enumerate(TRANSACTIONS) if evaluate_conditions(conditions_op, conditions, tx)]


async def _run(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    schema = cast("AsyncEngine", session.bind).get_execution_options()["schema_translate_map"][None]
    conn = await session.connection()
    # The migration's raw SQL bypasses schema_translate_map.
    await conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))

    def run(sync_conn: Connection) -> None:
        monkeypatch.setattr(migration.op, "get_bind", lambda: sync_conn)
        getattr(migration, step)()

    await conn.run_sync(run)


async def _conditions(session: AsyncSession, rule_id: uuid.UUID) -> list[Any]:
    session.expire_all()
    conditions = await session.scalar(select(Rule.conditions).where(Rule.id == rule_id))
    assert conditions is not None
    return conditions


def _rule(
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    conditions: list[dict[str, Any]],
    *,
    conditions_op: str = "and",
    source: str | None = None,
) -> Rule:
    return Rule(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        name=f"r-{uuid.uuid4().hex[:6]}",
        conditions_op=conditions_op,
        conditions=conditions,
        actions=[{"op": "append_notes", "value": "#x"}],
        source=source,
    )


async def test_upgrade_signs_debit_rules_and_downgrade_restores_them(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    band = [
        DEBIT,
        {"field": "amount", "op": "gte", "value": "20"},
        {"field": "amount", "op": "lte", "value": 75},
    ]
    grouped = [
        DEBIT,
        {
            "op": "or",
            "conditions": [
                {"field": "amount", "op": "lt", "value": "10.00"},
                {"field": "amount", "op": "gt", "value": 100.0},
            ],
        },
    ]
    already_signed = [DEBIT, {"field": "amount", "op": "lte", "value": "-50"}]
    unscoped = [
        {"field": "description", "op": "contains", "value": "SHOP"},
        {"field": "amount", "op": "equals", "value": "50.00"},
    ]
    unscoped_signed = [
        {"field": "description", "op": "contains", "value": "SHOP"},
        {
            "op": "or",
            "conditions": [
                {"field": "amount", "op": "equals", "value": "50.00"},
                {"field": "amount", "op": "equals", "value": "-50.00"},
            ],
        },
    ]
    negative_bound = [{"field": "amount", "op": "gte", "value": "-50"}]
    from_pack = [DEBIT, {"field": "amount", "op": "gte", "value": "20"}]

    rules = {
        "band": _rule(test_user.id, test_workspace.id, band),
        "grouped": _rule(test_user.id, test_workspace.id, grouped),
        "already_signed": _rule(test_user.id, test_workspace.id, already_signed),
        "unscoped": _rule(test_user.id, test_workspace.id, unscoped),
        "negative_bound": _rule(test_user.id, test_workspace.id, negative_bound),
        "from_pack": _rule(test_user.id, test_workspace.id, from_pack, source="pack:test"),
    }
    session.add_all(rules.values())
    await session.flush()
    ids = {name: rule.id for name, rule in rules.items()}

    for original in (band, grouped, unscoped):
        before = _matches("and", original, magnitude=True, monkeypatch=monkeypatch)
        assert before
        assert _matches("and", original, magnitude=False, monkeypatch=monkeypatch) != before

    caplog.set_level("INFO", logger="alembic.runtime.migration")
    await _run(session, monkeypatch, "upgrade")

    assert await _conditions(session, ids["band"]) == [
        DEBIT,
        {"field": "amount", "op": "lte", "value": "-20"},
        {"field": "amount", "op": "gte", "value": -75},
    ]
    for name, original in (("band", band), ("grouped", grouped), ("unscoped", unscoped)):
        signed = await _conditions(session, ids[name])
        assert _matches("and", signed, magnitude=False, monkeypatch=monkeypatch) == _matches(
            "and", original, magnitude=True, monkeypatch=monkeypatch
        )
    assert await _conditions(session, ids["already_signed"]) == already_signed
    assert await _conditions(session, ids["unscoped"]) == unscoped_signed
    assert await _conditions(session, ids["negative_bound"]) == negative_bound
    assert await _conditions(session, ids["from_pack"]) == from_pack
    assert str(ids["negative_bound"]) in caplog.text
    assert str(ids["unscoped"]) not in caplog.text

    await _run(session, monkeypatch, "upgrade")
    assert await _conditions(session, ids["band"]) == [
        DEBIT,
        {"field": "amount", "op": "lte", "value": "-20"},
        {"field": "amount", "op": "gte", "value": -75},
    ]
    assert await _conditions(session, ids["unscoped"]) == unscoped_signed

    await _run(session, monkeypatch, "downgrade")

    assert await _conditions(session, ids["band"]) == band
    assert await _conditions(session, ids["grouped"]) == grouped
    assert await _conditions(session, ids["unscoped"]) == unscoped
    # Saved signed under the new engine, so the old one needs it in magnitudes.
    assert await _conditions(session, ids["already_signed"]) == [
        DEBIT,
        {"field": "amount", "op": "gte", "value": "50"},
    ]
    assert await _conditions(session, ids["from_pack"]) == from_pack
