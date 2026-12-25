"""The owner's typed and reviewed investment records survive a backup and a restore."""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.asset_contribution import AssetContribution
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.investment_evidence import (
    InvestmentHistoryCollection,
    InvestmentLeg,
    InvestmentObservation,
    InvestmentObservationLink,
    InvestmentSourceReview,
)
from app.models.owned_transfer import InvestmentIncident
from app.schemas.owned_transfer import IncidentCreate
from app.models.recovery_evidence import InvestmentRecoveryEntry
from app.schemas.recovery_evidence import RecoveryReviewInput, RecoveryReviewsRequest
from app.services import backup_service, investment_backup
from app.services import recovery_evidence_service as recovery
from tests.test_owned_transfers_integration import (
    PREFIX,
    checked,
    confirm_transfer,
    pair,
    select_lots,
)
from tests.test_owned_transfers_integration import transfers as transfers
from tests.test_recovery_evidence import entry, ident, retain

if TYPE_CHECKING:
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

UNITS = Decimal("0.123456789012345678")


async def _seed_every_record(v: SimpleNamespace) -> dict[str, Any]:
    session: AsyncSession = v.session
    workspace_id, user_id = v.workspace.id, v.user.id
    transfer = await confirm_transfer(v, await select_lots(v, await pair(v, v.a, v.b)))
    session.add(
        AssetContribution(
            workspace_id=workspace_id,
            group_id=v.a.group_id,
            kind="contribution",
            party="employer",
            amount=Decimal("1234.56"),
            date=date(2025, 1, 31),
            tax_year=2025,
            vested_on=date(2026, 1, 31),
            notes="typed by hand",
        )
    )
    leg = await session.scalar(select(InvestmentLeg).order_by(InvestmentLeg.id).limit(1))
    assert leg is not None
    session.add_all(
        [
            InvestmentHistoryCollection(
                workspace_id=workspace_id,
                group_id=v.a.group_id,
                revision="a" * 64,
                request={"group_id": str(v.a.group_id)},
                payload={"asset_id": str(v.a.id)},
                size_bytes=2,
            ),
            InvestmentIncident(
                workspace_id=workspace_id,
                leg_id=leg.id,
                payload=IncidentCreate(leg_id=leg.id, note="synthetic").model_dump(mode="json"),
                created_by=user_id,
            ),
            InvestmentObservationLink(
                workspace_id=workspace_id,
                observation_id=leg.observation_id,
                source_leg_key=leg.source_leg_key,
                leg_id=leg.id,
                role="corroborates",
                reason_codes=[],
                conflicting_fields=[],
                reviewed_by=user_id,
                reversed_at=datetime(2025, 3, 1, tzinfo=UTC),
            ),
        ]
    )
    observation = await session.get_one(InvestmentObservation, leg.observation_id)
    first = InvestmentSourceReview(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        group_id=v.a.group_id,
        request_key="first",
        fingerprint="b" * 64,
        payload={
            "request": {"action": "associate"},
            "sources": [
                {
                    "observation_id": str(observation.id),
                    "identity_key": observation.identity_key,
                    "fingerprint": observation.fingerprint,
                }
            ],
        },
        created_by=user_id,
    )
    session.add(first)
    await session.flush()
    session.add(
        InvestmentSourceReview(
            workspace_id=workspace_id,
            group_id=v.a.group_id,
            request_key="second",
            fingerprint="c" * 64,
            supersedes_id=first.id,
            payload={"request": {"action": "revoke"}, "sources": []},
            created_by=user_id,
        )
    )
    await session.commit()

    wallet = await session.get_one(AssetGroup, v.c.group_id)
    package = await retain(session, v.workspace, v.user, wallet, [entry(role="equity_statement")])
    assertion = RecoveryReviewInput(
        key="allocation",
        kind="assertion",
        entry_id=ident(package.entries[0].id),
        assertion_kind="provisional_allocation",
        assertion_status="modeled",
        value="110.00000000000000000000000000001",
        currency="USD",
        source_locator="synthetic/model",
        reason="Provisional source assertion",
    )
    await recovery.review_recovery(
        session,
        workspace_id,
        user_id,
        RecoveryReviewsRequest(group_id=wallet.id, expected_revision=package.revision, reviews=[assertion]),
    )
    return transfer


async def _dump(session: AsyncSession, workspace_id: uuid.UUID) -> dict[str, list[dict[str, Any]]]:
    session.expire_all()
    names = [*investment_backup.MODELS, "asset_transactions"]
    return {
        name: sorted(
            await backup_service._fetch_entity_rows(session, name, workspace_id),  # noqa: SLF001 -- the export's own rows
            key=lambda row: str(row["id"]),
        )
        for name in names
    }


async def _restore(v: SimpleNamespace, data: bytes, mode: backup_service.BackupRestoreMode) -> uuid.UUID:
    await v.session.refresh(v.workspace)
    await v.session.refresh(v.user)
    result = await backup_service.restore_backup_bytes(
        v.session,
        data=data,
        target_user_id=v.user.id,
        current_workspace=v.workspace,
        content=backup_service.BackupContent.data,
        mode=mode,
        confirmation="RESTORE",
    )
    return result.workspace_id


@pytest.mark.asyncio
async def test_a_restore_in_place_puts_every_record_back_as_it_was(transfers: SimpleNamespace) -> None:
    v = transfers
    await _seed_every_record(v)
    workspace_id = v.workspace.id
    before = await _dump(v.session, workspace_id)
    assert all(before.values()), [name for name, rows in before.items() if not rows]
    await v.session.refresh(v.workspace)
    data = await backup_service.build_backup_zip(v.session, v.workspace)

    await _restore(v, data, backup_service.BackupRestoreMode.current_workspace)

    assert await _dump(v.session, workspace_id) == before


@pytest.mark.asyncio
async def test_a_copy_in_a_new_workspace_keeps_working(transfers: SimpleNamespace) -> None:
    v = transfers
    original = await _seed_every_record(v)
    source_id = v.workspace.id
    before = await _dump(v.session, source_id)
    await v.session.refresh(v.workspace)
    data = await backup_service.build_backup_zip(v.session, v.workspace)

    restored_id = await _restore(v, data, backup_service.BackupRestoreMode.new_workspace)

    after = await _dump(v.session, restored_id)
    assert {name: len(rows) for name, rows in after.items()} == {name: len(rows) for name, rows in before.items()}
    assert await _dump(v.session, source_id) == before
    old_ids = {row["id"] for rows in before.values() for row in rows}
    leaked = [name for name, rows in after.items() if any(old in json.dumps(rows) for old in old_ids)]
    assert leaked == []
    assert after["asset_contributions"][0]["amount"] == "1234.56"

    headers = {**v.headers, "X-Workspace-Id": str(restored_id)}
    index = checked(await v.client.get(f"{PREFIX}/transfers", headers=headers))
    [copy] = index["transfers"]
    assert copy["reason_codes"] == original["reason_codes"]
    assert sorted((Decimal(e["quantity"]), e["basis_complete"]) for e in copy["effects"]) == sorted(
        (Decimal(e["quantity"]), e["basis_complete"]) for e in original["effects"]
    )

    # Its own evidence is recognized, not retained a second time.
    entries = await v.session.scalars(
        select(InvestmentRecoveryEntry).where(InvestmentRecoveryEntry.workspace_id == restored_id)
    )
    [kept] = entries.all()
    wallet = await v.session.get_one(AssetGroup, kept.group_id)
    workspace = await v.session.get_one(type(v.workspace), restored_id)
    await v.session.refresh(v.user)
    again = await retain(v.session, workspace, v.user, wallet, [entry(role="equity_statement")])
    assert len(again.entries) == 1
    assert await v.session.scalar(
        select(func.count()).select_from(InvestmentObservation).where(InvestmentObservation.workspace_id == restored_id)
    ) == len(before["investment_observations"])

    detail = checked(await v.client.get(f"{PREFIX}/transfers/{copy['id']}", headers=headers))
    reversed_copy = checked(
        await v.client.delete(
            f"{PREFIX}/transfers/{copy['id']}", headers=headers, params={"expected_revision": detail["revision"]}
        )
    )
    assert reversed_copy["status"] == "reversed"


def _without(data: bytes, names: set[str]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(output, "w") as target:
        for name in source.namelist():
            if name.removesuffix(".json") not in names:
                target.writestr(name, source.read(name))
    return output.getvalue()


@pytest.mark.asyncio
async def test_an_older_backup_is_not_restored_over_records_it_cannot_put_back(transfers: SimpleNamespace) -> None:
    v = transfers
    await _seed_every_record(v)
    workspace_id = v.workspace.id
    before = await _dump(v.session, workspace_id)
    await v.session.refresh(v.workspace)
    older = _without(await backup_service.build_backup_zip(v.session, v.workspace), set(investment_backup.MODELS))

    with pytest.raises(HTTPException) as error:
        await _restore(v, older, backup_service.BackupRestoreMode.current_workspace)

    assert error.value.status_code == 400
    assert await _dump(v.session, workspace_id) == before


@pytest.mark.parametrize(
    ("row", "legacy"),
    [
        ({"movement": None, "quantity": "0.123456789012345678"}, None),
        ({"movement": {"lots": []}, "quantity": "1"}, None),
        ({"quantity": "1.234567"}, True),
        ({"quantity": "1.234567", "legacy_quantity_precision": False}, False),
    ],
    ids=["our-eighteen-decimals", "our-movement", "upstream-before-167", "upstream-after-167"],
)
def test_only_an_upstream_archive_without_the_mark_is_legacy(row: dict[str, Any], legacy: bool | None) -> None:
    data = backup_service._prepare_model_data(  # noqa: SLF001 -- the one place an archived row is read
        AssetTransaction,
        {"id": str(uuid.uuid4()), "price": str(UNITS), **row},
        id_maps=backup_service.RestoreIdMaps(by_table={}, flat_entities={}, groupings={}, opaque_references={}),
        target_workspace_id=uuid.uuid4(),
        target_user_id=uuid.uuid4(),
        remap=False,
        owned_reference_ids={},
        workspace_user_ids=set(),
    )

    assert data.get("legacy_quantity_precision") is legacy
    assert data["price"] == UNITS


def test_references_are_rewritten_inside_strings_and_keys() -> None:
    old, new, kept = (str(uuid.uuid4()) for _ in range(3))
    document = {old: [f"{old}:2", f"ledger:{old}", kept, "a" * 64, 1, None]}

    assert investment_backup.rewrite_references(document, {old: new, "a" * 64: "d" * 64}) == {
        new: [f"{new}:2", f"ledger:{new}", kept, "d" * 64, 1, None]
    }
