"""Workspace-authorized, durable history evidence; never applies financial rows."""

import copy
import hashlib
import json
import uuid
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any, cast

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.asset_group import AssetGroup
from app.models.bank_connection import BankConnection
from app.models.investment_evidence import InvestmentHistoryCollection, InvestmentObservation
from app.models.workspace import Workspace
from app.providers.onchain import (
    ACCOUNT_EXTERNAL_ID,
    CHAINS,
    WatchedAddress,
    address_is_valid,
    normalize_address,
    parse_addresses,
    rpc_url,
)
from app.schemas.investment_evidence import EvidenceLegInput, EvidenceObservationInput
from app.schemas.onchain_history import HistoryRead, HistoryRequest, HistorySummary
from app.services import investment_evidence_service as crosswalk
from app.services.onchain_trace import resolve_chain

MAX_COLLECTION_BYTES = 32 * 1024 * 1024
MAX_WORKSPACE_BYTES = 128 * 1024 * 1024
MAX_COLLECTIONS = 100


def history_source_identity(chain: str) -> str:
    if chain == "solana":
        return "solana-rpc:" + hashlib.sha256(rpc_url(resolve_chain(chain)).encode()).hexdigest()
    if chain == "bitcoin":
        from app.providers.bitcoin_history import bitcoin_source_identity

        return bitcoin_source_identity()
    from app.providers.evm_history import evm_source_identity

    return evm_source_identity(chain)


async def collect_archive(
    chain: str,
    address: str,
    *,
    start_block: int | None = None,
    end_block: int | None = None,
    **kwargs: object,
) -> dict[str, Any]:
    """Dispatch to producer-owned decoders with one unchanged archive boundary."""
    if chain == "solana":
        from app.providers.solana_history import collect_solana_history

        return await collect_solana_history(address, **cast("dict[str, Any]", kwargs))
    if chain == "bitcoin":
        from app.providers.bitcoin_history import collect_bitcoin_history

        return await collect_bitcoin_history(address, **cast("dict[str, Any]", kwargs))
    from app.providers.evm_history import collect_evm_history

    return await collect_evm_history(
        address,
        chain=chain,
        start_block=start_block or 0,
        end_block=end_block,
        **cast("dict[str, Any]", kwargs),
    )


def history_error(status: int, code: str, message: str, reason: str | None = None) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message, "reason": reason})


def json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _asset_key(asset: dict[str, Any]) -> tuple[Any, bool, Any, Any]:
    return (
        asset.get("chain"),
        bool(asset.get("native")),
        asset.get("mint") or asset.get("contract"),
        asset.get("token_program"),
    )


def parse_instant(value: float | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC)
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def db_time(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.utcoffset() is None else value.astimezone(UTC)


def current_versions(archive: dict[str, Any]) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    for transaction in archive.get("transactions", {}).values():
        current = next(
            (v for v in transaction.get("versions", []) if v["version_id"] == transaction.get("canonical_version")),
            None,
        )
        if current is not None:
            yield transaction, current


def project_observations(archive: dict[str, Any], collection_id: str | uuid.UUID) -> list[EvidenceObservationInput]:
    """Lossless segments keep the existing 100-leg import boundary intact."""
    owner = archive["owner"]
    chain = archive.get("chain", "solana")
    result = []
    for transaction, version in current_versions(archive):
        legs = []
        bounded_quantities = set()
        for leg in version.get("legs", []):
            if leg.get("non_additive"):
                continue
            source_owned = leg.get("source_owner") == owner or leg.get("source") == owner
            destination_owned = leg.get("destination_owner") == owner or leg.get("destination") == owner
            roles = {"network_fee", "fee", "token_fee", "token_transfer_fee", "withheld_fee"}
            if source_owned == destination_owned and leg.get("role") not in roles:
                continue  # Internal account rearrangement is retained in the archive, not an owned quantity change.
            asset = leg["asset"]
            native = bool(asset.get("native"))
            quantity = None if leg.get("interpretation") == "unresolved" else leg.get("quantity")
            try:
                EvidenceLegInput.exact_decimal(quantity)
            except ValueError:
                # The producer archive supports all u8 token decimals; the
                # financial crosswalk deliberately has a narrower range.
                quantity = None
                bounded_quantities.add(leg["key"])
            legs.append(
                EvidenceLegInput(
                    key=leg["key"],
                    chain=asset["chain"],
                    token_address="native" if native else asset.get("mint") or asset.get("contract"),
                    provider_asset_id=":".join(str(part or "") for part in _asset_key(asset)),
                    asset_symbol=CHAINS[chain].symbol if native and chain in CHAINS else None,
                    direction="out" if source_owned else "in" if destination_owned else "unknown",
                    quantity=quantity,
                    classification="unknown"
                    if leg.get("interpretation") == "unresolved"
                    else "fee"
                    if leg.get("role") in roles
                    else "transfer",
                    transaction_ref=transaction["signature"],
                    leg_ref=leg["key"],
                    token_program=asset.get("token_program"),
                    source_address=leg.get("source"),
                    destination_address=leg.get("destination"),
                    source_owner=leg.get("source_owner"),
                    destination_owner=leg.get("destination_owner"),
                    raw_units=leg.get("raw_units"),
                    decimals=leg.get("decimals"),
                    quantity_role=(
                        "network_fee"
                        if leg.get("role") == "network_fee"
                        else "token_transfer_fee"
                        if leg.get("role") in roles
                        else "principal"
                        if leg.get("role") == "principal"
                        else "unknown"
                    ),
                    fee_payer=leg.get("source") if leg.get("role") in roles else None,
                    fee_semantics="separate"
                    if any(part.get("role") == "network_fee" for part in version.get("legs", []))
                    else "unknown",
                    derivation={
                        key: str(value) for key, value in leg.get("derivation", {}).items() if value is not None
                    },
                )
            )
        for offset in range(0, len(legs), 100):
            segment = offset // 100
            source_id = f"{transaction['signature']}:{segment}"
            when = parse_instant(version.get("block_time"))
            settled = (
                version.get("settlement") == "settled"
                and version.get("in_requested_window") is True
                and all(
                    leg.get("settlement", "settled") == "settled"
                    for leg in version.get("legs", [])
                    if not leg.get("non_additive")
                )
            )
            result.append(
                EvidenceObservationInput(
                    reference=f"{collection_id}:{source_id}:{version['version_id']}",
                    source="onchain_history",
                    provider="onchain",
                    source_account_id=f"{chain}:{owner}",
                    account_external_id=ACCOUNT_EXTERNAL_ID,
                    source_local_id=source_id,
                    source_locator=f"onchain/history/{collection_id}/payloads/{version['payload_digest']}",
                    observed_at=parse_instant(
                        archive.get("payloads", {}).get(version["payload_digest"], {}).get("retrieved_at")
                    ),
                    event_time_raw=str(version.get("block_time")) if when else None,
                    event_at=when,
                    event_date=when.date() if when else None,
                    timezone="UTC" if when else None,
                    time_precision="second" if when else "unknown",
                    provider_status=version.get("execution"),
                    network_status=version.get("confirmation_status"),
                    settlement_status="settled"
                    if settled
                    else "pending"
                    if version.get("settlement") == "provisional"
                    else "unknown",
                    order_ref=f"{chain}:{transaction['signature']}",
                    coverage=["historical_inventory_unresolved", "basis_unknown", "funding_unknown"],
                    reason_codes=(
                        (["requested_window_unresolved"] if version.get("in_requested_window") is not True else [])
                        + (
                            ["crosswalk_quantity_out_of_range"]
                            if any(leg.key in bounded_quantities for leg in legs[offset : offset + 100])
                            else []
                        )
                    ),
                    legs=legs[offset : offset + 100],
                )
            )
    return result


def reconcile_history(archive: dict[str, Any]) -> list[dict[str, Any]]:
    """Exact quantities at observed transaction boundaries, separately qualified UTC scope."""
    rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    versions = list(current_versions(archive))
    for transaction, version in versions:
        if version.get("in_requested_window") is False:
            continue
        for observation in version.get("observations", []):
            asset = observation.get("asset")
            account = observation.get("account")
            if not asset or not account or observation.get("owner") != archive["owner"]:
                continue
            key = (account, _asset_key(asset))
            samples: list[tuple[dict[str, Any], dict[str, Any], str]] = []
            changes: list[Decimal] = []
            row = rows.setdefault(key, {"account": account, "asset": asset, "samples": samples, "changes": changes})
            row["samples"].append((version, observation, transaction["signature"]))
    for row in rows.values():
        account, identity = row["account"], _asset_key(row["asset"])
        samples = sorted(
            row.pop("samples"),
            key=lambda sample: (sample[0].get("slot") if sample[0].get("slot") is not None else -1, sample[2]),
        )
        first, last = samples[0], samples[-1]
        first_slot, last_slot = first[0].get("slot"), last[0].get("slot")
        scope_gaps = set()
        scoped_slots = []
        interpretation_gaps = set()
        for transaction, version in versions:
            if version.get("in_requested_window") is False:
                continue
            observations = [
                item
                for item in version.get("observations", [])
                if item.get("account") == account and _asset_key(item.get("asset", {})) == identity
            ]
            legs = [
                leg
                for leg in version.get("legs", [])
                if _asset_key(leg["asset"]) == identity
                and account in (leg.get("source"), leg.get("destination"))
                and not leg.get("non_additive")
            ]
            if not observations and not legs:
                continue
            slot = version.get("slot")
            if first_slot is not None and last_slot is not None and slot is not None:
                if not first_slot <= slot <= last_slot:
                    continue
                scoped_slots.append(slot)
            else:
                # Unknown placement cannot prove an account-affecting record
                # lies outside the before/after transaction snapshots.
                scope_gaps.add("snapshot_scope_unresolved")
            interpretation_gaps.update(version.get("gaps", []))
            if not observations:
                scope_gaps.add("account_observation_unavailable")
                continue
            if len(observations) != 1 or observations[0].get("owner") != archive["owner"]:
                scope_gaps.add("ownership_scope_unresolved")
                continue
            if observations[0].get("pre_quantity") is None or observations[0].get("post_quantity") is None:
                scope_gaps.add("account_observation_unavailable")
            if version.get("settlement") != "settled":
                scope_gaps.add("provisional_observations")
                continue
            if version.get("in_requested_window") is not True:
                scope_gaps.add("requested_window_unresolved")
                continue
            for leg in legs:
                if any(
                    leg.get(endpoint) == account and leg.get(f"{endpoint}_owner") != archive["owner"]
                    for endpoint in ("source", "destination")
                ):
                    scope_gaps.add("ownership_scope_unresolved")
                    continue
                quantity = leg.get("quantity")
                if (
                    quantity is None
                    or leg.get("interpretation") == "unresolved"
                    or leg.get("settlement", "settled") != "settled"
                ):
                    scope_gaps.add("account_change_unresolved")
                    continue
                signed = int(leg.get("destination") == account) - int(leg.get("source") == account)
                if signed:
                    row["changes"].append(Decimal(quantity) if signed > 0 else Decimal(quantity).copy_negate())
        if len(set(scoped_slots)) != len(scoped_slots):
            scope_gaps.add("same_slot_transaction_order_unknown")
        reasons = ["requested_boundary_snapshots_unavailable", "historical_inventory_unresolved", "basis_unknown"]
        if archive.get("coverage", {}).get("retrieval") != "complete":
            reasons.append("retrieval_incomplete")
        reasons.extend(sorted(interpretation_gaps))
        reasons.extend(sorted(scope_gaps))
        opening = first[1].get("pre_quantity")
        closing = last[1].get("post_quantity")
        if any(sample[0].get("settlement") != "settled" for sample in samples):
            reasons.append("provisional_observations")
            opening = closing = None
        if any(sample[0].get("in_requested_window") is not True for sample in samples):
            reasons.append("requested_window_unresolved")
            opening = closing = None
        if len({sample[0].get("slot") for sample in samples}) != len(samples):
            reasons.append("same_slot_transaction_order_unknown")
            opening = closing = None
        if opening is None:
            reasons.append("opening_quantity_unknown")
        if closing is None:
            reasons.append("closing_quantity_unknown")
        if any(sample[0].get("block_time") is None for sample in samples):
            reasons.append("missing_timestamp")
        with localcontext(prec=512):
            change = sum(row.pop("changes"), Decimal("0"))
            expected = Decimal(opening) + change if opening is not None and not scope_gaps else None
            discrepancy = Decimal(closing) - expected if closing is not None and expected is not None else None
        row.update(
            opening=opening,
            closing=closing,
            settled_change=str(change),
            expected_closing=str(expected) if expected is not None else None,
            discrepancy=str(discrepancy) if discrepancy is not None else None,
            status="unknown"
            if discrepancy is None or interpretation_gaps
            else "matched"
            if discrepancy == 0
            else "discrepancy",
            scope="observed_transaction_boundaries",
            requested_interval_status="unresolved",
            opening_snapshot={
                "slot": first[0].get("slot"),
                "transaction": first[2],
                "position": "before",
                "time": first[0].get("block_time"),
            },
            closing_snapshot={
                "slot": last[0].get("slot"),
                "transaction": last[2],
                "position": "after",
                "time": last[0].get("block_time"),
            },
            reasons=reasons,
            missing_coverage=reasons,
        )
    return list(rows.values())


def _transaction_conflicts(
    archives: Iterable[tuple[str | int | uuid.UUID | None, dict[str, Any]]],
) -> dict[tuple[Any, Any, str], list[str]]:
    """Hash each content-addressed payload once for the whole authorized scope."""
    facts: dict[tuple[Any, ...], dict[str, Any]] = {}
    payload_hashes: dict[str, str] = {}
    prevout_fields: dict[str, dict[str, set[Any]]] = {}
    spends: dict[str, dict[str, set[Any]]] = {}
    for collection_id, source in flatten_archives(archives):
        for key, transaction in source.get("transactions", {}).items():
            identity = (source.get("chain"), key)
            fact = facts.setdefault(
                identity,
                {
                    "variants": set(),
                    "internal_variants": set(),
                    "indexed_paths": {},
                    "owners": set(),
                    "collections": set(),
                    "conflicting": False,
                    "reorged_blocks": set(),
                },
            )
            fact["owners"].add(source.get("owner"))
            fact["collections"].add(str(collection_id) if collection_id else "this_collection")
            fact["conflicting"] |= transaction.get("revision_status") in {
                "conflicting_or_reorganized",
                "cross_collection_conflict",
            }
            for version in transaction.get("versions", []):
                digest = version["payload_digest"]
                payload = source.get("payloads", {}).get(digest)
                if version.get("evidence_fingerprint"):
                    fact["variants"].add(version["evidence_fingerprint"])
                elif payload is not None:
                    if digest not in payload_hashes:
                        response = payload.get("response")
                        payload_hashes[digest] = hashlib.sha256(
                            json_bytes(response.get("result", response) if isinstance(response, dict) else response)
                        ).hexdigest()
                    fact["variants"].add(payload_hashes[digest])
                if version.get("internal_evidence_fingerprint"):
                    fact["internal_variants"].add(version["internal_evidence_fingerprint"])
                for path, fingerprint in version.get("indexed_internal_fingerprints", {}).items():
                    fact["indexed_paths"].setdefault(path, set()).add(fingerprint)
                if source.get("chain") == "bitcoin":
                    from app.providers.bitcoin_history import bitcoin_prevout_fingerprints

                    fact["conflicting"] |= "prevout_conflict" in version.get("gaps", [])
                    if version.get("block_hash") and (
                        version.get("confirmation_status") == "reorged" or version.get("active_chain") is False
                    ):
                        fact["reorged_blocks"].add(version["block_hash"])
                    for field, fingerprint in bitcoin_prevout_fingerprints(version).items():
                        known = prevout_fields.setdefault(field, {"fingerprints": set(), "transactions": set()})
                        known["fingerprints"].add(fingerprint)
                        known["transactions"].add(identity)
                    current = version["version_id"] == transaction.get("canonical_version")
                    # Qualification cannot erase an unresolved settled claim.
                    # Positive reorg/mempool evidence can retire that inclusion.
                    latest = transaction["versions"][-1]
                    retained_conflict = (
                        transaction.get("canonical_version") is None
                        and fact["conflicting"]
                        and latest.get("confirmation_status") not in {"reorged", "mempool"}
                        and latest.get("active_chain") is not False
                    )
                    for item in version.get("inputs", []):
                        if item.get("outpoint") and not item.get("is_coinbase"):
                            spent = spends.setdefault(item["outpoint"], {"transactions": set(), "settled": set()})
                            spent["transactions"].add(identity)
                            if (current or retained_conflict) and version.get("settlement") == "settled":
                                spent["settled"].add((identity, version.get("block_hash")))
    for known in prevout_fields.values():
        if len(known["fingerprints"]) > 1:
            collections = set().union(*(facts[identity]["collections"] for identity in known["transactions"]))
            for identity in known["transactions"]:
                facts[identity]["conflicting"] = True
                facts[identity]["collections"].update(collections)
    for spent in spends.values():
        settled = {
            identity for identity, block_hash in spent["settled"] if block_hash not in facts[identity]["reorged_blocks"]
        }
        if settled and len(spent["transactions"]) > 1:
            collections = set().union(*(facts[identity]["collections"] for identity in spent["transactions"]))
            for identity in spent["transactions"]:
                if len(settled) > 1 or identity not in settled:
                    facts[identity]["conflicting"] = True
                    facts[identity]["collections"].update(collections)
    return {
        (identity[0], owner, identity[1]): sorted(fact["collections"])
        for identity, fact in facts.items()
        if len(fact["variants"]) > 1
        or len(fact["internal_variants"]) > 1
        or any(len(values) > 1 for values in fact["indexed_paths"].values())
        or fact["conflicting"]
        for owner in fact["owners"]
    }


def flatten_archives(
    archives: Iterable[tuple[str | int | uuid.UUID | None, dict[str, Any]]],
) -> Iterator[tuple[str | int | uuid.UUID | None, dict[str, Any]]]:
    for collection_id, archive in archives:
        yield collection_id, archive
        for key, retained in archive.get("investigations", {}).items():
            yield f"{collection_id}:research:{key}", retained["archive"]


def qualify_archive(
    archive: dict[str, Any],
    peers: Sequence[tuple[str | int | uuid.UUID | None, dict[str, Any]]],
) -> dict[str, Any]:
    """An overlapping older collection cannot resurrect contradicted chain facts."""
    conflicts = _transaction_conflicts([(None, archive), *peers])
    qualified = copy.deepcopy(archive)
    for key, transaction in qualified.get("transactions", {}).items():
        identity = (archive.get("chain"), archive.get("owner"), key)
        if identity in conflicts:
            transaction["canonical_version"] = None
            transaction["revision_status"] = "cross_collection_conflict"
            transaction["conflicting_collections"] = conflicts[identity]
            qualified.setdefault("gaps", []).append("cross_collection_conflict")
    qualified["gaps"] = sorted(set(qualified.get("gaps", [])))
    if "cross_collection_conflict" in qualified["gaps"]:
        qualified.setdefault("coverage", {}).update(interpretation="partial", settlement="partial")
    if qualified.get("chain", "solana") == "solana":
        qualified["reconciliation"] = reconcile_history(qualified)
    elif "cross_collection_conflict" in qualified["gaps"]:
        if qualified["chain"] in {"ethereum", "base", "polygon"}:
            from app.providers.evm_history import reconcile_evm_history

            qualified["reconciliation"] = reconcile_evm_history(qualified)
        elif qualified["chain"] == "bitcoin":
            from app.providers.bitcoin_history import _quantity

            subtotal = sum(
                int(version["owned_quantity"]["known_delta_raw_units"])
                for _, version in current_versions(qualified)
                if version.get("settlement") == "settled"
                and version.get("in_requested_window") is True
                and version.get("owned_quantity")
            )
            for row in qualified.get("reconciliation", []):
                row.update(known_settled_change=_quantity(subtotal, 8), known_settled_change_raw_units=str(subtotal))
        for row in qualified.get("reconciliation", []):
            row.update(status="unknown", expected_closing=None, discrepancy=None)
            row["reasons"] = sorted({*row.get("reasons", []), "cross_collection_conflict"})
    for retained in qualified.get("investigations", {}).values():
        retained["archive"] = qualify_archive(retained["archive"], [(None, archive), *peers])
    return qualified


async def _peer_archives(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    connection_id: uuid.UUID | None,
    owner: str,
    collection_id: uuid.UUID | None = None,
) -> list[tuple[uuid.UUID, dict[str, Any]]]:
    query = select(InvestmentHistoryCollection).where(
        InvestmentHistoryCollection.workspace_id == workspace_id,
    )
    if collection_id:
        query = query.where(InvestmentHistoryCollection.id != collection_id)
    return [(row.id, row.payload) for row in (await session.scalars(query)).all()]


async def owned_context(
    session: AsyncSession, workspace_id: uuid.UUID, request: HistoryRequest
) -> tuple[BankConnection, Account, AssetGroup | None, str]:
    try:
        chain = resolve_chain(request.chain)
    except ValueError as exc:
        raise history_error(422, "history_unsupported", "Unknown history chain") from exc
    if chain.key not in {"solana", "ethereum", "base", "polygon", "bitcoin"}:
        raise history_error(422, "history_unsupported", "Historical evidence is unsupported for this chain")
    address = normalize_address(chain, request.address)
    if not address_is_valid(chain, address):
        raise history_error(422, "history_invalid_address", "Invalid address for the selected chain")
    connection = await session.scalar(
        select(BankConnection)
        .where(
            BankConnection.id == request.connection_id,
            BankConnection.workspace_id == workspace_id,
            BankConnection.provider == "onchain",
        )
        .with_for_update(nowait=True)
        .execution_options(populate_existing=True)
    )
    if connection is None:
        raise history_error(404, "history_context_unavailable", "Connected wallet not found")
    watched: list[WatchedAddress] = []
    for entry in (connection.credentials or {}).get("addresses", []):
        try:
            watched.extend(parse_addresses(str(entry)))
        except ValueError:
            continue
    if not any(item.chain.key == chain.key and item.address == address for item in watched):
        raise history_error(404, "history_context_unavailable", "Connected wallet not found")
    account = await session.scalar(
        select(Account).where(
            Account.workspace_id == workspace_id,
            Account.connection_id == connection.id,
            Account.external_id == ACCOUNT_EXTERNAL_ID,
        )
    )
    if account is None:
        raise history_error(
            409, "history_account_unavailable", "Sync the connection to establish its account mapping first"
        )
    from app.services.connection_service import _wallet_external_id

    group = await session.scalar(
        select(AssetGroup)
        .where(
            AssetGroup.workspace_id == workspace_id,
            AssetGroup.connection_id == connection.id,
            AssetGroup.external_id == _wallet_external_id(connection.external_id, account.external_id),
        )
        .with_for_update(nowait=True)
    )
    for supplied in request.supplied_accounts:
        if (
            supplied.owner != address
            or (supplied.scriptpubkey is not None and chain.key != "bitcoin")
            or (
                supplied.address is not None
                and (not address_is_valid(chain, supplied.address) or supplied.address == address)
            )
        ):
            raise history_error(
                422,
                "history_invalid_account",
                "Historical token accounts require valid distinct addresses and the selected owner",
            )
    if chain.kind == "evm" and request.supplied_accounts:
        raise history_error(422, "history_invalid_account", "EVM collection supports one declared address at a time")
    return connection, account, group, address


async def load_history(
    session: AsyncSession, workspace_id: uuid.UUID, collection_id: uuid.UUID
) -> InvestmentHistoryCollection:
    row = await session.scalar(
        select(InvestmentHistoryCollection)
        .where(
            InvestmentHistoryCollection.id == collection_id,
            InvestmentHistoryCollection.workspace_id == workspace_id,
        )
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise history_error(404, "history_unavailable", "Saved history is unavailable")
    return row


def history_read(row: InvestmentHistoryCollection, evidence: dict[str, Any] | None = None) -> HistoryRead:
    evidence = evidence if evidence is not None else row.payload
    observations = project_observations(evidence, row.id)
    projection_gaps = {
        reason for item in observations for reason in item.reason_codes if reason.startswith("crosswalk_")
    }
    if row.group_id is None:
        projection_gaps.add("crosswalk_account_mapping_unavailable")
    evidence = {
        **evidence,
        "crosswalk_gaps": sorted(projection_gaps),
        "gaps": sorted(set(evidence.get("gaps", [])) | projection_gaps),
    }
    return HistoryRead(
        collection_id=row.id,
        revision=row.revision,
        request=row.request,
        evidence=evidence,
        observations=observations,
        group_id=row.group_id,
        updated_at=db_time(row.updated_at),
    )


async def read_history(session: AsyncSession, workspace_id: uuid.UUID, collection_id: uuid.UUID) -> HistoryRead:
    row = await load_history(session, workspace_id, collection_id)
    peers = await _peer_archives(session, workspace_id, row.connection_id, row.request["address"], row.id)
    # revision binds the retained continuation state; current qualification also
    # considers later source conflicts, without mutating a read/export request.
    qualified = qualify_archive(row.payload, peers)
    if row.payload.get("bridges"):
        from app.services.onchain_investigation import bridge_review_statuses

        qualified["bridge_reviews"] = await bridge_review_statuses(session, workspace_id, row)
    return history_read(row, qualified)


async def list_history(
    session: AsyncSession, workspace_id: uuid.UUID, connection_id: uuid.UUID | None = None
) -> list[HistorySummary]:
    query = select(InvestmentHistoryCollection).where(InvestmentHistoryCollection.workspace_id == workspace_id)
    if connection_id and (
        await session.scalar(
            select(BankConnection.id).where(
                BankConnection.id == connection_id,
                BankConnection.workspace_id == workspace_id,
            )
        )
        is None
    ):
        raise history_error(404, "history_context_unavailable", "Connected wallet not found")
    rows = (await session.scalars(query.order_by(InvestmentHistoryCollection.updated_at.desc()).limit(100))).all()
    conflicts = _transaction_conflicts([(row.id, row.payload) for row in rows])
    return [
        HistorySummary(
            collection_id=row.id,
            revision=row.revision,
            request=row.request,
            updated_at=db_time(row.updated_at),
            coverage={
                **row.payload.get("coverage", {}),
                **(
                    {"interpretation": "partial", "settlement": "partial"}
                    if any(
                        (row.payload.get("chain"), row.payload.get("owner"), key) in conflicts
                        for key in row.payload.get("transactions", {})
                    )
                    else {}
                ),
            },
            transaction_count=len(row.payload.get("transactions", {})),
        )
        for row in rows
        if connection_id is None or row.connection_id == connection_id
    ]


async def collect_history(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, request: HistoryRequest
) -> HistoryRead:
    try:
        # Serialize quota reservation and current-version projection per workspace.
        # ponytail: workspace lock spans bounded RPC collection; move to reservations if contention matters.
        await session.scalar(select(Workspace).where(Workspace.id == workspace_id).with_for_update(nowait=True))
        connection, account, group, address = await owned_context(session, workspace_id, request)
        canonical = request.model_dump(mode="json", exclude={"collection_id", "expected_revision", "reobserve"})
        chain = resolve_chain(request.chain).key
        canonical.update(chain=chain, address=address)
        canonical["supplied_accounts"] = sorted(
            canonical["supplied_accounts"], key=lambda item: item["address"] or item.get("scriptpubkey", "")
        )
        row = await load_history(session, workspace_id, request.collection_id) if request.collection_id else None
        source_identity = history_source_identity(chain)
        if row:
            prior_request = HistoryRequest.model_validate(row.request).model_dump(
                mode="json", exclude={"collection_id", "expected_revision", "reobserve"}
            )
            if (
                prior_request != canonical
                or row.connection_id != connection.id
                or row.group_id != (group.id if group else None)
                or row.payload["source_identity"] != source_identity
                or row.payload.get("ownership_assertion", {}).get("account_id") != str(account.id)
            ):
                raise history_error(
                    409,
                    "history_restart_required",
                    "Saved collection settings changed; start a new collection explicitly",
                )
            if row.revision != request.expected_revision:
                raise history_error(409, "history_revision_conflict", "Saved history changed; reopen before continuing")
        used = cast(
            "int",
            await session.scalar(
                select(func.coalesce(func.sum(InvestmentHistoryCollection.size_bytes), 0)).where(
                    InvestmentHistoryCollection.workspace_id == workspace_id,
                )
            ),
        )
        count = cast(
            "int",
            await session.scalar(
                select(func.count())
                .select_from(InvestmentHistoryCollection)
                .where(
                    InvestmentHistoryCollection.workspace_id == workspace_id,
                )
            ),
        )
        if not row and count >= MAX_COLLECTIONS:
            raise history_error(
                413, "history_storage_limit", "Workspace has reached its durable collection count limit"
            )
        if used - (row.size_bytes if row else 0) + MAX_COLLECTION_BYTES > MAX_WORKSPACE_BYTES:
            raise history_error(
                413,
                "history_storage_limit",
                "Workspace evidence storage cannot reserve another collection; export existing evidence",
            )
        try:
            evidence = await collect_archive(
                chain,
                address,
                source_identity=source_identity,
                since=request.since,
                until=request.until,
                supplied_accounts=[
                    {key: value for key, value in item.items() if value is not None}
                    for item in canonical["supplied_accounts"]
                ],
                state=copy.deepcopy(row.payload) if row else None,
                reobserve=request.reobserve,
                start_block=request.start_block,
                end_block=request.end_block,
            )
        except ValueError as exc:
            raise history_error(
                409,
                "history_restart_required",
                "Saved source, decoder, anchor or inventory changed; restart explicitly",
            ) from exc
        now = datetime.now(UTC)
        evidence.setdefault(
            "ownership_assertion",
            {
                "user_id": str(user_id),
                "asserted_at": now.isoformat(),
                "connection_id": str(connection.id),
                "account_id": str(account.id),
                "address": address,
                "assertion": "user_confirmed",
                "scope": "declared address only; historical token ownership requires source evidence",
            },
        )
        peers = await _peer_archives(session, workspace_id, connection.id, address, row.id if row else None)
        evidence = qualify_archive(evidence, peers)
        evidence["storage"] = {
            "collection_limit_bytes": MAX_COLLECTION_BYTES,
            "workspace_limit_bytes": MAX_WORKSPACE_BYTES,
            "collection_count_limit": MAX_COLLECTIONS,
            "retention": "durable_until_workspace_deletion",
            "checkpoint_expiry_independent": True,
        }
        encoded = json_bytes(evidence)
        if len(encoded) > MAX_COLLECTION_BYTES:
            raise history_error(413, "history_storage_limit", "Collector exceeded its durable evidence byte limit")
        revision = hashlib.sha256(encoded).hexdigest()
        if row is None:
            row = InvestmentHistoryCollection(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                connection_id=connection.id,
                group_id=group.id if group else None,
                request=canonical,
            )
            session.add(row)
        row.payload, row.revision, row.size_bytes, row.updated_at = evidence, revision, len(encoded), now
        group_id = group.id if group else None
        projected = project_observations(evidence, row.id)
        current_ids = {crosswalk.identity_key(group_id, connection.id, item) for item in projected}
        saved = (
            await session.scalars(
                select(InvestmentObservation).where(
                    InvestmentObservation.workspace_id == workspace_id,
                    InvestmentObservation.connection_id == connection.id,
                    InvestmentObservation.group_id == group_id,
                )
            )
        ).all()
        transaction_ids = {transaction["signature"] for transaction in evidence.get("transactions", {}).values()}
        for old in saved:
            if (
                old.payload.get("source") == "onchain_history"
                and old.payload.get("source_account_id") == f"{chain}:{address}"
                and old.payload.get("order_ref") in {f"{chain}:{sig}" for sig in transaction_ids}
            ):
                old.is_current = old.identity_key in current_ids and any(
                    old.identity_key == crosswalk.identity_key(group_id, connection.id, item)
                    and old.fingerprint == crosswalk.observation_fingerprint(item)
                    for item in projected
                )
        retained, _ = await crosswalk.retain_observations(session, workspace_id, group_id, connection.id, projected)
        for retained_row in retained.values():
            retained_row.is_current = True
        await session.commit()
        return history_read(row)
    except DBAPIError as exc:
        await session.rollback()
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise history_error(
                409, "history_busy", "Another operation is using this workspace; retry after it finishes"
            ) from exc
        raise
    except Exception:
        await session.rollback()
        raise
