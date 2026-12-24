"""Recovery review is an evidence overlay; existing movement APIs own quantities."""

import csv
import io
import json
import uuid
from decimal import Decimal, localcontext
from typing import Any, Literal, cast, overload
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.csv_cells import csv_safe
from app.models.asset import Asset
from app.models.investment_evidence import InvestmentLeg, InvestmentObservation
from app.models.owned_transfer import InvestmentMovementApplication, InvestmentOwnedTransfer
from app.models.recovery_evidence import InvestmentRecoveryEntry, InvestmentRecoveryReview
from app.schemas.investment_evidence import EvidenceLegInput, EvidenceObservationInput
from app.schemas.recovery_evidence import (
    AssertionStatus,
    RecoveryApplication,
    RecoveryEntryInput,
    RecoveryEntryRead,
    RecoveryHoldingRead,
    RecoveryPackage,
    RecoveryPreviewRequest,
    RecoveryRetainRequest,
    RecoveryReviewInput,
    RecoveryReviewRead,
    RecoveryReviewsRequest,
    Role,
    State,
)
from app.services import investment_evidence_service as evidence
from app.services import owned_transfer_service as movements

_Draft = tuple[RecoveryEntryInput, EvidenceObservationInput, str, str, InvestmentRecoveryEntry | None]


async def _load(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    lock: bool = False,
) -> dict[str, Any]:
    await evidence.group_scope(session, workspace_id, group_id, lock=lock)
    state = await movements.prepare_replay(session, workspace_id)
    for key, model in (("recovery_entries", InvestmentRecoveryEntry), ("recovery_reviews", InvestmentRecoveryReview)):
        state[key] = {
            row.id: row
            for row in (
                await session.scalars(
                    select(model)
                    .where(
                        model.workspace_id == workspace_id,
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
    state["recovery_revision"] = evidence.content_digest(
        {
            "source": state["revision"],
            "group_id": str(group_id),
            **{
                key: [(str(row.id), row.payload) for row in sorted(state[key].values(), key=lambda row: str(row.id))]
                for key in ("recovery_entries", "recovery_reviews")
            },
        }
    )
    return state


@overload
def _get(state: dict[str, Any], key: Literal["assets"], identifier: UUID) -> Asset: ...
@overload
def _get(state: dict[str, Any], key: Literal["observations"], identifier: UUID) -> InvestmentObservation: ...
@overload
def _get(state: dict[str, Any], key: Literal["recovery_entries"], identifier: UUID) -> InvestmentRecoveryEntry: ...
@overload
def _get(state: dict[str, Any], key: Literal["recovery_reviews"], identifier: UUID) -> InvestmentRecoveryReview: ...
@overload
def _get(state: dict[str, Any], key: Literal["transfers"], identifier: UUID) -> InvestmentOwnedTransfer: ...
def _get(state: dict[str, Any], key: str, identifier: UUID) -> object:
    row = state[key].get(identifier)
    if row is None:
        raise HTTPException(404, "Referenced recovery evidence is unavailable in this workspace")
    return row


def _entry_payload(item: RecoveryEntryInput) -> dict[str, Any]:
    return item.model_dump(mode="json", exclude={"observation", "observation_id"})


def _source(state: dict[str, Any], group_id: uuid.UUID, item: RecoveryEntryInput) -> EvidenceObservationInput:
    row: InvestmentObservation | None = None
    if item.observation_id is not None:
        row = _get(state, "observations", item.observation_id)
        observation = evidence.observation_input(row)
    else:
        observation = cast("EvidenceObservationInput", item.observation)
    part = next((leg for leg in observation.legs if leg.key == item.leg_key), None)
    if part is None:
        raise HTTPException(422, "Source leg is absent from the observation")
    for leg in observation.legs:
        if leg.asset_id:
            asset = _get(state, "assets", leg.asset_id)
            source_group = row.group_id if row is not None else group_id
            if asset.group_id != source_group:
                raise HTTPException(404, "Holding is unavailable in the selected wallet")
            if set(evidence.holding_conflicts(leg, asset)) - {"unverified_holding_identity"}:
                raise HTTPException(422, "Holding identity conflicts with source evidence")
    # A role annotation cannot turn a notice into primary economic activity.
    if item.observation_id is None:
        source_kind = {
            "allowed_claim": "recovery_notice",
            "recovery_notice": "recovery_notice",
            "equity_statement": "balance_snapshot",
            "tax_workpaper": "tax_workpaper",
        }.get(item.role)
        if source_kind:
            observation = observation.model_copy(update={"source_kind": source_kind})
    if item.role == "receiving_receipt" and (
        part.direction != "in" or part.classification not in {"transfer", "unknown", "recovery", "acquisition"}
    ):
        raise HTTPException(422, "A recovery receipt must remain incoming quantity evidence, not a priced acquisition")
    if item.role == "disposition" and part.direction not in {"out", "unknown"}:
        raise HTTPException(422, "Disposition direction conflicts with source evidence")
    return observation


def _identity(
    group_id: uuid.UUID,
    state: dict[str, Any],
    observation: EvidenceObservationInput,
    item: RecoveryEntryInput,
) -> str:
    group = state["groups"][group_id]
    source_key = (
        state["observations"][item.observation_id].identity_key
        if item.observation_id
        else evidence.identity_key(group_id, group.connection_id, observation)
    )
    return evidence.content_digest([source_key, item.leg_key, item.role])


def _application(state: dict[str, Any], row: InvestmentRecoveryEntry, role: Role) -> RecoveryApplication:
    if role != "receiving_receipt":
        return RecoveryApplication(leg_id=row.leg_id, reason_codes=["recovery_evidence_only"])
    app = movements.movement_application(state, row.leg_id)
    reasons = movements.movement_reasons(state, row.leg_id)
    if app:
        qualification = state["qualification"].get(app.id, {})
        reasons = sorted(set(reasons + qualification.get("missing_links", [])))
        return RecoveryApplication(
            leg_id=row.leg_id,
            application_id=app.id,
            status="reversed" if app.reversed_at else "applied",
            reason_codes=reasons,
        )
    if not movements.physical_movement_key(state["legs"][row.leg_id].payload):
        reasons = sorted({*reasons, "offchain_receipt_application_unsupported"})
    return RecoveryApplication(
        leg_id=row.leg_id, status="unsupported" if reasons else "unapplied", reason_codes=reasons
    )


def _current_reviews(state: dict[str, Any]) -> list[InvestmentRecoveryReview]:
    superseded = {row.supersedes_id for row in state["recovery_reviews"].values() if row.supersedes_id}
    return [row for row in state["recovery_reviews"].values() if row.id not in superseded]


def _annotation_facts(
    state: dict[str, Any],
    row: InvestmentRecoveryEntry,
    seen: set[uuid.UUID] | None = None,
) -> dict[str, Any]:
    # Corrections qualify the overlay only; retained source facts remain immutable.
    facts = {key: value for key, value in row.payload.items() if key != "key"}
    current = _current_reviews(state)
    active_ids = {review.id for review in current}
    for field in ("round_key", "round_asset_key"):
        corrections = [
            review
            for review in current
            if review.anchor_entry_id == row.id
            and review.payload["kind"] == "correction"
            and review.payload.get("field") == field
        ]
        if corrections and all(
            review.payload.get("proposed_value") and not _review_blockers(state, review, active_ids, seen)
            for review in corrections
        ):
            values = {review.payload["proposed_value"] for review in corrections}
            if len(values) == 1:
                facts[field] = values.pop()
    return facts


def _receipt_keys(state: dict[str, Any], row: InvestmentRecoveryEntry) -> set[str]:
    # Reuse the shared writer's exact physical identity and reviewed canonical aliases.
    legs = [state["legs"][row.leg_id], *state["application_legs"].get(row.leg_id, [])]
    return {movements.movement_key(state, leg.id) for leg in legs}


def _annotation_reasons(
    state: dict[str, Any],
    row: InvestmentRecoveryEntry,
    seen: set[uuid.UUID] | None = None,
) -> list[str]:
    facts = _annotation_facts(state, row, seen)
    peers = [peer for peer in state["recovery_entries"].values() if peer.entry_key == row.entry_key]
    reasons = []
    if any(_annotation_facts(state, peer, seen) != facts for peer in peers):
        reasons.append("recovery_annotation_conflict")
    if row.payload["role"] == "receiving_receipt":
        keys = _receipt_keys(state, row)
        peers = [
            peer
            for peer in state["recovery_entries"].values()
            if peer.payload["role"] == "receiving_receipt" and keys & _receipt_keys(state, peer)
        ]
        rounds = {
            tuple(
                _annotation_facts(state, peer, seen).get(field)
                for field in ("case_key", "round_key", "round_asset_key")
            )
            for peer in peers
        }
        if len(rounds) > 1:
            reasons.append("receipt_round_conflict")
    return reasons


def _holding_read(
    state: dict[str, Any],
    source_group_id: uuid.UUID | None,
    observation: EvidenceObservationInput,
    leg_key: str,
) -> RecoveryHoldingRead | None:
    leg = next(part for part in observation.legs if part.key == leg_key)
    if leg.asset_id is None:
        return None
    asset = state["assets"].get(leg.asset_id)
    if asset is None or asset.group_id != source_group_id:
        return RecoveryHoldingRead(asset_id=leg.asset_id, reason_codes=["associated_holding_unavailable"])
    reasons = ["stored_quantity_not_inventory_proof", "quantity_observation_date_unknown"]
    conflicts = evidence.holding_conflicts(leg, asset)
    reasons.extend(
        f"holding_identity_conflict:{field}" for field in conflicts if field != "unverified_holding_identity"
    )
    identity = (asset.external_metadata or {}).get("evidence_asset_identity") or {}
    if leg.token_program and identity.get("token_program") and leg.token_program != identity["token_program"]:
        reasons.append("holding_identity_conflict:token_program")
    verified = bool(
        (leg.isin and leg.isin == asset.isin)
        or (
            leg.chain
            and leg.chain == identity.get("chain")
            and leg.token_address
            and leg.token_address == identity.get("token_address")
        )
        or (
            leg.provider_asset_id
            and leg.provider_asset_id == identity.get("provider_asset_id")
            and observation.provider == asset.source
        )
    )
    if not verified or "unverified_holding_identity" in conflicts:
        reasons.append("holding_identity_unverified")
    if asset.is_archived:
        reasons.append("holding_archived")
    if asset.sell_date is not None:
        reasons.append("holding_disposed")
    if asset.units is None:
        reasons.append("holding_quantity_unknown")
    # Asset.units has no quantity observation clock; quote/import dates cannot fill it.
    return RecoveryHoldingRead(
        asset_id=asset.id,
        group_id=asset.group_id,
        name=asset.name,
        asset_symbol=asset.ticker,
        source=asset.source,
        stored_quantity=asset.units,
        reason_codes=reasons,
    )


def _read_entry(
    state: dict[str, Any],
    row: InvestmentRecoveryEntry,
    seen: set[uuid.UUID] | None = None,
) -> RecoveryEntryRead:
    observation = evidence.observation_input(_get(state, "observations", row.observation_id))
    reasons = _annotation_reasons(state, row, seen)
    facts = _annotation_facts(state, row, seen)
    if not state["observations"][row.observation_id].is_current:
        reasons.append("source_unqualified")
    if str(row.observation_id) in state["conflicting_observations"]:
        reasons.append("source_version_conflict")
    if row.payload["role"] in {"recovery_notice", "receiving_receipt"}:
        if not facts.get("round_key"):
            reasons.append("round_identity_missing")
        if not facts.get("round_asset_key"):
            reasons.append("round_asset_identity_missing")
    if row.payload["role"] == "recovery_notice":
        current = _current_reviews(state)
        active_ids = {review.id for review in current}
        receipt_links = [
            review
            for review in current
            if review.anchor_entry_id == row.id
            and review.payload.get("relation_kind") == "notice_receipt"
            and review.payload.get("target_entry_id")
            and review.payload.get("relation_state") == "confirmed"
            and not _review_blockers(state, review, active_ids, seen)
        ]
        if not receipt_links:
            reasons.append("receipt_missing")
    source_group = state["groups"].get(state["observations"][row.observation_id].group_id)
    return RecoveryEntryRead(
        **row.payload,
        id=row.id,
        observation_id=row.observation_id,
        observation=observation,
        source_group_id=source_group.id if source_group else None,
        source_group_name=source_group.name if source_group else None,
        associated_holding=_holding_read(
            state, source_group.id if source_group else None, observation, row.payload["leg_key"]
        ),
        application=_application(state, row, row.payload["role"]),
        reason_codes=reasons,
    )


def _review_blockers(
    state: dict[str, Any],
    review: InvestmentRecoveryReview,
    active_ids: set[uuid.UUID],
    seen: set[uuid.UUID] | None = None,
) -> list[str]:
    seen = set(seen or ())
    if review.id in seen:
        return ["model_dependency_cycle"]
    seen.add(review.id)
    data = RecoveryReviewInput.model_validate(review.payload)
    blockers = list(data.missing_evidence) + [f"conflicting:{field}" for field in data.conflicting_fields]
    if data.relation_state == "confirmed" or data.assertion_status == "supported":
        try:
            _validate_review(state, review.group_id, data.model_copy(update={"supersedes_id": None}), seen)
        except HTTPException as exc:
            # pyrefly: ignore[unnecessary-type-conversion] -- FastAPI's detail can be a dict
            blockers.extend(["current_review_unqualified", str(exc.detail)])
    if data.kind != "allocation":
        if data.kind == "relation" and data.relation_state != "confirmed":
            blockers.append(f"relation_{data.relation_state}")
        elif data.kind != "relation" and data.assertion_status != "supported":
            blockers.append(f"assertion_{data.assertion_status}")
    else:
        if data.assertion_status != "modeled":
            blockers.append(f"assertion_{data.assertion_status}")
        if not data.required_entry_ids or not data.required_review_ids:
            blockers.append("model_required_inputs_and_assumptions_missing")
    required_review_ids = set(data.required_review_ids)
    if data.kind == "allocation":
        # Clients may add dependencies, but cannot omit current controls on inputs.
        # Other allocation outputs are not input assertions and must not self-depend.
        input_ids = {str(identifier) for identifier in [data.entry_id, *data.required_entry_ids]}
        required_review_ids.update(
            row.id
            for row in state["recovery_reviews"].values()
            if row.id in active_ids
            and row.payload["kind"] != "allocation"
            and (str(row.anchor_entry_id) in input_ids or row.payload.get("target_entry_id") in input_ids)
        )
        anchor = state["recovery_entries"][data.entry_id]
        case_entries = [
            row
            for row in state["recovery_entries"].values()
            if row.payload["case_key"] == anchor.payload["case_key"]
            and row.payload["role"] in {"recovery_notice", "receiving_receipt", "equity_statement"}
        ]
        required = [
            state["recovery_entries"][identifier]
            for identifier in data.required_entry_ids
            if identifier in state["recovery_entries"]
        ]
        required_rounds = {
            tuple(_annotation_facts(state, row, seen).get(field) for field in ("round_key", "round_asset_key"))
            for row in required
        }
        for row in case_entries:
            round_identity = tuple(
                _annotation_facts(state, row, seen).get(field) for field in ("round_key", "round_asset_key")
            )
            if not all(round_identity):
                blockers.append("model_round_identity_missing")
            elif round_identity not in required_rounds:
                blockers.append("model_round_input_missing")
        assumptions = [
            state["recovery_reviews"][identifier]
            for identifier in required_review_ids
            if identifier in state["recovery_reviews"]
        ]
        if not any(row.payload.get("assertion_kind") == "accounting_assumption" for row in assumptions):
            blockers.append("controlling_accounting_assumption_missing")
        for row in required:
            leg = state["legs"][row.leg_id].payload
            supported_values = [
                part
                for part in assumptions
                if part.anchor_entry_id == row.id
                and part.payload.get("assertion_kind") == "valuation"
                and part.payload.get("assertion_status") == "supported"
                and part.payload.get("value") is not None
                and part.payload.get("currency")
            ]
            if (
                row.payload["role"] in {"recovery_notice", "receiving_receipt", "equity_statement"}
                and not supported_values
            ):
                if leg.get("valuation_amount") is None:
                    blockers.append("valuation_missing")
                if not leg.get("valuation_currency"):
                    blockers.append("valuation_currency_missing")
    if data.kind == "assertion" and data.assertion_kind in {"valuation", "reported_cost", "provisional_allocation"}:
        if data.value is None:
            blockers.append("valuation_missing")
        if not data.currency:
            blockers.append("valuation_currency_missing")
    if data.assertion_kind == "filing_assertion":
        blockers.append("filed_record_unverified")
    for identifier in data.supporting_observation_ids:
        observation = state["observations"].get(identifier)
        if observation is None or not observation.is_current:
            blockers.append("supporting_source_unqualified")
    for identifier in data.required_entry_ids:
        row = state["recovery_entries"].get(identifier)
        if row is None:
            blockers.append("required_entry_missing")
            continue
        item = _read_entry(state, row, seen)
        blockers.extend(item.missing_evidence + item.reason_codes)
        if item.reported_state != "confirmed":
            blockers.append("required_entry_unresolved")
        if item.role == "tax_workpaper":
            blockers.append("workpaper_is_modeled")
    for identifier in required_review_ids:
        required = state["recovery_reviews"].get(identifier)
        if required is None or identifier not in active_ids:
            blockers.append("required_review_missing_or_superseded")
        else:
            blockers.extend(_review_blockers(state, required, active_ids, seen))
    return sorted(set(blockers))


def _project(
    state: dict[str, Any],
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    case_key: str | None = None,
    round_key: str | None = None,
    role: Role | None = None,
    relation_state: State | AssertionStatus | None = None,
    q: str | None = None,
) -> RecoveryPackage:
    all_entries = {row.id: _read_entry(state, row) for row in state["recovery_entries"].values()}
    superseded = {row.supersedes_id for row in state["recovery_reviews"].values() if row.supersedes_id}
    active_ids = set(state["recovery_reviews"]) - superseded
    selected = set()
    for identifier, item in all_entries.items():
        if state["recovery_entries"][identifier].group_id != group_id:
            continue
        if (
            (case_key is not None and item.case_key != case_key)
            or (round_key is not None and item.round_key != round_key)
            or (role is not None and item.role != role)
        ):
            continue
        related_reviews = [
            row
            for row in state["recovery_reviews"].values()
            if row.id in active_ids
            and (row.anchor_entry_id == identifier or row.payload.get("target_entry_id") == str(identifier))
        ]
        statuses = {item.reported_state}
        for row in related_reviews:
            statuses.update({row.payload.get("relation_state"), row.payload.get("assertion_status")})
        if item.missing_evidence or any("missing" in reason or "unresolved" in reason for reason in item.reason_codes):
            statuses.add("missing")
        if any("conflict" in reason for reason in item.reason_codes):
            statuses.add("conflict")
        if relation_state is not None and relation_state not in statuses:
            continue
        if q and q.casefold() not in json.dumps(item.model_dump(mode="json"), ensure_ascii=False).casefold():
            continue
        selected.add(identifier)
    # Include the reviewed relation/dependency closure, never unrelated wallet records.
    included, review_ids = set(selected), set()
    changed = True
    while changed:
        before = len(included), len(review_ids)
        for row in state["recovery_reviews"].values():
            data = row.payload
            if (
                row.anchor_entry_id in included
                or row.id in review_ids
                or data.get("target_entry_id") in {str(identifier) for identifier in included}
            ):
                review_ids.add(row.id)
                included.add(row.anchor_entry_id)
                included.update(uuid.UUID(identifier) for identifier in data.get("required_entry_ids", []))
                if data.get("target_entry_id"):
                    included.add(uuid.UUID(data["target_entry_id"]))
                review_ids.update(uuid.UUID(identifier) for identifier in data.get("required_review_ids", []))
                if row.supersedes_id:
                    review_ids.add(row.supersedes_id)
        changed = before != (len(included), len(review_ids))
    entries = [item for identifier, item in all_entries.items() if identifier in included]
    for item in entries:
        if item.id not in selected:
            item.reason_codes.append("related_context")
    reviews = []
    for row in state["recovery_reviews"].values():
        if row.id not in review_ids:
            continue
        blockers = _review_blockers(state, row, active_ids)
        reviews.append(
            RecoveryReviewRead(
                **row.payload,
                id=row.id,
                created_at=row.created_at,
                created_by=row.created_by,
                is_current=row.id in active_ids,
                blockers=blockers,
                ready_for_review=not blockers and row.id in active_ids,
            )
        )
    selected_entries = [all_entries[identifier] for identifier in selected]
    rounds = {(item.case_key, item.round_key) for item in selected_entries if item.round_key}
    assets = {
        (item.case_key, item.round_key, item.round_asset_key)
        for item in selected_entries
        if item.round_key and item.round_asset_key
    }
    entries.sort(key=lambda item: (item.case_key, item.round_key or "", item.key, str(item.id)))
    reviews.sort(key=lambda item: (str(item.created_at), str(item.id)))
    return RecoveryPackage(
        workspace_id=workspace_id,
        group_id=group_id,
        revision=state["recovery_revision"],
        entries=entries,
        reviews=reviews,
        round_count=len(rounds),
        asset_record_count=len(assets),
        missing_evidence=sorted(
            {
                reason
                for item in entries
                for reason in item.missing_evidence + item.reason_codes
                if reason != "related_context"
            }
            | {reason for item in reviews if item.is_current for reason in item.missing_evidence + item.blockers}
        ),
        allocation_blockers=sorted(
            {reason for item in reviews if item.kind == "allocation" and item.is_current for reason in item.blockers}
        ),
        coverage=[
            "evidence_review_only",
            "history_completeness_unverified",
            "offchain_receipt_application_unsupported",
        ],
    )


async def list_recovery(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    case_key: str | None = None,
    round_key: str | None = None,
    role: Role | None = None,
    relation_state: State | AssertionStatus | None = None,
    q: str | None = None,
) -> RecoveryPackage:
    return _project(
        await _load(session, workspace_id, group_id),
        workspace_id,
        group_id,
        case_key=case_key,
        round_key=round_key,
        role=role,
        relation_state=relation_state,
        q=q,
    )


def _drafts(
    state: dict[str, Any],
    group_id: uuid.UUID,
    entries: list[RecoveryEntryInput],
) -> list[_Draft]:
    if len({item.key for item in entries}) != len(entries):
        raise HTTPException(422, "Recovery entry keys must be unique within a request")
    drafts: list[_Draft] = []
    for item in entries:
        observation = _source(state, group_id, item)
        identity = _identity(group_id, state, observation, item)
        facts = {key: value for key, value in _entry_payload(item).items() if key != "key"}
        fingerprint = evidence.content_digest([evidence.observation_fingerprint(observation), facts])
        if any(
            row.group_id == group_id
            and row.payload["key"] == item.key
            and (row.entry_key != identity or row.fingerprint != fingerprint)
            for row in state["recovery_entries"].values()
        ):
            raise HTTPException(409, "Entry key already identifies different evidence; record a separate correction")
        old: InvestmentRecoveryEntry | None = next(
            (
                row
                for row in state["recovery_entries"].values()
                if row.group_id == group_id and row.entry_key == identity and row.fingerprint == fingerprint
            ),
            None,
        )
        if not any(
            prior_identity == identity and prior_fingerprint == fingerprint
            for _, _, prior_identity, prior_fingerprint, _ in drafts
        ):
            drafts.append((item, observation, identity, fingerprint, old))
    return drafts


async def preview_recovery(
    session: AsyncSession, workspace_id: uuid.UUID, data: RecoveryPreviewRequest
) -> RecoveryPackage:
    state = await _load(session, workspace_id, data.group_id)
    package = _project(state, workspace_id, data.group_id)
    for item, observation, _, _, old in _drafts(state, data.group_id, data.entries):
        if old:
            continue
        package.entries.append(
            RecoveryEntryRead(
                **_entry_payload(item),
                observation=observation,
                observation_id=item.observation_id,
                source_group_id=state["observations"][item.observation_id].group_id
                if item.observation_id
                else data.group_id,
                source_group_name=state["groups"][state["observations"][item.observation_id].group_id].name
                if item.observation_id and state["observations"][item.observation_id].group_id in state["groups"]
                else state["groups"][data.group_id].name,
                associated_holding=_holding_read(
                    state,
                    state["observations"][item.observation_id].group_id if item.observation_id else data.group_id,
                    observation,
                    item.leg_key,
                ),
                application=RecoveryApplication(reason_codes=["retain_before_movement_review"]),
            )
        )
    package.round_count = len({(row.case_key, row.round_key) for row in package.entries if row.round_key})
    package.asset_record_count = len(
        {(row.case_key, row.round_key, row.round_asset_key) for row in package.entries if row.round_asset_key}
    )
    return package


async def retain_recovery(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, data: RecoveryRetainRequest
) -> RecoveryPackage:
    try:
        state = await _load(session, workspace_id, data.group_id, lock=True)
        drafts = _drafts(state, data.group_id, data.entries)
        if any(old is None for *_, old in drafts) and data.expected_revision != state["recovery_revision"]:
            raise HTTPException(409, "Recovery evidence changed; refresh the preview")
        group = state["groups"][data.group_id]
        for item, observation, identity, fingerprint, old in drafts:
            if old:
                continue
            if item.observation_id:
                source = state["observations"][item.observation_id]
            else:
                retained, _ = await evidence.retain_observations(
                    session, workspace_id, data.group_id, group.connection_id, [observation]
                )
                source = retained[observation.reference]
            leg = cast(
                "InvestmentLeg",
                await session.scalar(
                    select(InvestmentLeg).where(
                        InvestmentLeg.observation_id == source.id, InvestmentLeg.source_leg_key == item.leg_key
                    )
                ),
            )
            session.add(
                InvestmentRecoveryEntry(
                    workspace_id=workspace_id,
                    group_id=data.group_id,
                    observation_id=source.id,
                    leg_id=leg.id,
                    entry_key=identity,
                    fingerprint=fingerprint,
                    payload=_entry_payload(item),
                    created_by=user_id,
                )
            )
        await session.commit()
        return await list_recovery(session, workspace_id, data.group_id)
    except Exception:
        await session.rollback()
        raise


def _documentary_identity(state: dict[str, Any], row: InvestmentRecoveryEntry) -> tuple[EvidenceLegInput, str]:
    observation = state["observations"][row.observation_id]
    leg = EvidenceLegInput.model_validate(state["legs"][row.leg_id].payload)
    provider = observation.payload["provider"]
    if leg.asset_id:
        asset = _get(state, "assets", leg.asset_id)
        if asset.group_id != observation.group_id or asset.is_archived or asset.sell_date is not None:
            raise HTTPException(422, "Associated holding is no longer available in the source wallet")
        if set(evidence.holding_conflicts(leg, asset)) - {"unverified_holding_identity"}:
            raise HTTPException(422, "Holding identity conflicts with source evidence")
        # Only reviewed holding identity may fill missing source identity; a selected ID/ticker is not proof.
        identity = (asset.external_metadata or {}).get("evidence_asset_identity") or {}
        if leg.token_program and identity.get("token_program") and leg.token_program != identity["token_program"]:
            raise HTTPException(422, "Holding token program conflicts with source evidence")
        # The retained identity has no issuing-provider namespace; do not borrow its provider ID.
        leg = leg.model_copy(
            update={
                field: getattr(leg, field) or value
                for field, value in {
                    "isin": asset.isin,
                    "chain": identity.get("chain"),
                    "token_address": identity.get("token_address"),
                    "token_program": identity.get("token_program"),
                }.items()
            }
        )
    return leg, provider


def _validate_review(
    state: dict[str, Any],
    group_id: uuid.UUID,
    data: RecoveryReviewInput,
    seen: set[uuid.UUID] | None = None,
) -> None:
    if data.assertion_kind == "filing_assertion" and data.assertion_status == "supported":
        raise HTTPException(422, "filed_record_unverified: recovery evidence cannot verify a filing assertion")
    entry = _get(state, "recovery_entries", data.entry_id)
    if entry.group_id != group_id:
        raise HTTPException(404, "Review anchor is unavailable in the selected wallet")
    target = _get(state, "recovery_entries", data.target_entry_id) if data.target_entry_id else None
    if target and (target.id == entry.id or target.payload["case_key"] != entry.payload["case_key"]):
        raise HTTPException(422, "Relationship target must be a distinct entry in the same recovery case")
    supporting = [_get(state, "observations", identifier) for identifier in data.supporting_observation_ids]
    if data.relation_state == "confirmed" or data.assertion_status == "supported":
        sources = supporting + (
            [state["observations"][row.observation_id] for row in (entry, target) if row]
            if data.relation_state == "confirmed"
            else []
        )
        if any(not source.is_current or str(source.id) in state["conflicting_observations"] for source in sources):
            raise HTTPException(422, "Conflicting or superseded source evidence cannot support this review")
        if data.relation_state == "confirmed" and any(
            row.payload["reported_state"] in {"conflict", "missing"} for row in (entry, target) if row
        ):
            raise HTTPException(422, "The related source facts remain missing or disputed")
        if data.relation_state == "confirmed":
            reasons = {reason for row in (entry, target) if row for reason in _annotation_reasons(state, row, seen)}
            reasons.update(
                reason for row in (entry, target) if row for reason in row.payload.get("missing_evidence", [])
            )
            if reasons:
                raise HTTPException(422, "Related recovery evidence is unresolved: " + ", ".join(sorted(reasons)))
    for identifier in data.required_entry_ids:
        _get(state, "recovery_entries", identifier)
    for identifier in data.required_review_ids:
        _get(state, "recovery_reviews", identifier)
    if data.supersedes_id:
        old = _get(state, "recovery_reviews", data.supersedes_id)
        if (
            old.anchor_entry_id != entry.id
            or old.payload["kind"] != data.kind
            or old.payload.get("field") != data.field
            or old.payload.get("assertion_kind") != data.assertion_kind
            or old.payload.get("relation_kind") != data.relation_kind
        ):
            raise HTTPException(422, "A correction/review can supersede only the same logical assertion")
        if any(row.supersedes_id == old.id for row in state["recovery_reviews"].values()):
            raise HTTPException(409, "This review has already been superseded")
    source_application: InvestmentMovementApplication | None = None
    if data.owned_transfer_id:
        transfer = _get(state, "transfers", data.owned_transfer_id)
        qualified = movements.transfer_read(state, transfer)
        if qualified.status != "confirmed":
            raise HTTPException(422, "Referenced owned transfer is not currently qualified")
        if target:
            source_application = cast(
                "InvestmentMovementApplication", state["applications"][transfer.out_application_id]
            )
            destination_application = state["applications"][transfer.in_application_id]
            if (
                state["observations"][entry.observation_id].group_id
                != state["assets"][source_application.asset_id].group_id
                or state["observations"][target.observation_id].group_id
                != state["assets"][destination_application.asset_id].group_id
            ):
                raise HTTPException(422, "Owned transfer endpoints do not establish this account chain")
            for candidate, asset_id in (
                (entry, source_application.asset_id),
                (target, destination_application.asset_id),
            ):
                part = EvidenceLegInput.model_validate(state["legs"][candidate.leg_id].payload)
                if (part.asset_id and part.asset_id != asset_id) or evidence.holding_conflicts(
                    part, state["assets"][asset_id]
                ):
                    raise HTTPException(422, "Owned transfer asset does not support this relationship")
    if data.kind != "relation" or target is None:
        return
    allowed = {
        "claim_notice": ({"allowed_claim", "platform_ledger"}, {"recovery_notice"}),
        "notice_receipt": ({"recovery_notice"}, {"receiving_receipt"}),
        "receipt_disposition": ({"receiving_receipt"}, {"disposition"}),
        "disposition_proceeds": ({"disposition"}, {"cash_proceeds"}),
        "candidate_acquisition": ({"tax_workpaper"}, {"platform_ledger", "receiving_receipt", "disposition"}),
        "owned_transfer_reference": (
            {"receiving_receipt", "platform_ledger"},
            {"receiving_receipt", "platform_ledger", "disposition"},
        ),
        "documentary_equity_distribution": ({"allowed_claim", "recovery_notice"}, {"equity_statement"}),
        "documentary_receipt_disposition": ({"receiving_receipt", "equity_statement"}, {"disposition"}),
    }
    left, right = allowed[cast("str", data.relation_kind)]
    if entry.payload["role"] not in left or target.payload["role"] not in right:
        raise HTTPException(422, "Source roles do not support this relationship kind")
    if data.relation_state != "confirmed":
        return
    if data.missing_evidence or data.conflicting_fields or not data.supporting_observation_ids:
        raise HTTPException(422, "Resolve conflicts and provide supporting evidence before confirming a relation")
    if data.relation_kind in {"documentary_equity_distribution", "documentary_receipt_disposition"}:
        if not data.account_mapping_evidence or not data.timing_evidence:
            raise HTTPException(422, "Source account and timing compatibility require documented review")
        if any(
            not (
                state["observations"][row.observation_id].payload.get("event_date")
                or state["observations"][row.observation_id].payload.get("event_at")
            )
            for row in (entry, target)
        ):
            raise HTTPException(422, "Source date/qualification is unresolved")
        a, a_provider = _documentary_identity(state, entry)
        b, b_provider = _documentary_identity(state, target)
        if data.relation_kind == "documentary_equity_distribution":
            if not (b.isin or b.provider_asset_id):
                raise HTTPException(422, "Documentary equity association requires supported security identity")
            left, right = _annotation_facts(state, entry, seen), _annotation_facts(state, target, seen)
            if not right.get("round_key") or not right.get("round_asset_key"):
                raise HTTPException(422, "Equity distribution requires an explicit round and round asset")
            if entry.payload["role"] == "recovery_notice" and any(
                left.get(field) != right.get(field) for field in ("round_key", "round_asset_key")
            ):
                raise HTTPException(422, "Notice and equity statement require the same explicit round and round asset")
        else:
            strong_match = bool(
                (a.isin and a.isin == b.isin)
                or (a.chain and a.chain == b.chain and a.token_address and a.token_address == b.token_address)
                or (a.provider_asset_id and a.provider_asset_id == b.provider_asset_id and a_provider == b_provider)
            )
            identity_conflict = any(
                getattr(a, field) and getattr(b, field) and getattr(a, field) != getattr(b, field)
                for field in ("isin", "chain", "token_address", "token_program")
            )
            if (
                a_provider == b_provider
                and a.provider_asset_id
                and b.provider_asset_id
                and a.provider_asset_id != b.provider_asset_id
            ):
                identity_conflict = True
            if not strong_match or identity_conflict:
                raise HTTPException(
                    422,
                    "Documentary disposition requires compatible supported asset identities; ticker or "
                    "holding selection alone is insufficient",
                )
            if a.quantity is None or b.quantity is None or data.documentary_quantity is None:
                raise HTTPException(
                    422, "Documentary association requires both source quantities and an exact documented quantity"
                )
            if not Decimal(0) < data.documentary_quantity <= min(a.quantity, b.quantity):
                raise HTTPException(
                    422, "Documented quantity must be positive and no greater than either source quantity"
                )
        # Confirmation certifies this documented association only; financial lineage below remains independent.
        return
    if data.relation_kind == "candidate_acquisition":
        raise HTTPException(422, "An acquisition correspondence remains a candidate pending provenance review")
    if data.relation_kind == "owned_transfer_reference" and not data.owned_transfer_id:
        raise HTTPException(422, "Use an existing confirmed owned transfer")
    if (
        state["observations"][entry.observation_id].group_id != state["observations"][target.observation_id].group_id
        and data.relation_kind in {"receipt_disposition", "owned_transfer_reference"}
        and not data.owned_transfer_id
    ):
        raise HTTPException(422, "A cross-account disposition requires a supported owned-transfer link")
    if data.relation_kind in {"receipt_disposition", "owned_transfer_reference"}:
        receipt = movements.movement_application(state, entry.leg_id)
        if (
            receipt is None
            or receipt.reversed_at
            or state["qualification"].get(receipt.id, {}).get("settlement_complete") is not True
        ):
            raise HTTPException(422, "Receipt lineage is not currently supported; retain a candidate")
        if source_application is not None:
            selected = source_application.payload.get("selected_lots", [])
            if not selected or any(lot.get("source_leg_id") != str(receipt.leg_id) for lot in selected):
                raise HTTPException(422, "Owned transfer selected lots do not establish this receipt lineage")
        if data.relation_kind == "receipt_disposition":
            sales = [
                state["transactions"][part.asset_transaction_id]
                for part in state["application_legs"].get(target.leg_id, [])
                if part.asset_transaction_id in state["transactions"]
                and state["transactions"][part.asset_transaction_id].kind == "sell"
            ]
            if len(sales) != 1:
                raise HTTPException(422, "Disposition has no unique canonical sale; retain a candidate")
            sale = sales[0]
            replay = movements.replay_holding(state, sale.asset_id)
            consumed: list[Any] = next(
                (sale_row["lots"] for sale_row in replay["sales"] if sale_row["transaction_id"] == str(sale.id)), []
            )
            if (
                not replay["settlement_complete"]
                or not consumed
                or any(
                    lot.get("source_leg_id") != str(receipt.leg_id)
                    or (data.owned_transfer_id and str(data.owned_transfer_id) not in lot.get("lineage", []))
                    for lot in consumed
                )
            ):
                raise HTTPException(422, "Recorded sale lots do not establish this recovery chain; retain a candidate")
    if data.relation_kind in {"notice_receipt", "receipt_disposition"}:
        a = EvidenceLegInput.model_validate(state["legs"][entry.leg_id].payload)
        b = EvidenceLegInput.model_validate(state["legs"][target.leg_id].payload)
        if not evidence.same_asset(a, b):
            raise HTTPException(422, "Related asset identities conflict")
        if a.quantity is None or b.quantity is None:
            raise HTTPException(422, "Related quantities remain unknown")
        with localcontext(prec=512):
            matches = a.quantity + (data.quantity_adjustment or Decimal(0)) == b.quantity
        if not matches:
            raise HTTPException(422, "Quantity difference needs an exact documented adjustment")
        if not data.account_mapping_evidence or not data.timing_evidence:
            raise HTTPException(422, "Source account and timing compatibility require documented review")
        for source in (state["observations"][entry.observation_id], state["observations"][target.observation_id]):
            if not source.is_current or not (source.payload.get("event_date") or source.payload.get("event_at")):
                raise HTTPException(422, "Source date/qualification is unresolved")
        if data.relation_kind == "notice_receipt":
            left, right = _annotation_facts(state, entry, seen), _annotation_facts(state, target, seen)
            if left.get("round_key") != right.get("round_key") or not left.get("round_key"):
                raise HTTPException(422, "Notice and receipt require the same explicit round")
            if left.get("round_asset_key") != right.get("round_asset_key") or not left.get("round_asset_key"):
                raise HTTPException(422, "Notice and receipt require the same explicit round asset")
            if state["observations"][target.observation_id].payload.get("settlement_status") != "settled":
                raise HTTPException(422, "Receipt settlement remains unresolved")


async def review_recovery(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, data: RecoveryReviewsRequest
) -> RecoveryPackage:
    try:
        state = await _load(session, workspace_id, data.group_id, lock=True)
        if len({item.key for item in data.reviews}) != len(data.reviews):
            raise HTTPException(422, "Review keys must be distinct")
        pending: list[tuple[RecoveryReviewInput, dict[str, Any], str]] = []
        for item in data.reviews:
            payload = item.model_dump(mode="json")
            fingerprint = evidence.content_digest(payload)
            prior = next(
                (
                    row
                    for row in state["recovery_reviews"].values()
                    if row.group_id == data.group_id and row.review_key == item.key and row.fingerprint == fingerprint
                ),
                None,
            )
            if prior is None:
                if any(
                    row.group_id == data.group_id and row.review_key == item.key
                    for row in state["recovery_reviews"].values()
                ):
                    raise HTTPException(
                        409, "Review key already identifies different evidence; append a new review with supersedes_id"
                    )
                pending.append((item, payload, fingerprint))
        if pending and data.expected_revision != state["recovery_revision"]:
            raise HTTPException(409, "Recovery evidence changed; refresh the review")
        for item, payload, fingerprint in pending:
            _validate_review(state, data.group_id, item)
            row = InvestmentRecoveryReview(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                group_id=data.group_id,
                anchor_entry_id=item.entry_id,
                supersedes_id=item.supersedes_id,
                review_key=item.key,
                fingerprint=fingerprint,
                payload=payload,
                created_by=user_id,
            )
            session.add(row)
            state["recovery_reviews"][row.id] = row
        await session.commit()
        return await list_recovery(session, workspace_id, data.group_id)
    except Exception:
        await session.rollback()
        raise


def export_recovery(package: RecoveryPackage, file_format: Literal["json", "csv"], filters: dict[str, Any]) -> str:
    payload: dict[str, Any] = {"schema_version": 1, "filters": filters, "package": package.model_dump(mode="json")}
    if file_format == "json":
        return json.dumps(payload, ensure_ascii=False, indent=2)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["record_type", "id", "case_key", "round_key", "role", "state", "payload_json"])
    metadata = {key: value for key, value in payload["package"].items() if key not in {"entries", "reviews"}}
    writer.writerow(["metadata", "", "", "", "", "", json.dumps({"schema_version": 1, "filters": filters, **metadata})])
    for kind, records in (("entry", payload["package"]["entries"]), ("review", payload["package"]["reviews"])):
        for row in records:
            # JSON is the lossless transport; readable columns never execute as spreadsheet formulas.
            cells = [
                kind,
                row["id"],
                row.get("case_key", ""),
                row.get("round_key") or "",
                row.get("role", row.get("kind")),
                row.get("reported_state", row.get("relation_state") or row.get("assertion_status")),
            ]
            writer.writerow([csv_safe(value) for value in cells] + [json.dumps(row, ensure_ascii=False)])
    return output.getvalue()
