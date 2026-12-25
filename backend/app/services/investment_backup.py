"""The fork's investment records in backups: contributions, evidence, owned transfers and recoveries.

Their JSON documents point at each other, and several keys are digests over row
ids, so a restore that assigns new ids rewrites the documents and derives the
keys again.
"""

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, status
from sqlalchemy import select

from app.core.database import Base
from app.models.asset_contribution import AssetContribution
from app.models.asset_transaction import AssetTransaction
from app.models.investment_evidence import (
    InvestmentEvent,
    InvestmentHistoryCollection,
    InvestmentLeg,
    InvestmentObservation,
    InvestmentObservationLink,
    InvestmentSourceReview,
)
from app.models.owned_transfer import (
    InvestmentIncident,
    InvestmentMovementApplication,
    InvestmentOwnedTransfer,
    InvestmentOwnership,
)
from app.models.recovery_evidence import InvestmentRecoveryEntry, InvestmentRecoveryReview
from app.schemas.investment_evidence import EvidenceObservationInput
from app.services import investment_evidence_service as evidence
from app.services import owned_transfer_service

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

# Parents before children, the order a restore inserts them in.
MODELS: dict[str, Any] = {
    model.__tablename__: model
    for model in (
        AssetContribution,
        InvestmentObservation,
        InvestmentHistoryCollection,
        InvestmentEvent,
        InvestmentLeg,
        InvestmentObservationLink,
        InvestmentOwnership,
        InvestmentMovementApplication,
        InvestmentOwnedTransfer,
        InvestmentIncident,
        InvestmentSourceReview,
        InvestmentRecoveryEntry,
        InvestmentRecoveryReview,
    )
}
_DOCUMENT_MODELS = (AssetTransaction, *MODELS.values())
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def holds_references(model: type, value: object) -> bool:
    return model in _DOCUMENT_MODELS and isinstance(value, (dict, list))


def rewrite_references(value: Any, replacements: Mapping[str, str]) -> Any:  # noqa: ANN401 -- any JSON value
    """``value`` with every replaced string, and every replaced id inside a string or a key."""
    if isinstance(value, str):
        if value in replacements:
            return replacements[value]
        return _UUID.sub(lambda match: replacements.get(match[0], match[0]), value)
    if isinstance(value, list):
        return [rewrite_references(item, replacements) for item in value]
    if isinstance(value, dict):
        return {
            rewrite_references(key, replacements): rewrite_references(item, replacements) for key, item in value.items()
        }
    return value


def in_insert_order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A review that supersedes another comes after it, as the foreign key requires."""
    by_id = {row.get("id"): row for row in rows}

    def depth(row: dict[str, Any]) -> int:
        count = 0
        while (row := by_id.get(row.get("supersedes_id"), {})) and count < len(rows):
            count += 1
        return count

    return sorted(rows, key=depth)


async def refuse_to_drop(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    cleared: set[str],
    never_backed_up: set[str],
    put_back: frozenset[tuple[str, str]],
) -> None:
    """Refuse a restore over a workspace that would delete, or unlink, records the archive cannot put back.

    ``cleared`` names the tables the archive holds: the restore empties them and fills them again. ``put_back``
    names the (table, column) links it writes back on rows it leaves in place.
    """
    lost = await _unheld_rows(
        session, workspace_id, cleared=cleared, never_backed_up=never_backed_up, put_back=put_back
    )
    # Investment records point at holdings from inside their documents, where no foreign key reaches.
    if cleared & {"assets", "asset_groups"}:
        for name, model in MODELS.items():
            if name not in cleared and await session.scalar(
                select(model.id).where(model.workspace_id == workspace_id).limit(1)
            ):
                lost.add(name)
    if lost:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This backup does not hold these records of this workspace, and restoring it here would delete them "
                "or cut their links: "
                + ", ".join(sorted(name.replace("_", " ") for name in lost))
                + ". Restore it into a new workspace instead."
            ),
        )


async def _unheld_rows(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    cleared: set[str],
    never_backed_up: set[str],
    put_back: frozenset[tuple[str, str]],
) -> set[str]:
    """Tables the archive lacks whose rows the database would delete, or unlink, along with a cleared one."""
    lost: set[str] = set()
    for table in Base.metadata.sorted_tables:
        if table.name in cleared or table.name in never_backed_up:
            continue
        for key in table.foreign_keys:
            parent = key.column.table
            unlinked = key.ondelete == "SET NULL" and (table.name, key.parent.name) not in put_back
            if parent.name not in cleared or not (key.ondelete == "CASCADE" or unlinked):
                continue
            parents = select(key.column).where(parent.c.workspace_id == workspace_id)
            if await session.scalar(select(key.parent).where(key.parent.in_(parents)).limit(1)) is not None:
                lost.add(table.name)
    return lost


async def _rows(session: AsyncSession, model: type, workspace_id: uuid.UUID) -> list[Any]:
    query = select(model).where(model.workspace_id == workspace_id).execution_options(populate_existing=True)
    return list((await session.scalars(query)).all())


async def rekey_restored(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    archived_transactions: list[dict[str, Any]],
    id_map: Mapping[str, str],
) -> None:
    """Derive the digests over row ids again, so restored records still recognize their own evidence."""
    await session.flush()
    keys: dict[str, str] = {}
    observations = {row.id: row for row in await _rows(session, InvestmentObservation, workspace_id)}
    inputs = {key: EvidenceObservationInput.model_validate(row.payload) for key, row in observations.items()}
    taken: set[tuple[str, str]] = set()
    for key, row in observations.items():
        identity = evidence.identity_key(row.group_id, row.connection_id, inputs[key])
        fingerprint = evidence.observation_fingerprint(inputs[key])
        # Records of two replaced connections of one wallet meet here; the later keeps its old key.
        if (identity, fingerprint) in taken:
            continue
        taken.add((identity, fingerprint))
        keys |= {row.identity_key: identity, row.fingerprint: fingerprint}
        row.identity_key, row.fingerprint = identity, fingerprint

    legs = {row.id: row for row in await _rows(session, InvestmentLeg, workspace_id)}
    events = {row.id: row for row in await _rows(session, InvestmentEvent, workspace_id)}
    for leg in legs.values():
        event, row = events[leg.event_id], observations[leg.observation_id]
        source = inputs[leg.observation_id]
        event.event_key = evidence.content_digest(
            [
                str(event.group_id),
                str(row.connection_id),
                source.provider,
                source.source,
                source.order_ref or row.identity_key,
            ]
        )

    for entry in await _rows(session, InvestmentRecoveryEntry, workspace_id):
        row = observations[entry.observation_id]
        facts = {name: value for name, value in entry.payload.items() if name != "key"}
        entry.entry_key = evidence.content_digest([row.identity_key, entry.payload["leg_key"], entry.payload["role"]])
        entry.fingerprint = evidence.content_digest([evidence.observation_fingerprint(inputs[row.id]), facts])

    unresolved = {
        owned_transfer_service.unresolved_leg_key(old): owned_transfer_service.unresolved_leg_key(new)
        for old, new in id_map.items()
    }
    applications = await _rows(session, InvestmentMovementApplication, workspace_id)
    transactions = {str(row.id): row for row in await _rows(session, AssetTransaction, workspace_id)}
    archived = {id_map.get(str(row["id"]), str(row["id"])): row for row in archived_transactions}
    for application in applications:
        application.application_key = unresolved.get(application.application_key, application.application_key)
        for identifier, recorded in application.payload.get("dependency_transactions", {}).items():
            tx, source = transactions.get(identifier), archived.get(identifier)
            if tx is None or source is None:
                continue
            # Only a dependency that still matched is carried over: a changed source must stay reported.
            as_recorded = AssetTransaction(
                id=uuid.UUID(str(source["id"])),
                kind=tx.kind,
                quantity=tx.quantity,
                price=tx.price,
                fee=tx.fee,
                date=tx.date,
                created_at=tx.created_at,
                movement=source.get("movement"),
            )
            if owned_transfer_service.transaction_fingerprint(as_recorded) == recorded:
                keys[recorded] = owned_transfer_service.transaction_fingerprint(tx)

    for model in (InvestmentMovementApplication, InvestmentSourceReview, InvestmentOwnedTransfer):
        for row in await _rows(session, model, workspace_id):
            row.payload = rewrite_references(row.payload, keys)
    await session.flush()
