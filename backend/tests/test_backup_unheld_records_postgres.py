"""A restore over a workspace never cascades away rows the archive does not hold.

PostgreSQL only: it is the database's ``ON DELETE CASCADE`` that removes them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import JSON, Boolean, Date, DateTime, Integer, Numeric, String, Uuid, func, select

from app.core.database import Base
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import backup_service

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy import Column
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_ENTITY_OF_TABLE = {"payee_mapping": "payee_mappings"}
_HELD_BY_THE_BACKUP = [
    ("accounts", "account_cards"),
    ("accounts", "account_reserved_balances"),
    ("accounts", "collection_accounts"),
    ("accounts", "credit_card_bills"),
    ("accounts", "import_logs"),
    ("accounts", "mortgage_payment_allocations"),
    ("accounts", "recurring_transactions"),
    ("asset_groups", "asset_contributions"),
    ("asset_groups", "collection_asset_groups"),
    ("assets", "asset_transactions"),
    ("assets", "asset_values"),
    ("collections", "collection_accounts"),
    ("collections", "collection_asset_groups"),
    ("custom_benchmarks", "custom_benchmark_components"),
    ("groups", "group_members"),
    ("groups", "group_settlements"),
    ("investment_events", "investment_legs"),
    ("invoice_schedules", "invoice_schedule_terms"),
    ("invoices", "invoice_allocations"),
    ("invoices", "invoice_attachments"),
    ("invoices", "invoice_deductions"),
    ("invoices", "invoice_installments"),
    ("invoices", "invoice_lines"),
    ("payees", "payee_mapping"),
    ("payees", "payee_tax_ids"),
    ("products", "product_prices"),
    ("recurring_transactions", "recurring_transaction_category_lines"),
    ("transactions", "invoice_allocations"),
    ("transactions", "mortgage_payment_allocations"),
    ("transactions", "reconciliation_suggestions"),
    ("transactions", "reimbursement_allocations"),
    ("transactions", "transaction_attachments"),
    ("transactions", "transaction_category_lines"),
    ("transactions", "transaction_splits"),
]
_NEVER_BACKED_UP = [("accounts", "account_connection_links"), ("transactions", "category_suggestions")]
# The values a check constraint asks for.
_REQUIRED = {
    "asset_contributions": {"kind": "contribution", "party": "self", "amount": 1},
    "invoice_deductions": {"kind": "other"},
    "invoice_schedules": {"frequency": "monthly", "end_type": "never"},
    "reconciliation_suggestions": {"expectation_kind": "transaction"},
}


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


async def _owner(session: AsyncSession) -> tuple[User, Workspace]:
    user = User(id=uuid.uuid4(), email="owner@example.com", hashed_password="x")  # noqa: S106 -- never signed in
    session.add(user)
    await session.flush()
    workspace = Workspace(id=uuid.uuid4(), name="Household", created_by_user_id=user.id)
    session.add(workspace)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role="owner"))
    await session.commit()
    return user, workspace


def _value(column: Column[Any]) -> object:
    kinds: list[tuple[type, object]] = [
        (Uuid, uuid.uuid4()),
        (Boolean, False),
        (Integer, 1),
        (Numeric, 1),
        (DateTime, datetime(2026, 1, 1, tzinfo=UTC)),
        (Date, date(2026, 1, 1)),
        (JSON, {}),
        (String, uuid.uuid4().hex[: getattr(column.type, "length", None) or 8]),
    ]
    return next(value for kind, value in kinds if isinstance(column.type, kind))


async def _add(session: AsyncSession, name: str, owner: tuple[User, Workspace], **values: object) -> object:
    """One row of ``name``, with every row it requires, and the key that others point at."""
    user, workspace = owner
    table = Base.metadata.tables[name]
    values = {**_REQUIRED.get(name, {}), **values}
    for column in table.columns:
        key = column.name
        if key in values:
            continue
        if key == "id" and isinstance(column.type, Uuid):
            values[key] = uuid.uuid4()
        elif key == "workspace_id":
            values[key] = workspace.id
        elif column.nullable or column.default is not None or column.server_default is not None:
            continue
        elif column.foreign_keys:
            target = next(iter(column.foreign_keys)).column.table.name
            values[key] = user.id if target == "users" else await _add(session, target, owner)
        else:
            values[key] = _value(column)
    await session.execute(table.insert().values(**values))
    return values.get("id")


async def _count(session: AsyncSession, name: str) -> int:
    return (await session.execute(select(func.count()).select_from(Base.metadata.tables[name]))).scalar_one()


async def _restore(
    session: AsyncSession, owner: tuple[User, Workspace], entity: str, mode: backup_service.BackupRestoreMode
) -> None:
    """Restore an archive that holds ``entity``, empty, and nothing else."""
    user, workspace = owner
    await session.refresh(user)
    await session.refresh(workspace)
    archive = backup_service.build_backup_archive(
        {"metadata.json": {"format_version": "1.0", "workspace_id": str(workspace.id)}, f"{entity}.json": []}
    )
    await backup_service.restore_backup_bytes(
        session,
        data=archive,
        target_user_id=user.id,
        current_workspace=workspace,
        content=backup_service.BackupContent.both,
        mode=mode,
        confirmation="RESTORE",
    )


async def _child_row(session: AsyncSession, owner: tuple[User, Workspace], parent: str, child: str) -> None:
    # An allocation points at an invoice twice, and only `credit_note_id`, the first by name, makes a valid row alone.
    column = min(
        key.parent.name
        for key in Base.metadata.tables[child].foreign_keys
        if key.column.table.name == parent and key.ondelete == "CASCADE"
    )
    await _add(session, child, owner, **{column: await _add(session, parent, owner)})
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(("parent", "child"), _HELD_BY_THE_BACKUP)
async def test_rows_the_archive_lacks_block_a_restore_in_place(session: AsyncSession, parent: str, child: str) -> None:
    owner = await _owner(session)
    await _child_row(session, owner, parent, child)
    rows = await _count(session, child)

    with pytest.raises(HTTPException) as error:
        await _restore(
            session, owner, _ENTITY_OF_TABLE.get(parent, parent), backup_service.BackupRestoreMode.current_workspace
        )

    assert error.value.status_code == 400
    assert child.replace("_", " ") in error.value.detail
    assert await _count(session, child) == rows


@pytest.mark.asyncio
@pytest.mark.parametrize(("parent", "child"), _HELD_BY_THE_BACKUP)
async def test_the_same_archive_opens_a_new_workspace(session: AsyncSession, parent: str, child: str) -> None:
    owner = await _owner(session)
    await _child_row(session, owner, parent, child)
    rows = await _count(session, child)

    entity = _ENTITY_OF_TABLE.get(parent, parent)
    await _restore(session, owner, entity, backup_service.BackupRestoreMode.new_workspace)

    assert await _count(session, child) == rows


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", sorted({parent for parent, _child in _HELD_BY_THE_BACKUP}))
async def test_a_parent_without_such_rows_is_replaced(session: AsyncSession, parent: str) -> None:
    owner = await _owner(session)
    await _add(session, parent, owner)
    await session.commit()

    await _restore(session, owner, parent, backup_service.BackupRestoreMode.current_workspace)

    assert await _count(session, parent) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("parent", "child"), _NEVER_BACKED_UP)
async def test_rows_no_backup_ever_holds_do_not_block(session: AsyncSession, parent: str, child: str) -> None:
    owner = await _owner(session)
    await _child_row(session, owner, parent, child)

    await _restore(session, owner, parent, backup_service.BackupRestoreMode.current_workspace)

    assert await _count(session, parent) == 0


def test_every_table_a_restore_can_cascade_into_is_listed() -> None:
    backed_up = {
        _ENTITY_OF_TABLE.get(spec.model.__table__.name, spec.model.__table__.name)
        for spec in backup_service.MODEL_SPECS.values()
        if spec.model is not None
    } | {"collection_accounts", "collection_asset_groups"}
    cascades = {
        (key.column.table.name, table.name)
        for table in Base.metadata.tables.values()
        for key in table.foreign_keys
        if key.ondelete == "CASCADE" and _ENTITY_OF_TABLE.get(key.column.table.name, key.column.table.name) in backed_up
    }
    assert cascades == set(_HELD_BY_THE_BACKUP) | set(_NEVER_BACKED_UP)
