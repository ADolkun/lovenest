from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.models.bank_connection import BankConnection
from app.providers.base import AccountData
from app.services.account_data_times import account_data_at, record_data_times

_NOW = datetime.now(UTC)
_STORED = _NOW - timedelta(days=5)


def _listed(observed: datetime | None, *, balance: str | None = "10", available: bool = True) -> AccountData:
    return AccountData(
        external_id="mine",
        name="Everyday Checking",
        type="checking",
        balance=None if balance is None else Decimal(balance),
        currency="USD",
        balance_metadata={"observed_at": observed and observed.isoformat(), "value_available": available},
    )


@pytest.mark.parametrize(
    ("account", "allowed", "expected"),
    [
        (_listed(_NOW - timedelta(days=1)), None, _NOW - timedelta(days=1)),
        (_listed(_NOW - timedelta(days=9)), None, _STORED),
        (_listed(None, balance=None), None, _STORED),
        (_listed(_NOW, available=False), None, _STORED),
        (_listed(_NOW), ["another"], _STORED),
    ],
    ids=["newer", "older-than-stored", "no-balance", "unavailable", "not-allowed"],
)
def test_only_a_read_balance_moves_an_accounts_time(
    account: AccountData, allowed: list[str] | None, expected: datetime
) -> None:
    settings: dict[str, object] = {"account_data_at": {"mine": _STORED.isoformat()}}
    if allowed is not None:
        settings["account_allowlist"] = allowed
    connection = BankConnection(settings=settings)

    record_data_times(connection, [account], new_rows=False)

    assert account_data_at(connection, "mine") == expected


@pytest.mark.parametrize("observed", [None, _NOW + timedelta(days=30)], ids=["no-source-time", "future"])
def test_a_time_the_source_cannot_give_is_the_read_itself(observed: datetime | None) -> None:
    connection = BankConnection(settings={})

    record_data_times(connection, [_listed(observed)], new_rows=False)

    stamped = account_data_at(connection, "mine")
    assert stamped is not None
    assert _NOW <= stamped <= datetime.now(UTC)
