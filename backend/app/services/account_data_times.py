"""How recent each connected account's data is.

The sync checkpoints (`last_sync_at`, a link's `last_synced_at`) wait while a read is not whole, so they cannot
say this: an error that names no bank holds every one of them although the other banks' data still arrives.
"""

from collections.abc import Sequence
from datetime import UTC, datetime

from app.core.connection_settings import allowlist_ids
from app.models.bank_connection import ACCOUNT_DATA_AT_KEY, LAST_DATA_AT_KEY, BankConnection
from app.providers.base import AccountData


def record_data_times(connection: BankConnection, listed: Sequence[AccountData], *, new_rows: bool) -> None:
    """Keep each listed account at its source's own balance time, which a bank that needs a sign-in stops moving."""
    now = datetime.now(UTC)
    settings = dict(connection.settings or {})
    times: dict[str, str] = dict(settings.get(ACCOUNT_DATA_AT_KEY) or {})
    allowed = allowlist_ids(settings)
    for account in listed:
        metadata = account.balance_metadata or {}
        unread = account.balance is None or metadata.get("value_available") is False
        if unread or (allowed is not None and account.external_id not in allowed):
            continue
        observed = _parsed(metadata.get("observed_at")) or now
        previous = _parsed(times.get(account.external_id))
        times[account.external_id] = max(min(observed, now), previous or min(observed, now)).isoformat()
    newest = [_parsed(settings.get(LAST_DATA_AT_KEY)), *map(_parsed, times.values()), now if new_rows else None]
    if times:
        settings[ACCOUNT_DATA_AT_KEY] = times
    if latest := max((time for time in newest if time), default=None):
        settings[LAST_DATA_AT_KEY] = latest.isoformat()
    connection.settings = settings


def account_data_at(connection: BankConnection | None, external_id: str) -> datetime | None:
    times = (connection.settings or {}).get(ACCOUNT_DATA_AT_KEY) if connection is not None else None
    return _parsed(times.get(external_id)) if isinstance(times, dict) else None


def _parsed(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
