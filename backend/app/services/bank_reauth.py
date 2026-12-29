"""What a connection records when a bank behind it wants a new sign-in.

One SimpleFIN connection reads many banks, so an error is recorded only on the connections that track an
account it may be about, with the banks or accounts it names. An error at a login nothing lists or stored
is recorded even on a connection that tracks no account yet.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.connection_settings import allowlist_ids
from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.bank_connection import BankConnection
from app.models.institution import Institution
from app.providers.base import AccountData, BankProvider
from app.providers.simplefin_errors import concerns, known_login, same_login

# The provider's text can be any length; the card has room for a few lines.
_MESSAGE_LIMIT = 300


@dataclass(frozen=True)
class _Tracked:
    external_id: str
    name: str
    conn_id: str | None


async def reauth_notice(
    session: AsyncSession,
    connection: BankConnection,
    provider: BankProvider,
    listed: Sequence[AccountData],
    errors: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """The banks or accounts `errors` name, else the provider's message; None if none is this connection's.

    `external_ids` are the tracked accounts an error may concern.
    """
    conn_ids = _text_map(getattr(provider, "account_conn_ids", None))
    stored_banks = await _stored_banks(session, connection)
    bank_names = stored_banks | _text_map(getattr(provider, "connection_names", None))
    listed_names = {account.external_id: account.name for account in listed}
    allowed = allowlist_ids(connection.settings)
    tracked = [
        _Tracked(external_id, name, conn_ids.get(external_id) or (None if external_id in listed_names else bank_id))
        for external_id, name, bank_id in await _open_accounts(session, connection)
        if allowed is None or external_id in allowed
    ]
    # A stored bank the listing left out, its only account closed, is not an unknown one.
    known = {
        *conn_ids.values(),
        *bank_names,
        *getattr(provider, "known_logins", ()),
        *(account.conn_id for account in tracked if account.conn_id),
    }

    names: list[str] = []
    messages: list[str] = []
    concerned: set[str] = set()
    relevant = False
    for error in errors:
        account_id = str(error.get("account_id") or "")
        conn_id = str(error.get("conn_id") or "")
        hit = [account for account in tracked if concerns(error, account.external_id, account.conn_id, known)]
        # A login nothing lists or stored cannot be told to be somebody else's, so it is never dropped.
        unknown = not account_id and bool(conn_id) and not known_login(conn_id, known)
        if not hit and not unknown and (tracked or allowed is not None):
            continue
        relevant = True
        concerned.update(account.external_id for account in hit)
        if account_id:
            named = next((a.name for a in hit if a.external_id == account_id), listed_names.get(account_id))
        else:
            named = bank_names.get(conn_id) or next(
                (name for login, name in bank_names.items() if conn_id and same_login(login, conn_id)), None
            )
        if named:
            names.append(named)
        else:
            messages.append(" ".join(str(error.get("msg") or error.get("message") or "").split()))
    if not relevant:
        return None
    message = " ".join(dict.fromkeys(filter(None, messages)))[:_MESSAGE_LIMIT]
    return {"names": list(dict.fromkeys(names)), "message": message or None, "external_ids": sorted(concerned)}


async def note_stored_logins(session: AsyncSession, connection: BankConnection, provider: BankProvider) -> None:
    """Tell a provider which logins the connection already knows, before it reads account by account."""
    known = getattr(provider, "stored_conn_ids", None)
    if isinstance(known, set):
        known.update(await _stored_banks(session, connection))


async def _stored_banks(session: AsyncSession, connection: BankConnection) -> dict[str, str]:
    banks = await session.scalars(select(Institution).where(Institution.connection_id == connection.id))
    return {bank.external_id: bank.name for bank in banks if bank.external_id}


def _text_map(value: object) -> dict[str, str]:
    return value if isinstance(value, dict) else {}


async def _open_accounts(session: AsyncSession, connection: BankConnection) -> list[tuple[str, str, str | None]]:
    """(provider id, shown name, stored bank id) of each open account this connection feeds."""
    primary = await session.execute(
        select(Account, Account.external_id, Institution.external_id)
        .outerjoin(Institution, Institution.id == Account.institution_id)
        .where(Account.connection_id == connection.id, Account.is_closed.is_(False)),
    )
    linked = await session.execute(
        select(Account, AccountConnectionLink.external_id, Institution.external_id)
        .join(AccountConnectionLink, AccountConnectionLink.account_id == Account.id)
        .outerjoin(Institution, Institution.id == Account.institution_id)
        .where(
            AccountConnectionLink.connection_id == connection.id,
            AccountConnectionLink.status == "active",
            Account.connection_id.is_distinct_from(connection.id),
            Account.is_closed.is_(False),
        ),
    )
    return [
        (external_id, account.shown_name, bank_id)
        for account, external_id, bank_id in [*primary.all(), *linked.all()]
        if external_id
    ]
