"""A restore over a workspace never deletes, or unlinks, rows the archive does not hold.

PostgreSQL only: it is the database's ``ON DELETE`` that removes the rows and the links.
"""

from __future__ import annotations

import io
import uuid
import zipfile
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import JSON, Boolean, Date, DateTime, Integer, Numeric, String, Uuid, func, select

from app.core.database import Base
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import backup_service, investment_backup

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
# Every ``ON DELETE SET NULL`` as (parent, child, column). The restore writes these back on rows it leaves in place,
_PUT_BACK = [
    ("credit_card_bills", "transactions", "bill_id"),
    ("invoice_schedules", "invoices", "schedule_id"),
    ("payees", "transactions", "payee_id"),
    ("product_prices", "invoice_lines", "price_id"),
    ("products", "invoice_lines", "product_id"),
    ("recurring_transactions", "transactions", "recurring_transaction_id"),
]
# cannot write these back, so it refuses,
_CUT = [
    ("accounts", "asset_groups", "account_id"),
    ("accounts", "goals", "account_id"),
    ("asset_groups", "assets", "group_id"),
    ("asset_groups", "goals", "asset_group_id"),
    ("asset_groups", "investment_events", "group_id"),
    ("asset_groups", "investment_history_collections", "group_id"),
    ("asset_groups", "investment_observations", "group_id"),
    ("asset_groups", "investment_source_reviews", "group_id"),
    ("asset_transactions", "investment_legs", "asset_transaction_id"),
    ("assets", "accounts", "secured_asset_id"),
    ("assets", "investment_legs", "asset_id"),
    ("import_logs", "asset_contributions", "import_id"),
    ("import_logs", "asset_transactions", "import_id"),
    ("import_logs", "investment_observation_links", "import_id"),
    ("import_logs", "investment_observations", "import_id"),
    ("import_logs", "recurring_transactions", "import_log_id"),
    ("transactions", "group_settlements", "receiver_transaction_id"),
    ("transactions", "group_settlements", "transaction_id"),
    ("transactions", "invoice_deductions", "transaction_id"),
    ("transactions", "reconciliation_events", "transaction_id"),
]
# goes with its own table, so no archive holds one end only,
_WITHIN_ONE_TABLE = [("invoices", "invoices", "corrects_id")]
# and sits on rows no backup holds, which do not block one.
_UNLINKED_UNSAVED = [
    ("accounts", "document_extractions", "account_id"),
    ("categories", "category_suggestions", "category_id"),
    ("categories", "category_suggestions", "final_category_id"),
    ("import_logs", "document_extractions", "import_log_id"),
    ("transactions", "document_extractions", "transaction_id"),
]
# The values a check constraint asks for.
_REQUIRED = {
    "asset_contributions": {"kind": "contribution", "party": "self", "amount": 1},
    "invoice_deductions": {"kind": "other"},
    "invoice_schedules": {"frequency": "monthly", "end_type": "never"},
    "reconciliation_events": {"action": "linked", "expectation_kind": "transaction"},
    "reconciliation_suggestions": {"expectation_kind": "transaction"},
}
_REQUIRED_WITH_THE_LINK = {
    "schedule_id": {"sequence": 1, "period_start": date(2026, 1, 1), "period_end": date(2026, 1, 31)},
}


@pytest_asyncio.fixture
async def session(postgres_sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


async def _owner(session: AsyncSession, email: str = "owner@example.com") -> tuple[User, Workspace]:
    user = User(id=uuid.uuid4(), email=email, hashed_password="x")  # noqa: S106 -- never signed in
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
    workspace = owner[1]
    await session.refresh(workspace)
    archive = backup_service.build_backup_archive(
        {"metadata.json": {"format_version": "1.0", "workspace_id": str(workspace.id)}, f"{entity}.json": []}
    )
    await _restore_archive(session, owner, archive, mode)


async def _export(session: AsyncSession, owner: tuple[User, Workspace]) -> bytes:
    await session.refresh(owner[1])
    return await backup_service.build_backup_zip(session, owner[1])


def _only(data: bytes, entity: str) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(output, "w") as target:
        for name in ("metadata.json", f"{entity}.json"):
            target.writestr(name, source.read(name))
    return output.getvalue()


async def _restore_archive(
    session: AsyncSession,
    owner: tuple[User, Workspace],
    archive: bytes,
    mode: backup_service.BackupRestoreMode = backup_service.BackupRestoreMode.current_workspace,
) -> None:
    user, workspace = owner
    await session.refresh(user)
    await session.refresh(workspace)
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


async def _linked_row(
    session: AsyncSession, owner: tuple[User, Workspace], parent: str, child: str, column: str
) -> tuple[object, object]:
    target = await _add(session, parent, owner)
    row = await _add(session, child, owner, **{column: target}, **_REQUIRED_WITH_THE_LINK.get(column, {}))
    await session.commit()
    return row, target


async def _link(session: AsyncSession, child: str, column: str, row: object) -> object:
    table = Base.metadata.tables[child]
    return (await session.execute(select(table.c[column]).where(table.c.id == row))).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize(("parent", "child", "column"), _CUT)
async def test_a_link_the_restore_would_cut_blocks_it(
    session: AsyncSession, parent: str, child: str, column: str
) -> None:
    owner = await _owner(session)
    row, target = await _linked_row(session, owner, parent, child, column)
    archive = _only(await _export(session, owner), parent)

    with pytest.raises(HTTPException) as error:
        await _restore_archive(session, owner, archive)

    assert error.value.status_code == 400
    assert child.replace("_", " ") in error.value.detail
    assert await _link(session, child, column, row) == target


@pytest.mark.asyncio
@pytest.mark.parametrize(("parent", "child", "column"), _PUT_BACK)
async def test_a_link_the_restore_puts_back_does_not_block(
    session: AsyncSession, parent: str, child: str, column: str
) -> None:
    owner = await _owner(session)
    row, target = await _linked_row(session, owner, parent, child, column)
    archive = _only(await _export(session, owner), parent)

    await _restore_archive(session, owner, archive)

    assert await _link(session, child, column, row) == target


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parent", "child", "column"),
    # Investment records need documents that agree with each other: test_backup_investment_records restores them.
    [key for key in _PUT_BACK + _CUT + _WITHIN_ONE_TABLE if key[1] not in investment_backup.MODELS],
)
async def test_an_export_of_this_version_restores_in_place_with_its_links(
    session: AsyncSession, parent: str, child: str, column: str
) -> None:
    owner = await _owner(session)
    row, target = await _linked_row(session, owner, parent, child, column)
    archive = await _export(session, owner)

    await _restore_archive(session, owner, archive)

    assert await _link(session, child, column, row) == target


@pytest.mark.asyncio
@pytest.mark.parametrize(("parent", "child", "column"), _UNLINKED_UNSAVED)
async def test_links_of_rows_no_backup_holds_do_not_block(
    session: AsyncSession, parent: str, child: str, column: str
) -> None:
    owner = await _owner(session)
    row, _target = await _linked_row(session, owner, parent, child, column)

    await _restore(session, owner, parent, backup_service.BackupRestoreMode.current_workspace)

    assert await _link(session, child, column, row) is None


@pytest.mark.asyncio
async def test_a_copy_of_a_wallet_keeps_its_account(session: AsyncSession) -> None:
    owner = await _owner(session)
    wallet, account = await _linked_row(session, owner, "accounts", "asset_groups", "account_id")
    archive = await _export(session, owner)

    await _restore_archive(session, owner, archive, backup_service.BackupRestoreMode.new_workspace)

    wallets = Base.metadata.tables["asset_groups"]
    [(copy, linked)] = (
        await session.execute(select(wallets.c.id, wallets.c.account_id).where(wallets.c.id != wallet))
    ).all()
    accounts = Base.metadata.tables["accounts"]
    of_the_copy = select(accounts.c.workspace_id).where(accounts.c.id == linked)
    assert linked != account
    assert (await session.execute(of_the_copy)).scalar_one() == (
        await session.execute(select(wallets.c.workspace_id).where(wallets.c.id == copy))
    ).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("restored", ["receiver", "payer"])
async def test_a_settlement_keeps_the_receivers_transaction_of_another_workspace(
    session: AsyncSession, restored: str
) -> None:
    owners = {"receiver": await _owner(session), "payer": await _owner(session, "payer@example.com")}
    received = await _add(session, "transactions", owners["receiver"])
    settlement = await _add(session, "group_settlements", owners["payer"], receiver_transaction_id=received)
    await session.commit()
    archive = await _export(session, owners[restored])

    await _restore_archive(session, owners[restored], archive)

    assert await _link(session, "group_settlements", "receiver_transaction_id", settlement) == received


def _keys_into_the_backup(ondelete: str) -> set[tuple[str, str, str]]:
    backed_up = {
        _ENTITY_OF_TABLE.get(spec.model.__table__.name, spec.model.__table__.name)
        for spec in backup_service.MODEL_SPECS.values()
        if spec.model is not None
    } | {"collection_accounts", "collection_asset_groups"}
    return {
        (key.column.table.name, table.name, key.parent.name)
        for table in Base.metadata.tables.values()
        for key in table.foreign_keys
        if key.ondelete == ondelete and _ENTITY_OF_TABLE.get(key.column.table.name, key.column.table.name) in backed_up
    }


def test_every_table_a_restore_can_cascade_into_is_listed() -> None:
    cascades = {(parent, child) for parent, child, _column in _keys_into_the_backup("CASCADE")}
    assert cascades == set(_HELD_BY_THE_BACKUP) | set(_NEVER_BACKED_UP)


@pytest.mark.parametrize("content", backup_service.BackupContent)
def test_no_export_of_this_version_leaves_out_a_link_it_would_cut(content: backup_service.BackupContent) -> None:
    held = set(backup_service.entity_names_for_content(content))
    cut = {(child, column) for parent, child, column in _CUT if parent in held and child not in held}
    assert cut == set()


def test_every_link_a_restore_can_cut_is_listed() -> None:
    assert _keys_into_the_backup("SET NULL") == set(_PUT_BACK + _CUT + _WITHIN_ONE_TABLE + _UNLINKED_UNSAVED)
