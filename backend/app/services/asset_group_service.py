import uuid
from decimal import Decimal
from typing import Optional, cast

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.account import Account
from app.models.asset import ASSET_PRICE_DECIMALS, Asset
from app.models.asset_group import AssetGroup
from app.models.asset_value import AssetValue, latest_value_first, reported_values
from app.models.bank_connection import BankConnection
from app.models.investment_evidence import InvestmentHistoryCollection
from app.models.user import User
from app.schemas.asset_group import (
    AssetGroupCreate,
    AssetGroupRead,
    AssetGroupUpdate,
    TaxTreatment,
)
from app.schemas.balance_explanation import BalanceExplanation
from app.services.asset_valuation import current_value_amount
from app.services.fx_rate_service import convert_or_none
from app.services.ordering import place_in_order


async def ensure_group_in_workspace(
    session: AsyncSession, group_id: Optional[uuid.UUID], workspace_id: uuid.UUID
) -> None:
    """Reject a wallet outside the workspace, while allowing ungrouped assets."""
    if group_id is None:
        return
    group = await session.get(AssetGroup, group_id)
    if group is None or group.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")


async def _latest_value_amount(session: AsyncSession, asset_id: uuid.UUID) -> Optional[Decimal]:
    """Return the AssetValue.amount the asset is worth today, or None.

    A valuation dated after today has not happened yet: left out, as the
    asset list and the dashboard leave it out (#646).
    """
    row = await session.execute(
        select(AssetValue.amount)
        .where(AssetValue.asset_id == asset_id, AssetValue.date <= app_today(), reported_values())
        .order_by(*latest_value_first())
        .limit(1)
    )
    return row.scalar_one_or_none()


def _group_to_read(
    group: AssetGroup,
    asset_count: int,
    current_value: Decimal,
    current_value_primary: Decimal,
    currency: Optional[str] = None,
    institution_name: Optional[str] = None,
    account_type: Optional[str] = None,
    account_balance: Optional[Decimal] = None,
    account_id: Optional[uuid.UUID] = None,
    unvalued_count: int = 0,
    balance_explanation: BalanceExplanation | None = None,
    unconverted_count: int = 0,
) -> AssetGroupRead:
    return AssetGroupRead(
        id=group.id,
        user_id=group.user_id,
        name=group.name,
        icon=group.icon,
        color=group.color,
        position=group.position,
        # The column is a plain String; the check constraint is what keeps it
        # inside the Literal's set.
        tax_treatment=cast(TaxTreatment, group.tax_treatment),
        source=group.source,
        connection_id=group.connection_id,
        account_id=account_id,
        institution_name=institution_name,
        account_type=account_type,
        asset_count=asset_count,
        unvalued_count=unvalued_count,
        unconverted_count=unconverted_count,
        # Decimal → round to 2dp → float at the API boundary. Precision is
        # preserved inside the sum; the float conversion is only for the
        # JSON response shape and is bounded to 2 decimals.
        current_value=float(current_value.quantize(Decimal("0.01"))),
        current_value_primary=float(current_value_primary.quantize(Decimal("0.01"))),
        account_balance=(
            None if account_balance is None else float(account_balance.quantize(Decimal("0.01")))
        ),
        currency=currency,
        balance_explanation=balance_explanation,
    )


async def _balance_explanation_for_group(session: AsyncSession, group: AssetGroup) -> BalanceExplanation:
    from app.services.account_service import get_cash_balance
    from app.services.balance_explanation_service import explain_balance

    account = await _account_for_group(session, group)
    connection_id = account.connection_id if account is not None else group.connection_id
    connection = await session.get(BankConnection, connection_id) if connection_id else None
    cash_balance = None
    unconverted_count = 0
    if account is not None and account.connection_id is None:
        cash = await get_cash_balance(session, group.workspace_id, account.id)
        if cash is not None:
            cash_balance, unconverted_count = cash
    return await explain_balance(
        session, group.workspace_id, account=account, connection=connection,
        current_balance=cash_balance, unconverted_count=unconverted_count, group=group,
    )


async def _rollup(
    session: AsyncSession, group: AssetGroup, primary_currency: str
) -> tuple[int, Decimal, Decimal, Optional[str], int, int]:
    """Compute (count, value, primary_value, currency, unvalued_count, unconverted_count).

    `currency` is the one its holdings are denominated in, or None where they
    disagree or there are none — a wallet that has no single currency has no
    currency, and a caller that needs one has to say what it wants instead.

    Mirrors the filters used by dashboard net worth so wallet headers
    agree with the top-level total: excludes archived assets AND sold
    assets (sale date today or earlier; a sale dated later still counts,
    as on the dashboard). Primary-currency totals convert through
    `fx_rate_service` — no crude ratio tricks — so BRL/USD/EUR wallets all
    sum consistently, and a holding no rate converts is left out of the
    primary total and counted as unconverted rather than taken at 1:1.

    Aggregates in Decimal end-to-end to avoid float drift on portfolios
    with many small-value holdings (e.g. crypto) or when Pluggy
    publishes AssetValue amounts at 6-decimal precision.

    Scoped to the wallet's own workspace as well as its id: `group_id` is a
    bare foreign key, so a row written before the write paths validated it
    would otherwise be totalled in a workspace it does not belong to.
    """
    # Local import: asset_service imports this module.
    from app.services.asset_service import held_on

    assets = await session.execute(
        select(Asset).where(
            Asset.group_id == group.id,
            Asset.workspace_id == group.workspace_id,
            Asset.is_archived == False,
            held_on(),
        )
    )
    asset_list = list(assets.scalars().all())
    current_value, current_value_primary, unvalued_count, unconverted_count = (
        await _sum_asset_values(session, asset_list, primary_currency)
    )
    currencies = {asset.currency for asset in asset_list}
    return (
        len(asset_list),
        current_value,
        current_value_primary,
        currencies.pop() if len(currencies) == 1 else None,
        unvalued_count,
        unconverted_count,
    )


async def _sum_asset_values(
    session: AsyncSession, asset_list: list[Asset], primary_currency: str
) -> tuple[Decimal, Decimal, int, int]:
    current_value = Decimal("0")
    current_value_primary = Decimal("0")
    unvalued_count = 0
    unconverted_count = 0
    for asset in asset_list:
        latest = current_value_amount(asset, await _latest_value_amount(session, asset.id))
        if latest is None:
            unvalued_count += 1
            continue

        current_value += latest
        if asset.currency == primary_currency:
            current_value_primary += latest
        else:
            converted, _ = await convert_or_none(
                session, latest, asset.currency, primary_currency,
                decimals=ASSET_PRICE_DECIMALS,
            )
            if converted is None:
                unconverted_count += 1
            else:
                current_value_primary += converted
    return current_value, current_value_primary, unvalued_count, unconverted_count


async def ungrouped_value(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> Decimal:
    """Primary-currency total of holdings sitting in no Wallet.

    A Wallet is where tax character lives, so a holding outside one has none —
    it cannot be bucketed, and any total built from tax character has to say
    how much it left behind rather than quietly shrink.
    """
    from app.services.asset_service import held_on  # noqa: PLC0415 -- asset_service imports this module

    primary = await _primary_currency_for(session, user_id)
    result = await session.execute(
        select(Asset).where(
            Asset.workspace_id == workspace_id,
            Asset.group_id.is_(None),
            Asset.is_archived == False,
            held_on(),
        )
    )
    _, primary_total, _, _ = await _sum_asset_values(session, list(result.scalars().all()), primary)
    return primary_total


async def _institution_name_for(
    session: AsyncSession, group: AssetGroup
) -> Optional[str]:
    """Fetch the bank/broker institution name for a synced wallet.

    Prefers the wallet's own institution (issue #345), falling back to the
    connection's label. Returns None for manual wallets (no connection) or
    if the connection was deleted — callers render the subtitle
    conditionally on this.
    """
    if group.institution is not None:
        return group.institution.name
    if group.connection_id is None:
        return None
    row = await session.execute(
        select(BankConnection.institution_name).where(BankConnection.id == group.connection_id)
    )
    return row.scalar_one_or_none()


async def _account_for_group(session: AsyncSession, group: AssetGroup) -> Optional[Account]:
    """Resolve identity from an explicit manual link or provider attribution.

    Provider wallet keys may be digest-truncated, so join through the original
    account_external_id on their active holdings. A manual wallet never inherits
    an account merely because a synced holding was moved into it.
    """
    if group.source == "manual":
        if group.account_id is None:
            return None
        # Eligibility applies when linking; closing or reclassifying an account
        # does not remove a relationship the user already saved.
        return (await session.execute(select(Account).where(
            Account.id == group.account_id,
            Account.workspace_id == group.workspace_id,
        ))).scalar_one_or_none()
    from app.services.asset_service import held_on  # noqa: PLC0415 -- asset_service imports this module

    query = (
        select(Account.id)
        .join(Asset, Asset.account_external_id == Account.external_id)
        .where(
            Asset.group_id == group.id,
            Asset.workspace_id == group.workspace_id,
            Asset.is_archived == False,  # noqa: E712 — SQL, not Python truthiness
            held_on(),
            Account.workspace_id == group.workspace_id,
        )
    )
    if group.connection_id is not None:
        # `accounts.external_id` is unique per connection, not per workspace, so
        # two live connections carrying the same provider id would otherwise let
        # a wallet read the sibling's balance.
        query = query.where(Account.connection_id == group.connection_id)
    # Only the id: PostgreSQL cannot compare the JSON columns of a whole account.
    account_ids = (await session.execute(query.distinct().limit(2))).scalars().all()
    return await session.get(Account, account_ids[0]) if len(account_ids) == 1 else None


async def _account_type_and_balance_for(
    session: AsyncSession, group: AssetGroup, primary_currency: str
) -> tuple[Optional[str], Optional[Decimal], Optional[uuid.UUID]]:
    """Return type, provider-inclusive balance in primary currency, and identity.

    A manual account link identifies where holdings belong, but its cash ledger
    is not a provider-inclusive total. Leave account_balance unknown so callers
    cannot derive Liquid Cash by subtracting holdings from that ledger. A
    balance no FX rate converts is unknown for the same reason, not taken 1:1.
    """
    account = await _account_for_group(session, group)
    if account is None:
        return None, None, None
    if group.source == "manual":
        return account.type, None, account.id
    if account.connection_id is not None:
        connection = await session.get(BankConnection, account.connection_id)
        if (
            connection is not None
            and connection.workspace_id == group.workspace_id
            and account.external_id in (
                (connection.settings or {}).get("unavailable_account_balance_ids") or []
            )
        ):
            return account.type, None, account.id
    balance, currency = account.balance, account.currency
    if balance is None:
        return account.type, None, account.id
    if currency == primary_currency:
        return account.type, balance, account.id
    converted, _ = await convert_or_none(session, balance, currency, primary_currency)
    return account.type, converted, account.id


async def _validate_account_link(
    session: AsyncSession, group: AssetGroup, account_id: Optional[uuid.UUID]
) -> None:
    if group.source != "manual":
        raise HTTPException(status_code=400, detail="Synced portfolios use their provider account")
    if account_id is None:
        return
    # Lock the account until commit so two concurrent link requests cannot both
    # pass the resolved-wallet check. The unique constraint also protects writes
    # outside this service.
    account = (await session.execute(select(Account).where(
        Account.id == account_id, Account.workspace_id == group.workspace_id,
    ).with_for_update())).scalar_one_or_none()
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found")
    if account.connection_id is not None or account.type != "investment" or account.is_closed:
        raise HTTPException(status_code=400, detail="Choose an open manual investment account")
    others = (await session.execute(select(AssetGroup).where(
        AssetGroup.workspace_id == group.workspace_id, AssetGroup.id != group.id,
    ))).scalars().all()
    for other in others:
        resolved = await _account_for_group(session, other)
        if other.account_id == account_id or (resolved is not None and resolved.id == account_id):
            raise HTTPException(status_code=409, detail="Account is already linked to a portfolio")


async def _commit_group(session: AsyncSession) -> None:
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if "uq_asset_groups_account_id" in str(exc.orig) or "asset_groups.account_id" in str(exc.orig):
            raise HTTPException(
                status_code=409, detail="Account is already linked to a portfolio"
            ) from exc
        raise


async def _primary_currency_for(session: AsyncSession, user_id: uuid.UUID) -> str:
    user = await session.get(User, user_id)
    if user:
        return user.primary_currency
    return get_settings().default_currency


async def get_groups(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, *, include_empty: bool = False
) -> list[AssetGroupRead]:
    result = await session.execute(
        select(AssetGroup)
        .where(AssetGroup.workspace_id == workspace_id)
        .order_by(AssetGroup.position, AssetGroup.name)
    )
    groups = list(result.scalars().all())
    if not groups:
        return []
    primary = await _primary_currency_for(session, user_id)
    watched = {}
    if include_empty:
        # Retained requests carry the producer's exact wallet/connection mapping.
        # This is a saved research input, not a beneficial-ownership conclusion.
        for group_id, connection_id, request in (await session.execute(select(
            InvestmentHistoryCollection.group_id, InvestmentHistoryCollection.connection_id, InvestmentHistoryCollection.request,
        ).where(InvestmentHistoryCollection.workspace_id == workspace_id))).all():
            if request.get("chain") and request.get("address"):
                watched.setdefault((group_id, connection_id), set()).add(f"{request['chain']}:{request['address']}")
    reads = []
    for g in groups:
        count, cv, cvp, ccy, unvalued, unconverted = await _rollup(session, g, primary)
        # Synced wallets are auto-generated by providers. Keep manual wallets
        # visible even when empty, but hide empty synced wallets (connected or
        # orphaned) to avoid duplicate provider placeholders like
        # "MeuPluggy 4 · 0 items" after reconnects/migrations.
        if not include_empty and g.source != "manual" and count == 0:
            continue
        institution = await _institution_name_for(session, g)
        account_type, balance, account_id = await _account_type_and_balance_for(session, g, primary)
        reads.append(_group_to_read(
            g, count, cv, cvp, ccy, institution, account_type, balance, account_id, unvalued,
            balance_explanation=await _balance_explanation_for_group(session, g),
            unconverted_count=unconverted,
        ))
        reads[-1].watched_address_keys = sorted(watched.get((g.id, g.connection_id), []))
    return reads


async def get_group(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Optional[AssetGroupRead]:
    result = await session.execute(
        select(AssetGroup).where(AssetGroup.id == group_id, AssetGroup.workspace_id == workspace_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        return None
    primary = await _primary_currency_for(session, user_id)
    count, cv, cvp, ccy, unvalued, unconverted = await _rollup(session, group, primary)
    institution = await _institution_name_for(session, group)
    account_type, balance, account_id = await _account_type_and_balance_for(session, group, primary)
    return _group_to_read(
        group, count, cv, cvp, ccy, institution, account_type, balance, account_id, unvalued,
        balance_explanation=await _balance_explanation_for_group(session, group),
        unconverted_count=unconverted,
    )


async def _next_position(
    session: AsyncSession, user_id: uuid.UUID, workspace_id: Optional[uuid.UUID]
) -> int:
    # Wallets are ordered per workspace, whoever created them. A sync that
    # names no workspace falls back to the user's own wallets.
    scope = (
        AssetGroup.workspace_id == workspace_id
        if workspace_id is not None
        else AssetGroup.user_id == user_id
    )
    row = await session.execute(
        select(func.coalesce(func.max(AssetGroup.position), -1) + 1).where(scope)
    )
    return int(row.scalar() or 0)


async def create_group(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetGroupCreate,
) -> AssetGroupRead:
    # Let the caller supply a position, otherwise append to the end so new
    # groups don't fight with existing drag-ordered ones.
    position = data.position
    if position == 0:
        position = await _next_position(session, user_id, workspace_id)
    group = AssetGroup(
        user_id=user_id,
        workspace_id=workspace_id,
        name=data.name,
        icon=data.icon,
        color=data.color,
        position=position,
        tax_treatment=data.tax_treatment,
        source="manual",
    )
    await _validate_account_link(session, group, data.account_id)
    group.account_id = data.account_id
    session.add(group)
    await _commit_group(session)
    await session.refresh(group)
    return _group_to_read(
        group, 0, Decimal("0"), Decimal("0"),
        account_id=data.account_id, account_type="investment" if data.account_id else None,
        balance_explanation=await _balance_explanation_for_group(session, group),
    )


async def update_group(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetGroupUpdate,
) -> Optional[AssetGroupRead]:
    result = await session.execute(
        select(AssetGroup).where(AssetGroup.id == group_id, AssetGroup.workspace_id == workspace_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        return None
    if "account_id" in data.model_fields_set:
        from app.services.owned_transfer_service import guard_scope_mutation
        await guard_scope_mutation(session, workspace_id, group_ids={group_id})
        await _validate_account_link(session, group, data.account_id)
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(group, key, value)
    await _commit_group(session)
    await session.refresh(group)
    primary = await _primary_currency_for(session, user_id)
    count, cv, cvp, ccy, unvalued, unconverted = await _rollup(session, group, primary)
    institution = await _institution_name_for(session, group)
    account_type, balance, account_id = await _account_type_and_balance_for(session, group, primary)
    return _group_to_read(
        group, count, cv, cvp, ccy, institution, account_type, balance, account_id, unvalued,
        balance_explanation=await _balance_explanation_for_group(session, group),
        unconverted_count=unconverted,
    )


async def reorder_groups(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_ids: list[uuid.UUID],
) -> bool:
    """Reorder the requested wallets while preserving every other wallet's place.

    The API can receive a subset when a Collection filter is active. Replacing
    only that subset's slots lets users rearrange what they see without moving
    hidden wallets unexpectedly. Normalizing all positions also repairs the
    duplicate/default positions left by older data.

    The rows are locked in id order first: the positions are what concurrent
    reorders change, so locking in position order lets two of them take the
    same locks in different orders and deadlock. The slots are then read in
    the database's own order, so names that tie on position keep the order
    the database's collation gives them. Only the locked rows are read back:
    a wallet created after the lock is left where it is, since renumbering it
    would wait on a row lock this reorder doesn't hold.
    """
    locked_ids = (
        await session.execute(
            select(AssetGroup.id)
            .where(AssetGroup.workspace_id == workspace_id)
            .order_by(AssetGroup.id)
            .with_for_update()
        )
    ).scalars().all()
    result = await session.execute(
        select(AssetGroup)
        .where(AssetGroup.workspace_id == workspace_id, AssetGroup.id.in_(locked_ids))
        .order_by(AssetGroup.position, AssetGroup.name, AssetGroup.id)
        .execution_options(populate_existing=True)
    )
    groups = list(result.scalars().all())
    reordered = place_in_order(groups, group_ids)
    if reordered is None:
        return False
    for position, group in enumerate(reordered):
        group.position = position

    await session.commit()
    return True


async def delete_group(session: AsyncSession, group_id: uuid.UUID, workspace_id: uuid.UUID) -> bool:
    result = await session.execute(
        select(AssetGroup).where(AssetGroup.id == group_id, AssetGroup.workspace_id == workspace_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        return False
    from app.services.owned_transfer_service import guard_scope_mutation
    await guard_scope_mutation(session, workspace_id, group_ids={group_id})
    await session.delete(group)
    await session.commit()
    return True


async def ensure_group_for_connection(
    session: AsyncSession,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    connection_id: uuid.UUID,
    source: str,
    external_id: Optional[str],
    default_name: str,
    institution_id: Optional[uuid.UUID] = None,
) -> AssetGroup:
    """Return (creating if absent) the group that owns a connection's assets.

    Called during sync before holdings are upserted so newly-created
    Assets can attach to the group in the same transaction. Matching
    prefers (user_id, workspace_id, source, external_id) when external_id is
    set; otherwise (user_id, workspace_id, source, connection_id). The name is
    only applied on creation — users are free to rename synced groups later.

    `workspace_id` is load-bearing: one user can link the same provider item
    once per workspace, so (user_id, source, external_id) is not unique and
    would otherwise match the other workspace's wallet. `user_id` is kept
    alongside it, so two members of a shared workspace who each link the same
    institution get a wallet apiece rather than sharing one row.
    """

    def _align(g: AssetGroup) -> AssetGroup:
        # Re-link if the connection was recreated. Name and workspace are
        # preserved; the query below is already scoped to this workspace.
        if g.connection_id != connection_id:
            g.connection_id = connection_id
        # Backfills groups that predate institution tracking (issue #345).
        if institution_id is not None and g.institution_id != institution_id:
            g.institution_id = institution_id
        return g

    # Prefer matching by external_id (Pluggy item id). Falls back to
    # connection_id which is less stable (connection can be deleted/recreated).
    query = select(AssetGroup).where(
        AssetGroup.user_id == user_id,
        AssetGroup.workspace_id == workspace_id,
        AssetGroup.source == source,
    )
    if external_id:
        query = query.where(AssetGroup.external_id == external_id)
    else:
        query = query.where(AssetGroup.connection_id == connection_id)

    result = await session.execute(query)
    group = result.scalar_one_or_none()
    if group:
        return _align(group)

    position = await _next_position(session, user_id, workspace_id)
    # Disambiguate when the user has multiple connections from the same
    # institution (common with Pluggy sandbox, where every item comes back
    # as "MeuPluggy"). Appends " 2", " 3", etc. until we find a free name.
    # User can rename freely afterwards without affecting sync matching,
    # which keys on external_id, not on name. Clamped so the disambiguating
    # suffix still fits the 100-char name column.
    unique_name = await _unique_default_name(session, workspace_id, default_name[:95])
    group = AssetGroup(
        user_id=user_id,
        workspace_id=workspace_id,
        name=unique_name,
        icon="wallet",
        color="#0EA5E9",
        position=position,
        source=source,
        connection_id=connection_id,
        external_id=external_id,
        institution_id=institution_id,
    )
    # A concurrent sync (scheduled + manual) can mint the same key; the
    # savepoint keeps the loser's IntegrityError from poisoning the
    # session — re-select and use the winner's row.
    try:
        async with session.begin_nested():
            session.add(group)
            await session.flush()
    except IntegrityError:
        result = await session.execute(query)
        group = _align(result.scalar_one())
    return group


async def _unique_default_name(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    base: str,
    exclude_group_id: Optional[uuid.UUID] = None,
) -> str:
    """Return `base` or the first free `base N` in this workspace.

    A group being renamed in place passes its own id so its current name
    doesn't count as taken.
    """
    query = select(AssetGroup.name).where(AssetGroup.workspace_id == workspace_id)
    if exclude_group_id is not None:
        query = query.where(AssetGroup.id != exclude_group_id)
    existing_rows = await session.execute(query)
    taken = {row[0] for row in existing_rows.all()}
    if base not in taken:
        return base
    # Start at 2 — "Nubank" and "Nubank 2" read naturally; "Nubank 1" looks wrong.
    i = 2
    while f"{base} {i}" in taken:
        i += 1
    return f"{base} {i}"
