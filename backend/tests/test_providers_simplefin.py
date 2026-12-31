"""Unit tests for the SimpleFIN provider.

The bridge is fully fakeable via ``httpx.MockTransport`` — no SimpleFIN
credentials needed, no network. Each test stands up the smallest payload
required and asserts the parse / dispatch behavior we care about.
"""
from __future__ import annotations

import base64
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.providers.base import (
    BankProvider,
    ProviderUnavailableError,
    ProviderUserActionRequired,
    SessionExpiredError,
)
from app.providers.simplefin import (
    SimpleFinProvider,
    _accounts_url_and_auth,
    _build_holding_data,
    _decode_setup_token,
    _epoch_to_date,
)


def _encode_token(url: str) -> str:
    return base64.b64encode(url.encode("utf-8")).decode("ascii")


def _patched_client(handler):
    """Replace SimpleFinProvider._client with one wired to a MockTransport."""

    transport = httpx.MockTransport(handler)

    async def fake_client(self, credentials=None):  # noqa: ANN001
        return httpx.AsyncClient(transport=transport, timeout=30)

    return patch.object(SimpleFinProvider, "_client", fake_client)


# Coverage is affirmative evidence, independent of whether any rows are usable.
def _coverage_payload() -> dict[str, Any]:
    return {"accounts": [{
        "id": "coverage-account", "transactions": [],
        "balance-date": int(datetime.now(timezone.utc).timestamp()) - 60,
    }]}


async def _read_coverage(provider, payload, *, since=None):
    with _patched_client(lambda request: httpx.Response(200, json=payload)):
        return await provider.get_transactions(
            {"access_url": "https://u:p@bridge.example/simplefin"},
            "coverage-account", since=since or datetime.now(timezone.utc).date(),
        )


def test_base_provider_does_not_claim_transaction_coverage():
    getter = BankProvider.transaction_coverage.fget
    assert getter is not None
    assert getter(object()) == {}


async def test_clean_empty_transaction_feed_has_source_coverage():
    provider = SimpleFinProvider()
    payload: Any = _coverage_payload()
    assert await _read_coverage(provider, payload) == []
    coverage = provider.transaction_coverage["coverage-account"]
    today = datetime.now(timezone.utc).date()
    assert coverage.start_date == today - timedelta(days=44)
    assert coverage.end_date == today + timedelta(days=1)
    assert coverage.observed_at == datetime.fromtimestamp(
        payload["accounts"][0]["balance-date"], timezone.utc,
    )
    assert provider.incomplete_account_ids == set()


@pytest.mark.parametrize("shape", [
    "missing-accounts", "null-accounts", "wrong-accounts", "missing-account",
    "duplicate-account", "malformed-account", "missing-transactions",
    "null-transactions", "wrong-transactions", "bad-row", "missing-row-id",
    "bad-row-amount", "bad-row-date", "bad-row-description", "global-errors",
    "global-errlist", "global-auth", "account-errors", "account-errlist",
    "malformed-errlist", "missing-timestamp", "stale-timestamp", "future-timestamp",
    "invalid-timestamp", "bool-timestamp", "overflow-timestamp", "null-payload",
])
async def test_unsafe_transaction_feed_never_claims_coverage(shape):
    provider = SimpleFinProvider()
    payload = _coverage_payload()
    acc = payload["accounts"][0]
    if shape == "missing-accounts":
        del payload["accounts"]
    elif shape == "null-accounts":
        payload["accounts"] = None
    elif shape == "wrong-accounts":
        payload["accounts"] = {"id": "coverage-account"}
    elif shape == "missing-account":
        acc["id"] = "different-account"
    elif shape == "duplicate-account":
        payload["accounts"].append(dict(acc))
    elif shape == "malformed-account":
        payload["accounts"].append(None)
    elif shape == "missing-transactions":
        del acc["transactions"]
    elif shape == "null-transactions":
        acc["transactions"] = None
    elif shape == "wrong-transactions":
        acc["transactions"] = {}
    elif shape.startswith("bad-row") or shape == "missing-row-id":
        row: Any = {"id": "synthetic-txn", "amount": "-8.25", "posted": 1761955200}
        if shape == "bad-row":
            row = None
        elif shape == "missing-row-id":
            del row["id"]
        elif shape == "bad-row-amount":
            row["amount"] = "NaN"
        elif shape == "bad-row-date":
            row["posted"] = "not-a-date"
        else:
            row["description"] = ["wrong-shape"]
        acc["transactions"] = [row]
    elif shape == "global-errors":
        payload["errors"] = ["temporarily unavailable"]
    elif shape in ("global-errlist", "global-auth"):
        payload["errlist"] = [{"code": "con.auth" if shape == "global-auth" else "act.fetch"}]
    elif shape == "account-errors":
        acc["errors"] = ["temporarily unavailable"]
    elif shape == "account-errlist":
        acc["errlist"] = [{"code": "act.fetch"}]
    elif shape == "malformed-errlist":
        payload["errlist"] = [None, "warning"]
    elif shape == "missing-timestamp":
        del acc["balance-date"]
    elif shape == "stale-timestamp":
        acc["balance-date"] -= 49 * 3600
    elif shape == "future-timestamp":
        acc["balance-date"] += 3600
    elif shape == "invalid-timestamp":
        acc["balance-date"] = "yesterday"
    elif shape == "bool-timestamp":
        acc["balance-date"] = True
    elif shape == "overflow-timestamp":
        acc["balance-date"] = 10 ** 30
    else:
        payload = ["not-an-object"]
    assert await _read_coverage(provider, payload) == []
    assert provider.transaction_coverage == {}
    timestamp_only = shape in {
        "missing-timestamp", "stale-timestamp", "future-timestamp",
        "invalid-timestamp", "bool-timestamp", "overflow-timestamp",
    }
    assert provider.incomplete_account_ids == (set() if timestamp_only else {"coverage-account"})


@pytest.mark.parametrize("second_chunk", ["clean", "mixed-revision", "auth", "server", "timeout"])
async def test_transaction_coverage_requires_every_chunk(second_chunk):
    provider = SimpleFinProvider()
    payload = _coverage_payload()
    payload["accounts"][0]["transactions"] = [{
        "id": "synthetic-txn", "amount": "-8.25", "posted": 1761955200,
    }]
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 2:
            if second_chunk == "auth":
                return httpx.Response(403)
            if second_chunk == "server":
                return httpx.Response(503)
            if second_chunk == "timeout":
                raise httpx.ReadTimeout("synthetic timeout", request=request)
            if second_chunk == "mixed-revision":
                payload["accounts"][0]["balance-date"] += 1
        return httpx.Response(200, json=payload)

    since = datetime.now(timezone.utc).date() - timedelta(days=80)
    with _patched_client(handler):
        request = provider.get_transactions(
            {"access_url": "https://u:p@bridge.example/simplefin"},
            "coverage-account", since=since,
        )
        if second_chunk in ("server", "timeout"):
            with pytest.raises(ProviderUnavailableError):
                await request
        else:
            assert len(await request) == 1  # retained and deduplicated across chunks
    assert len(calls) == 2
    if second_chunk == "clean":
        coverage = provider.transaction_coverage["coverage-account"]
        assert coverage.start_date == since
        assert coverage.end_date == datetime.now(timezone.utc).date() + timedelta(days=1)
        assert provider.incomplete_account_ids == set()
    else:
        assert provider.transaction_coverage == {}
        assert provider.incomplete_account_ids == (
            set() if second_chunk == "mixed-revision" else {"coverage-account"}
        )


async def test_reused_provider_clears_coverage_and_recovers_incomplete_flag():
    provider = SimpleFinProvider()
    await _read_coverage(provider, _coverage_payload())
    assert provider.transaction_coverage
    await _read_coverage(provider, {"accounts": []})
    assert provider.transaction_coverage == {}
    assert provider.incomplete_account_ids == {"coverage-account"}
    await _read_coverage(provider, _coverage_payload())
    assert provider.transaction_coverage
    assert provider.incomplete_account_ids == set()


async def test_complete_stale_retry_clears_incomplete_without_claiming_coverage():
    provider = SimpleFinProvider()
    await _read_coverage(provider, {"accounts": []})
    assert provider.incomplete_account_ids == {"coverage-account"}
    payload = _coverage_payload()
    payload["accounts"][0]["balance-date"] -= 49 * 3600
    payload["accounts"][0]["transactions"] = [{
        "id": "synthetic-txn", "amount": "-8.25", "posted": 1761955200,
    }]
    assert len(await _read_coverage(provider, payload)) == 1
    assert provider.incomplete_account_ids == set()
    assert provider.transaction_coverage == {}


@pytest.mark.parametrize("status", [403, 503])
async def test_reused_provider_clears_coverage_before_failed_retry(status):
    provider = SimpleFinProvider()
    await _read_coverage(provider, _coverage_payload())
    assert provider.transaction_coverage
    with _patched_client(lambda request: httpx.Response(status)):
        request = provider.get_transactions(
            {"access_url": "https://u:p@bridge.example/simplefin"}, "coverage-account",
        )
        if status == 503:
            with pytest.raises(ProviderUnavailableError):
                await request
        else:
            assert await request == []
    assert provider.transaction_coverage == {}
    assert provider.incomplete_account_ids == {"coverage-account"}


async def test_coverage_is_only_for_the_current_account_invocation():
    provider = SimpleFinProvider()
    payload = _coverage_payload()
    await _read_coverage(provider, payload)
    assert "coverage-account" in provider.transaction_coverage
    payload["accounts"][0]["id"] = "second-account"
    with _patched_client(lambda request: httpx.Response(200, json=payload)):
        await provider.get_transactions(
            {"access_url": "https://u:p@bridge.example/simplefin"},
            "second-account", since=datetime.now(timezone.utc).date(),
        )
    assert set(provider.transaction_coverage) == {"second-account"}


async def test_malformed_row_does_not_discard_usable_rows_or_claim_coverage():
    provider = SimpleFinProvider()
    payload = _coverage_payload()
    payload["accounts"][0]["transactions"] = [
        {"id": "synthetic-txn", "amount": "-8.25", "posted": 1761955200},
        {"id": "bad-txn", "amount": "invalid", "posted": 1761955200},
    ]
    assert len(await _read_coverage(provider, payload)) == 1
    assert provider.transaction_coverage == {}
    assert provider.incomplete_account_ids == {"coverage-account"}


@pytest.mark.parametrize("pending", ["false", "true", 0, 1, None, [], {}])
async def test_malformed_pending_flag_is_not_imported_or_covered(pending):
    provider = SimpleFinProvider()
    payload = _coverage_payload()
    payload["accounts"][0]["transactions"] = [{
        "id": "synthetic-txn", "amount": "-8.25", "posted": 1761955200,
        "pending": pending,
    }]
    assert await _read_coverage(provider, payload) == []
    assert provider.transaction_coverage == {}
    assert provider.incomplete_account_ids == {"coverage-account"}


@pytest.mark.parametrize("pending, status", [(False, "posted"), (True, "pending")])
async def test_boolean_pending_flag_is_imported_and_covered(pending, status):
    provider = SimpleFinProvider()
    payload = _coverage_payload()
    payload["accounts"][0]["transactions"] = [{
        "id": "synthetic-txn", "amount": "-8.25", "posted": 1761955200,
        "pending": pending,
    }]
    transactions = await _read_coverage(provider, payload)
    assert [txn.status for txn in transactions] == [status]
    assert set(provider.transaction_coverage) == {"coverage-account"}
    assert provider.incomplete_account_ids == set()


async def test_ancient_sync_cursor_is_bounded_to_one_year_of_coverage():
    provider = SimpleFinProvider()
    payload = _coverage_payload()
    today = datetime.now(timezone.utc).date()
    calls = []

    def handler(request):
        calls.append((
            int(request.url.params["start-date"]),
            int(request.url.params["end-date"]),
        ))
        return httpx.Response(200, json=payload)

    with _patched_client(handler):
        assert await provider.get_transactions(
            {"access_url": "https://u:p@bridge.example/simplefin"},
            "coverage-account", since=today - timedelta(days=3650),
        ) == []
    coverage = provider.transaction_coverage["coverage-account"]
    assert coverage.start_date == today - timedelta(days=365)
    assert coverage.end_date == today + timedelta(days=1)
    assert len(calls) == 9  # 366 inclusive days, at most 45 per request
    assert datetime.fromtimestamp(calls[0][0], timezone.utc).date() == coverage.start_date
    assert datetime.fromtimestamp(calls[-1][1], timezone.utc).date() == coverage.end_date
    assert all(0 < end - start <= 45 * 86400 for start, end in calls)
    assert all(left[1] == right[0] for left, right in zip(calls, calls[1:]))


# ----- pure helpers -----------------------------------------------------------


def test_decode_setup_token_round_trips():
    raw = _encode_token("https://bridge.simplefin.org/simplefin/claim/abc123")
    assert (
        _decode_setup_token(raw)
        == "https://bridge.simplefin.org/simplefin/claim/abc123"
    )


def test_decode_setup_token_strips_whitespace_and_repads():
    raw = _encode_token("https://bridge.simplefin.org/simplefin/claim/xyz")
    # Strip padding to simulate a copy-pasted token, surround with whitespace.
    sloppy = "  " + raw.rstrip("=") + "\n  "
    assert "claim/xyz" in _decode_setup_token(sloppy)


def test_decode_setup_token_rejects_empty():
    with pytest.raises(ValueError):
        _decode_setup_token("   ")


def test_decode_setup_token_rejects_non_url():
    with pytest.raises(ValueError):
        _decode_setup_token(_encode_token("ftp://nope.example"))


def test_decode_setup_token_rejects_garbage():
    with pytest.raises(ValueError):
        _decode_setup_token("this-is-not-base64!!!@@@")


def test_epoch_to_date_handles_unset():
    assert _epoch_to_date(None) is None
    assert _epoch_to_date("") is None
    assert _epoch_to_date(0) is None


def test_epoch_to_date_parses_seconds():
    assert _epoch_to_date(1672531200) == date(2023, 1, 1)


def test_accounts_url_and_auth_strips_userinfo():
    url, auth = _accounts_url_and_auth("https://u:p@bridge.example/simplefin")
    assert url == "https://bridge.example/simplefin/accounts"
    assert auth == ("u", "p")


# ----- claim flow -------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_oauth_callback_claims_and_parses_accounts():
    """Token paste → claim → first /accounts → ConnectionData."""

    state = {"step": "claim"}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["step"] == "claim":
            assert request.method == "POST"
            assert request.url.path.endswith("/simplefin/claim/demo")
            state["step"] = "accounts"
            return httpx.Response(200, text="https://u:p@bridge.example/simplefin")
        # /accounts request
        assert request.method == "GET"
        assert request.url.path == "/simplefin/accounts"
        return httpx.Response(
            200,
            json={
                "errlist": [],
                "connections": [
                    {"conn_id": "CON-1", "name": "Demo Bank"}
                ],
                "accounts": [
                    {
                        "id": "acc-1",
                        "name": "Checking",
                        "currency": "USD",
                        "balance": "1234.56",
                        "conn_id": "CON-1",
                        "transactions": [],
                        "holdings": [],
                    }
                ],
            },
        )

    provider = SimpleFinProvider()
    token = _encode_token("https://bridge.example/simplefin/claim/demo")
    with _patched_client(handler):
        conn = await provider.handle_oauth_callback(token)

    assert conn.external_id == "CON-1"
    assert conn.institution_name == "Demo Bank"
    assert "access_url_enc" in conn.credentials
    # The plaintext URL must never end up in credentials.
    assert "u:p@" not in str(conn.credentials.get("access_url_enc"))
    assert len(conn.accounts) == 1
    acc = conn.accounts[0]
    assert acc.external_id == "acc-1"
    assert acc.balance == Decimal("1234.56")
    assert acc.currency == "USD"


@pytest.mark.asyncio
async def test_handle_oauth_callback_403_signals_reused_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="token already used")

    provider = SimpleFinProvider()
    token = _encode_token("https://bridge.example/simplefin/claim/demo")
    with _patched_client(handler):
        with pytest.raises(ProviderUserActionRequired) as exc:
            await provider.handle_oauth_callback(token)
    assert exc.value.code == "setup_token_used"


@pytest.mark.asyncio
async def test_claim_auth_errlist_soft_warning_keeps_healthy_accounts(caplog):
    """A con.auth warning for one institution must not sink a claim whose
    payload still carries usable accounts from the other institutions. The
    second half pins the other direction: with no accounts at all the same
    warning still hard-fails the claim."""
    import logging as stdlogging

    def make_handler(accounts: list):
        state = {"step": "claim"}

        def handler(request: httpx.Request) -> httpx.Response:
            if state["step"] == "claim":
                state["step"] = "accounts"
                return httpx.Response(200, text="https://u:p@bridge.example/simplefin")
            return httpx.Response(
                200,
                json={
                    "errlist": [
                        {"code": "con.auth", "msg": "Institution A auth required", "conn_id": "INST-A"}
                    ],
                    "connections": [
                        {"conn_id": "INST-A", "name": "Institution A"},
                        {"conn_id": "INST-B", "name": "Institution B"},
                    ],
                    "accounts": accounts,
                },
            )

        return handler

    healthy_account = {
        "id": "acc-healthy",
        "name": "Healthy Checking",
        "currency": "USD",
        "balance": "42.00",
        "conn_id": "INST-B",
        "transactions": [],
        "holdings": [],
    }

    provider = SimpleFinProvider()
    token = _encode_token("https://bridge.example/simplefin/claim/demo")
    with caplog.at_level(stdlogging.WARNING, logger="app.providers.simplefin"), _patched_client(make_handler([healthy_account])):
        conn = await provider.handle_oauth_callback(token)
    assert [acc.external_id for acc in conn.accounts] == ["acc-healthy"]
    assert any("con.auth" in rec.getMessage() for rec in caplog.records)

    provider = SimpleFinProvider()
    token = _encode_token("https://bridge.example/simplefin/claim/demo")
    with _patched_client(make_handler([])):
        with pytest.raises(ProviderUserActionRequired) as exc:
            await provider.handle_oauth_callback(token)
    assert exc.value.code == "credentials_invalid"


# ----- error mapping ----------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_errlist_raises_user_action_required():
    """SimpleFIN ``con.auth`` / ``gen.auth`` → user must regenerate the token."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "errlist": [
                    {"code": "con.auth", "msg": "Authentication failed", "conn_id": "C"}
                ],
                "accounts": [],
            },
        )

    creds = {"access_url_enc": None, "access_url": "https://u:p@bridge.example/simplefin"}
    provider = SimpleFinProvider()
    with _patched_client(handler):
        with pytest.raises(ProviderUserActionRequired) as exc:
            await provider.get_accounts(creds)
    assert exc.value.code == "credentials_invalid"


@pytest.mark.asyncio
async def test_auth_errlist_with_usable_accounts_is_soft_warning(caplog):
    """A stale SimpleFIN sub-connection must not block healthy accounts."""
    import logging as stdlogging

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "errlist": [
                    {"code": "con.auth", "msg": "Apple Card auth required", "conn_id": "APPLE"}
                ],
                "accounts": [
                    {
                        "id": "acc-healthy",
                        "name": "Healthy Checking",
                        "currency": "USD",
                        "balance": "42.00",
                    }
                ],
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    provider = SimpleFinProvider()
    with caplog.at_level(stdlogging.WARNING, logger="app.providers.simplefin"), _patched_client(handler):
        accounts = await provider.get_accounts(creds)

    assert [acc.external_id for acc in accounts] == ["acc-healthy"]
    assert any("con.auth" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_act_failed_is_soft_warning(caplog):
    """``act.failed`` is transient — keep going, just log."""
    import logging as stdlogging

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "errlist": [
                    {"code": "act.failed", "msg": "transient", "account_id": "X"}
                ],
                "accounts": [
                    {
                        "id": "acc-1",
                        "name": "Checking",
                        "currency": "USD",
                        "balance": "10.00",
                    }
                ],
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    provider = SimpleFinProvider()
    with caplog.at_level(stdlogging.WARNING, logger="app.providers.simplefin"), _patched_client(handler):
        accounts = await provider.get_accounts(creds)
    assert len(accounts) == 1
    assert any("act.failed" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_401_response_signals_credentials_invalid():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="nope")

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        with pytest.raises(ProviderUserActionRequired):
            await SimpleFinProvider().get_accounts(creds)


@pytest.mark.asyncio
async def test_accounts_request_moves_url_userinfo_to_auth_header():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.userinfo == b""
        assert "authorization" in request.headers
        return httpx.Response(200, json={"accounts": []})

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        await SimpleFinProvider().get_accounts(creds)


@pytest.mark.asyncio
async def test_missing_access_url_raises_session_expired():
    with pytest.raises(SessionExpiredError):
        await SimpleFinProvider().get_accounts({})


@pytest.mark.asyncio
async def test_get_transactions_auth_errlist_with_requested_account_is_soft_warning(caplog):
    """A top-level auth warning must not block requested-account transactions."""
    import logging as stdlogging

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("account") == "acc-healthy"
        return httpx.Response(
            200,
            json={
                "errlist": [
                    {"code": "con.auth", "msg": "Apple Card auth required", "conn_id": "APPLE"}
                ],
                "accounts": [
                    {
                        "id": "acc-healthy",
                        "transactions": [
                            {
                                "id": "tx-healthy",
                                "amount": "-12.34",
                                "posted": 1672531200,
                                "description": "Coffee",
                            }
                        ],
                    }
                ],
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with caplog.at_level(stdlogging.WARNING, logger="app.providers.simplefin"), _patched_client(handler):
        txns = await SimpleFinProvider().get_transactions(
            creds, "acc-healthy", since=date(2023, 1, 1)
        )

    assert [txn.external_id for txn in txns] == ["tx-healthy"]
    assert any("con.auth" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_get_transactions_expired_account_soft_skips_and_flags_reauth(caplog):
    """A per-account auth expiry must skip the account, not abort (issue #1077).

    The bridge answers a per-account query for an expired sub-connection
    with no accounts plus a ``con.auth`` errlist entry. The provider
    records the warning for the sync layer and returns what it has (nothing
    for this account) instead of raising, so the rest of the connection
    keeps syncing and the connection stays flagged for reauthorization.
    """
    import logging as stdlogging

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("account") == "acc-expired"
        return httpx.Response(
            200,
            json={
                "errlist": [
                    {"code": "con.auth", "msg": "Authentication required", "conn_id": "C-B"}
                ],
                "accounts": [],
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    provider = SimpleFinProvider()
    with caplog.at_level(stdlogging.WARNING, logger="app.providers.simplefin"), _patched_client(handler):
        txns = await provider.get_transactions(creds, "acc-expired", since=date(2026, 9, 1))

    assert txns == []
    assert [w["code"] for w in provider.action_required_warnings] == ["con.auth"]
    assert provider.incomplete_account_ids == {"acc-expired"}
    assert any("reauthorization" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_get_transactions_http_refusal_soft_skips_and_flags_reauth(caplog):
    """An HTTP refusal of the per-account query must skip, not abort (issue #1077)."""
    import logging as stdlogging

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("account") == "acc-expired"
        return httpx.Response(403, text="authentication required")

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    provider = SimpleFinProvider()
    with caplog.at_level(stdlogging.WARNING, logger="app.providers.simplefin"), _patched_client(handler):
        txns = await provider.get_transactions(creds, "acc-expired", since=date(2026, 9, 1))

    assert txns == []
    assert [w["code"] for w in provider.action_required_warnings] == ["credentials_invalid"]
    assert provider.incomplete_account_ids == {"acc-expired"}
    assert any("refused" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_get_transactions_refusal_after_first_chunk_marks_fetch_incomplete():
    """A refusal on a later window chunk keeps the earlier chunk's rows but
    marks the account's fetch as incomplete, so the sync layer does not
    treat the partial result as everything the bridge still has."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params.get("start-date"))
        if len(calls) == 1:
            return httpx.Response(200, json={
                "errlist": [],
                "accounts": [{
                    "id": "acc-1", "currency": "USD", "balance": "10.00",
                    "transactions": [{
                        "id": "tx-early", "posted": 1767225600,
                        "amount": "-5.00", "description": "EARLY ROW",
                    }],
                }],
            })
        return httpx.Response(403, text="authentication required")

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    provider = SimpleFinProvider()
    with _patched_client(handler):
        txns = await provider.get_transactions(
            creds, "acc-1", since=date.today() - timedelta(days=150)
        )

    assert len(calls) == 2
    assert [t.external_id for t in txns] == ["tx-early"]
    assert provider.incomplete_account_ids == {"acc-1"}


# ----- transactions -----------------------------------------------------------


@pytest.mark.asyncio
async def test_get_transactions_filters_by_account_and_parses_signs():
    """Negative amount → debit; positive → credit."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/simplefin/accounts"
        assert "u:p@" not in str(request.url)
        assert request.headers["authorization"].startswith("Basic ")
        # We always request a specific account
        assert request.url.params.get("account") == "acc-1"
        assert request.url.params.get("pending") == "1"
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "id": "acc-1",
                        "currency": "USD",
                        "balance": "0",
                        "transactions": [
                            {
                                "id": "t1",
                                "amount": "-12.34",
                                "posted": 1672531200,  # 2023-01-01 UTC
                                "description": "Coffee",
                                "payee": "Cafe",
                            },
                            {
                                "id": "t2",
                                "amount": "100.00",
                                "posted": 1672617600,  # 2023-01-02 UTC
                                "description": "Payroll",
                                "pending": True,
                            },
                        ],
                    },
                    {  # noise — a different account in the same response
                        "id": "acc-2",
                        "transactions": [
                            {"id": "tX", "amount": "5", "posted": 1672531200},
                        ],
                    },
                ]
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    provider = SimpleFinProvider()
    with _patched_client(handler):
        txns = await provider.get_transactions(
            creds, "acc-1", since=date(2023, 1, 1)
        )
    by_id = {t.external_id: t for t in txns}
    assert set(by_id) == {"t1", "t2"}
    assert by_id["t1"].type == "debit"
    assert by_id["t1"].amount == Decimal("12.34")
    assert by_id["t1"].status == "posted"
    assert by_id["t2"].status == "pending"
    assert by_id["t2"].type == "credit"


@pytest.mark.asyncio
async def test_get_transactions_uses_transacted_at_when_posted_zero():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "id": "acc-1",
                        "transactions": [
                            {
                                "id": "t1",
                                "amount": "-12.34",
                                "posted": 0,
                                "transacted_at": 1672617600,
                                "description": "Coffee",
                            },
                        ],
                    },
                ]
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        txns = await SimpleFinProvider().get_transactions(
            creds, "acc-1", since=date(2023, 1, 1)
        )

    assert txns[0].date == date(2023, 1, 2)


@pytest.mark.asyncio
async def test_get_transactions_chunks_long_windows():
    """Long history uses contiguous requests within the recommended range."""

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (
                request.url.params.get("start-date", ""),
                request.url.params.get("end-date", ""),
            )
        )
        return httpx.Response(
            200, json={"accounts": [{"id": "acc-1", "transactions": []}]}
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    today = date.today()
    long_ago = today - timedelta(days=200)
    with _patched_client(handler):
        await SimpleFinProvider().get_transactions(creds, "acc-1", since=long_ago)
    assert len(calls) == 5  # 201 days including today, in 45-day chunks
    for start, end in calls:
        assert 0 < int(end) - int(start) <= 45 * 24 * 60 * 60
    assert all(left[1] == right[0] for left, right in zip(calls, calls[1:]))


@pytest.mark.asyncio
async def test_get_transactions_followup_rewinds_one_valid_full_window():
    calls: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((
            int(request.url.params["start-date"]),
            int(request.url.params["end-date"]),
        ))
        return httpx.Response(
            200, json={"accounts": [{"id": "acc-1", "transactions": []}]}
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        await SimpleFinProvider().get_transactions(
            creds, "acc-1", since=date.today() - timedelta(days=14)
        )

    assert len(calls) == 1
    assert calls[0][1] - calls[0][0] == 45 * 24 * 60 * 60


# ----- holding mapping (pure) -------------------------------------------------


def test_build_holding_data_maps_a_full_row():
    holding = _build_holding_data(
        {
            "id": "h-1",
            "description": "Apple",
            "symbol": "AAPL",
            "currency": "EUR",
            "market_value": "105884.80",
            "shares": "550.0",
            "purchase_price": "0.10",
            "cost_basis": "55.00",
            "created": 1735689600,
            "isin": "US0378331005",
        },
        "USD",
        "acc-1",
    )
    assert holding is not None
    assert holding.external_id == "h-1"
    assert holding.name == "Apple"
    assert holding.currency == "EUR"
    assert holding.ticker == "AAPL"
    assert holding.current_value == Decimal("105884.80")
    assert holding.quantity == Decimal("550.0")
    assert holding.unit_price == Decimal("105884.80") / Decimal("550.0")
    # purchase_price is a total on our side: cost_basis, not the 0.10 per share.
    assert holding.purchase_price == Decimal("55.00")
    assert holding.isin == "US0378331005"
    assert holding.account_external_id == "acc-1"
    assert (holding.metadata or {}).get("cost_basis") == "55.00"


def test_build_holding_data_drops_a_row_with_no_market_value():
    assert _build_holding_data({"id": "h-2", "shares": "1"}, "USD", "acc-1") is None


def test_build_holding_data_drops_a_row_with_no_id():
    assert _build_holding_data({"market_value": "10.00"}, "USD", "acc-1") is None


def test_build_holding_data_promotes_the_symbol_to_a_ticker():
    holding = _build_holding_data(
        {"id": "h-8", "symbol": " aapl ", "market_value": "10.00"}, "USD", "acc-1"
    )
    assert holding is not None
    assert holding.ticker == "AAPL"
    assert (holding.metadata or {}).get("symbol") == " aapl "


def test_build_holding_data_falls_back_to_the_account_currency():
    """A crypto ticker in `currency` overflows a VARCHAR(3) — the account wins."""
    holding = _build_holding_data(
        {"id": "h-3", "symbol": "doge", "currency": "DOGECOIN", "market_value": "10.00"},
        "USD",
        "acc-1",
    )
    assert holding is not None
    assert holding.currency == "USD"
    assert holding.ticker == "DOGE"


def test_build_holding_data_leaves_the_acquisition_date_unset():
    """`created` is the aggregator's first sighting, never an acquisition date."""
    holding = _build_holding_data(
        {"id": "h-4", "market_value": "10.00", "created": 1735689600},
        "USD",
        "acc-1",
    )
    assert holding is not None
    assert holding.purchase_date is None


def test_build_holding_data_treats_a_zero_cost_basis_as_missing():
    holding = _build_holding_data(
        {"id": "h-5", "market_value": "90.00", "shares": "3", "cost_basis": "0.00"},
        "USD",
        "acc-1",
    )
    assert holding is not None
    assert holding.purchase_price is None


def test_build_holding_data_names_a_row_by_symbol_then_id():
    by_symbol = _build_holding_data(
        {"id": "h-6", "symbol": "VTI", "market_value": "10.00"}, "USD", None
    )
    bare = _build_holding_data({"id": "h-7", "market_value": "10.00"}, "USD", None)
    assert by_symbol is not None and bare is not None
    assert by_symbol.name == "VTI"
    assert bare.name == "h-7"
    assert bare.account_external_id is None


# ----- holdings ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_holdings_parses_investment_data():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "id": "acc-1",
                        "currency": "USD",
                        "holdings": [
                            {
                                "id": "h-1",
                                "description": "Apple",
                                "symbol": "AAPL",
                                "market_value": "105884.80",
                                "shares": "550.0",
                                "purchase_price": "0.10",
                                "cost_basis": "55.00",
                                "created": 1735689600,
                            },
                            {  # no market value → dropped
                                "id": "h-2",
                                "description": "Mystery",
                                "shares": "1",
                            },
                            {  # per-share price but no cost basis
                                "id": "h-3",
                                "description": "Tesla",
                                "market_value": "200.00",
                                "shares": "2",
                                "purchase_price": "50.00",
                            },
                            {  # bridge sends 0.00 when it has no cost basis
                                "id": "h-4",
                                "description": "Coca-Cola",
                                "market_value": "90.00",
                                "shares": "3",
                                "purchase_price": "17.72",
                                "cost_basis": "0.00",
                            },
                        ],
                    }
                ]
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        holdings = await SimpleFinProvider().get_holdings(creds)
    assert len(holdings) == 3
    h = holdings[0]
    assert h.external_id == "h-1"
    assert h.current_value == Decimal("105884.80")
    assert h.quantity == Decimal("550.0")
    assert (h.metadata or {}).get("symbol") == "AAPL"
    # Also promoted to the dedicated column, not just the metadata blob.
    assert h.ticker == "AAPL"
    # SimpleFIN nests holdings under their account, so the link is known.
    assert h.account_external_id == "acc-1"
    # `created` is when the aggregator first saw the holding. SimpleFIN gives
    # no acquisition date, so the holding must carry none.
    assert h.purchase_date is None
    # purchase_price is a total on our side: cost_basis, not the 0.10 per share.
    assert h.purchase_price == Decimal("55.00")
    # No cost_basis reported → no total, rather than the per-share price.
    assert holdings[1].external_id == "h-3"
    assert holdings[1].purchase_price is None
    # A 0.00 cost basis is the bridge saying it has none, not a free position.
    assert holdings[2].external_id == "h-4"
    assert holdings[2].purchase_price is None


@pytest.mark.asyncio
async def test_get_accounts_reports_holdings_presence():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "id": "acc-1",
                        "name": "Brokerage",
                        "currency": "USD",
                        "balance": "10.00",
                        "holdings": [{"id": "h-1", "market_value": "10.00"}],
                    },
                    {
                        "id": "acc-2",
                        "name": "Checking",
                        "currency": "USD",
                        "balance": "5.00",
                        "holdings": [],
                    },
                    {
                        "id": "acc-3",
                        "name": "Savings",
                        "currency": "USD",
                        "balance": "5.00",
                    },
                ]
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        accounts = await SimpleFinProvider().get_accounts(creds)
    assert [a.has_holdings for a in accounts] == [True, False, False]


@pytest.mark.asyncio
async def test_get_holdings_crypto_ticker_currency_falls_back_to_account_currency():
    """A connector-supplied ticker like ``DOGE`` isn't an ISO currency code.

    ``HoldingData.currency`` maps to a ``VARCHAR(3)`` DB column — writing a
    4-letter ticker there overflows and used to crash the entire sync for
    the account (see issue #448). It should fall back to the account's
    currency instead.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "id": "acc-1",
                        "currency": "USD",
                        "holdings": [
                            {
                                "id": "h-crypto",
                                "description": "Dogecoin",
                                "symbol": "DOGE",
                                "currency": "DOGE",
                                "market_value": "42.00",
                                "shares": "100",
                            },
                        ],
                    }
                ]
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        holdings = await SimpleFinProvider().get_holdings(creds)
    assert len(holdings) == 1
    assert holdings[0].currency == "USD"
    # The ticker itself belongs in the dedicated 32-char column, not in
    # `currency` — that's the pairing issue #448 asks for.
    assert holdings[0].ticker == "DOGE"


@pytest.mark.parametrize(
    ("account_currency", "expected"),
    [("usd", "USD"), ("https://www.example.com/flight-miles.json", "USD"), (None, "USD")],
)
@pytest.mark.asyncio
async def test_get_holdings_without_a_currency_takes_the_stored_account_currency(
    account_currency, expected
):
    """A holding without its own currency takes its account's, as the
    account is stored. The sync matches the two exactly before deducting the
    holding from the balance, so a raw ``"usd"`` here counted the portfolio
    twice (issue #343), and a custom-currency URL would overflow
    ``assets.currency``."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "id": "acc-1",
                        "currency": account_currency,
                        "balance": "500.00",
                        "holdings": [
                            {"id": "h-1", "symbol": "IVV", "market_value": "300.00"},
                        ],
                    }
                ]
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        provider = SimpleFinProvider()
        accounts = await provider.get_accounts(creds)
        holdings = await provider.get_holdings(creds)
    assert accounts[0].currency == expected
    assert holdings[0].currency == expected
    assert accounts[0].auto_invested_balance == Decimal("300.00")


@pytest.mark.asyncio
async def test_get_accounts_non_iso_currency_falls_back_to_usd():
    """The same connector quirk on an *account* would overflow accounts.currency.

    Accounts are upserted before holdings during a sync, so an unguarded
    account currency crashes the connection before the holdings guard is
    ever reached.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "id": "acc-1",
                        "name": "Crypto Wallet",
                        "currency": "DOGE",
                        "balance": "10.00",
                        "transactions": [],
                    }
                ]
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        accounts = await SimpleFinProvider().get_accounts(creds)
    assert accounts[0].currency == "USD"


def test_build_transaction_non_iso_currency_is_none():
    """A bogus transaction currency resolves to None, not a bad 3-char write.

    The sync layer reads `txn_data.currency or acc_data.currency or
    user_currency`, so None correctly defers to the account's currency.
    """
    raw = {
        "id": "t1",
        "amount": "-1.00",
        "posted": 1672531200,
        "currency": "DOGE",
        "description": "buy",
    }
    txn = SimpleFinProvider._build_transaction(raw, "description")
    assert txn is not None
    assert txn.currency is None
    # A real ISO code still passes through, normalized.
    ok = SimpleFinProvider._build_transaction({**raw, "currency": "eur"}, "description")
    assert ok is not None
    assert ok.currency == "EUR"


# ----- misc -------------------------------------------------------------------


def test_flow_type_is_token():
    p = SimpleFinProvider()
    assert p.flow_type == "token"
    assert p.name == "simplefin"


def test_get_oauth_url_raises_for_token_flow():
    with pytest.raises(NotImplementedError):
        SimpleFinProvider().get_oauth_url("https://x", "state")


# ----- multi-institution payloads (issue #345) --------------------------------


def test_parse_accounts_maps_each_account_to_its_own_institution():
    """connections[] entries are matched to accounts by conn_id, so a Setup
    Token spanning several institutions labels each account with its own."""
    payload = {
        "connections": [
            {"conn_id": "CON-1", "name": "First Bank", "org_url": "https://first.example"},
            {"conn_id": "CON-2", "name": "Second Brokerage", "org_url": "https://second.example"},
        ],
        "accounts": [
            {"id": "a1", "name": "Checking", "currency": "USD", "balance": "10", "conn_id": "CON-1"},
            {"id": "a2", "name": "IRA", "currency": "USD", "balance": "20", "conn_id": "CON-2"},
            {"id": "a3", "name": "Orphan", "currency": "USD", "balance": "30"},
        ],
    }

    institution_name, accounts = SimpleFinProvider._parse_accounts(payload)

    # Connection-level name keeps the previous first-entry behavior.
    assert institution_name == "First Bank"
    by_id = {a.external_id: a for a in accounts}
    assert by_id["a1"].institution_name == "First Bank"
    assert by_id["a1"].institution_external_id == "CON-1"
    assert "first.example" in (by_id["a1"].institution_logo_url or "")
    assert by_id["a2"].institution_name == "Second Brokerage"
    assert by_id["a2"].institution_external_id == "CON-2"
    assert "second.example" in (by_id["a2"].institution_logo_url or "")
    # No conn_id → no per-account institution; serialize falls back to the connection.
    assert by_id["a3"].institution_name is None
    assert by_id["a3"].institution_external_id is None
    assert by_id["a3"].institution_logo_url is None


def test_parse_accounts_connection_without_name_or_url_is_harmless():
    """A nameless connections[] entry is skipped; a named one without a URL
    yields a name but no logo."""
    payload = {
        "connections": [
            {"conn_id": "CON-1"},
            {"conn_id": "CON-2", "name": "Bare Bank"},
        ],
        "accounts": [
            {"id": "a1", "name": "A", "currency": "USD", "balance": "1", "conn_id": "CON-1"},
            {"id": "a2", "name": "B", "currency": "USD", "balance": "2", "conn_id": "CON-2"},
        ],
    }

    _, accounts = SimpleFinProvider._parse_accounts(payload)
    by_id = {a.external_id: a for a in accounts}
    assert by_id["a1"].institution_name is None
    assert by_id["a2"].institution_name == "Bare Bank"
    assert by_id["a2"].institution_logo_url is None


def test_parse_accounts_falls_back_to_account_org_object():
    """Spec-style servers attach an ``org`` object per account instead of a
    top-level connections[]; the feature still works there (review on #654)."""
    payload = {
        "accounts": [
            {
                "id": "a1", "name": "Checking", "currency": "USD", "balance": "10",
                "org": {"name": "Org Bank", "domain": "orgbank.example", "id": "ORG-1"},
            },
            {
                "id": "a2", "name": "Savings", "currency": "USD", "balance": "20",
                "org": {"domain": "nameless.example"},
            },
        ],
    }

    _, accounts = SimpleFinProvider._parse_accounts(payload)
    by_id = {a.external_id: a for a in accounts}
    assert by_id["a1"].institution_name == "Org Bank"
    assert by_id["a1"].institution_external_id == "ORG-1"
    assert "orgbank.example" in (by_id["a1"].institution_logo_url or "")
    # A nameless org still identifies the bank by domain.
    assert by_id["a2"].institution_name == "nameless.example"
    assert by_id["a2"].institution_external_id == "nameless.example"
    assert "nameless.example" in (by_id["a2"].institution_logo_url or "")


@pytest.mark.asyncio
async def test_get_holdings_carries_the_owning_account():
    """Each holding is stamped with its owning account so the sync can build
    one wallet per investment account (issue #345)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "id": "acc-1",
                        "name": "Employer 401(k)",
                        "currency": "USD",
                        "holdings": [
                            {"id": "h-1", "description": "Apple", "symbol": "AAPL",
                             "market_value": "10.00", "shares": "1"},
                        ],
                    },
                    {
                        "id": "acc-2",
                        "name": "Rollover IRA",
                        "currency": "USD",
                        "holdings": [
                            {"id": "h-2", "description": "Bonds", "symbol": "BND",
                             "market_value": "5.00", "shares": "1"},
                        ],
                    },
                ],
            },
        )

    creds = {"access_url": "https://u:p@bridge.example/simplefin"}
    with _patched_client(handler):
        holdings = await SimpleFinProvider().get_holdings(creds)
    by_id = {h.external_id: h for h in holdings}
    assert by_id["h-1"].account_external_id == "acc-1"
    assert by_id["h-1"].account_name == "Employer 401(k)"
    assert by_id["h-2"].account_external_id == "acc-2"
    assert by_id["h-2"].account_name == "Rollover IRA"


# --- Brokerage balance vs. positions (issue #343) -------------------------


def _brokerage_payload(**account_overrides):
    account = {
        "id": "brk-1", "name": "Brokerage", "currency": "USD", "balance": "1057.20",
        "holdings": [
            {"id": "h-1", "symbol": "MPC", "description": "Marathon Petroleum",
             "currency": "USD", "shares": "1.011168", "market_value": "425.96"},
            {"id": "h-2", "symbol": "BP", "description": "BP PLC",
             "currency": "USD", "shares": "3.106678", "market_value": "147.64"},
        ],
    }
    account.update(account_overrides)
    return {"accounts": [account]}


def test_parse_accounts_reports_positions_value_as_auto_invested():
    """A SimpleFIN brokerage's balance is the whole portfolio and its
    positions arrive as holdings, so the positions' value is the part the
    sync may subtract once those holdings are counted as assets."""
    _, accounts = SimpleFinProvider._parse_accounts(_brokerage_payload())
    assert accounts[0].balance == Decimal("1057.20")
    assert accounts[0].auto_invested_balance == Decimal("573.60")


def test_parse_accounts_without_holdings_reports_nothing_to_deduct():
    _, accounts = SimpleFinProvider._parse_accounts(
        {"accounts": [{"id": "chk", "name": "Checking", "currency": "USD", "balance": "889.92"}]}
    )
    assert accounts[0].auto_invested_balance == Decimal("0")


def test_parse_accounts_does_not_clamp_positions_to_the_balance():
    """Positions worth more than the balance mean a margin debit. The full
    positions value is reported so the sync stores the negative cash
    residual, which the reports count as the liability; clamping would
    overstate net worth by the debt."""
    for balance in ("400", "0"):
        _, accounts = SimpleFinProvider._parse_accounts(_brokerage_payload(balance=balance))
        assert accounts[0].auto_invested_balance == Decimal("573.60"), balance


def test_parse_accounts_ignores_malformed_holdings_entries():
    """A null or non-object entry in holdings must not abort the accounts
    sync; get_holdings skips it too, so nothing is counted for it."""
    payload = _brokerage_payload(holdings=[
        None,
        "not-a-holding",
        {"id": "h-ok", "symbol": "OK", "currency": "USD", "market_value": "50.25"},
    ])
    _, accounts = SimpleFinProvider._parse_accounts(payload)
    assert accounts[0].auto_invested_balance == Decimal("50.25")


def test_parse_accounts_skips_positions_get_holdings_would_not_import():
    """No id or no market value means get_holdings never stores the position,
    so nothing will be counted for it and nothing may be subtracted."""
    payload = _brokerage_payload(holdings=[
        {"symbol": "NOID", "currency": "USD", "market_value": "100"},
        {"id": "h-nv", "symbol": "NOVAL", "currency": "USD"},
        {"id": "h-neg", "symbol": "NEG", "currency": "USD", "market_value": "-5"},
        {"id": "h-ok", "symbol": "OK", "currency": "USD", "market_value": "50.25"},
    ])
    _, accounts = SimpleFinProvider._parse_accounts(payload)
    assert accounts[0].auto_invested_balance == Decimal("50.25")


def test_parse_accounts_leaves_positions_in_another_currency_in_the_balance():
    """A position quoted in another currency cannot be subtracted from this
    balance, so it stays counted on the account side rather than guessed."""
    payload = _brokerage_payload(holdings=[
        {"id": "h-usd", "symbol": "VTI", "currency": "USD", "market_value": "506.17"},
        {"id": "h-eur", "symbol": "VWCE", "currency": "EUR", "market_value": "100"},
    ])
    _, accounts = SimpleFinProvider._parse_accounts(payload)
    assert accounts[0].auto_invested_balance == Decimal("506.17")


def test_parse_accounts_skips_non_finite_market_values():
    """NaN would raise on the sign check and abort the accounts sync;
    Infinity is not a value. Both are skipped like a missing value."""
    payload = _brokerage_payload(holdings=[
        {"id": "h-nan", "symbol": "NAN", "currency": "USD", "market_value": "NaN"},
        {"id": "h-snan", "symbol": "SNAN", "currency": "USD", "market_value": "sNaN"},
        {"id": "h-inf", "symbol": "INF", "currency": "USD", "market_value": "Infinity"},
        {"id": "h-ok", "symbol": "OK", "currency": "USD", "market_value": "50.25"},
    ])
    _, accounts = SimpleFinProvider._parse_accounts(payload)
    assert accounts[0].auto_invested_balance == Decimal("50.25")


def _type_payload(*accounts: dict) -> dict:
    return {
        "connections": [{"conn_id": "CON-1", "name": "A Bank"}],
        "accounts": [
            {"id": f"a{index}", "currency": "USD", "conn_id": "CON-1", **account}
            for index, account in enumerate(accounts)
        ],
    }


def test_parse_accounts_reads_a_card_from_its_name():
    """SimpleFIN exposes no account type, so every account lands as "checking"
    and the user has to fix each non-cash one by hand (issue #352). A name
    that says card is enough to type it right on the first import."""
    _, accounts = SimpleFinProvider._parse_accounts(
        _type_payload(
            {"name": "Everyday Visa", "balance": "0"},
            {"name": "Mastercard Gold", "balance": "-10"},
            {"name": "Amex Platinum", "balance": "0"},
            {"name": "Credit Card -1234", "balance": "0"},
        )
    )
    assert [account.type for account in accounts] == ["credit_card"] * 4


def test_parse_accounts_reads_a_savings_account_from_its_name():
    _, accounts = SimpleFinProvider._parse_accounts(
        _type_payload(
            {"name": "High Yield Savings", "balance": "100"},
            {"name": "Poupança", "balance": "50"},
        )
    )
    assert [account.type for account in accounts] == ["savings", "savings"]


def test_parse_accounts_reads_a_card_from_a_negative_balance():
    """A card reports what it owes as a negative balance on this protocol, so
    the sign places one whose name says nothing."""
    _, accounts = SimpleFinProvider._parse_accounts(
        _type_payload(
            {"name": "-1234", "balance": "-25.40"},
            {"name": "Brokerage", "balance": "1000"},
        )
    )
    assert [account.type for account in accounts] == ["credit_card", "checking"]


def test_parse_accounts_does_not_read_a_credit_union_or_a_debit_card_as_a_card():
    """Credit union and debit card both carry a word a credit card is named
    with; neither is one, and a wrong type is kept across syncs, so it would
    have to be fixed by hand anyway."""
    _, accounts = SimpleFinProvider._parse_accounts(
        _type_payload(
            {"name": "Credit Union Checking", "balance": "100"},
            {"name": "Debit Card", "balance": "100"},
        )
    )
    assert [account.type for account in accounts] == ["checking", "checking"]


def test_parse_accounts_reads_card_words_only_as_whole_words():
    """"Visalia" holds "visa" and "Amexa" holds "amex"; neither names a card."""
    _, accounts = SimpleFinProvider._parse_accounts(
        _type_payload(
            {"name": "Visalia Money Market", "balance": "100"},
            {"name": "Amexa Brokerage", "balance": "100"},
        )
    )
    assert [account.type for account in accounts] == ["checking", "checking"]


def test_parse_accounts_does_not_read_an_overdrawn_checking_as_a_card():
    """A checking account short of cash is still checking: the name is read
    before the sign, so the overdraft does not turn it into a card."""
    _, accounts = SimpleFinProvider._parse_accounts(
        _type_payload(
            {"name": "Main Checking", "balance": "-12.00"},
            {"name": "Emergency Savings", "balance": "-1.00"},
        )
    )
    assert [account.type for account in accounts] == ["checking", "savings"]
