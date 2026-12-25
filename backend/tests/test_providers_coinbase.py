"""Unit tests for the Coinbase provider.

Everything is fakeable: ``httpx.MockTransport`` serves inline payloads and the
signing key is generated per-run by ``cryptography``. No Coinbase credential
appears anywhere in this file and nothing touches the network.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from httpx import Request, Response

from app.agents.services.crypto import encrypt
from app.providers.base import (
    ProviderRateLimited,
    ProviderUserActionRequired,
    SessionExpiredError,
)
from app.providers.coinbase import (
    TOKEN_LIFETIME_SECONDS,
    TX_INCOME,
    TX_TRADE,
    TX_UNKNOWN,
    TX_UNRECORDED,
    CoinbaseProvider,
    _classify_transaction,
    _parse_api_key,
    _rows,
)

KEY_NAME = "organizations/00000000-0000-0000-0000-000000000000/apiKeys/test-key"
PORTFOLIO_ID = "portfolio-1"


def _generate_key() -> tuple[str, str]:
    """A throwaway P-256 keypair as (private PEM, public PEM)."""
    private = ec.generate_private_key(ec.SECP256R1())
    private_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


def _key_file(private_pem: str) -> str:
    return json.dumps({"name": KEY_NAME, "privateKey": private_pem})


def _credentials(private_pem: str) -> dict[str, Any]:
    """Credentials in the shape `handle_oauth_callback` actually stores."""
    return {"key_name": KEY_NAME, "private_key_enc": encrypt(private_pem)}


def _patched_client(handler: Callable[[httpx.Request], httpx.Response]) -> AbstractContextManager[object]:
    """Point CoinbaseProvider._client at a MockTransport."""

    transport = httpx.MockTransport(handler)

    async def fake_client(_self: CoinbaseProvider) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport, base_url="https://api.coinbase.com", timeout=30)

    return patch.object(CoinbaseProvider, "_client", fake_client)


def _account(
    account_id: str,
    code: str,
    amount: str,
    *,
    name: str | None = None,
    fiat: bool = False,
) -> dict[str, Any]:
    return {
        "id": account_id,
        "name": name or f"{code} Wallet",
        "type": "fiat" if fiat else "wallet",
        "balance": {"amount": amount, "currency": code},
        "currency": {"code": code, "type": "fiat" if fiat else "crypto"},
        "portfolio_id": PORTFOLIO_ID,
    }


def _page(accounts: list[dict[str, Any]], next_cursor: str | None = None) -> dict[str, Any]:
    return {"data": accounts, "pagination": {"next_starting_after": next_cursor}}


READ_ONLY_PERMISSIONS = {
    "can_view": True,
    "can_trade": False,
    "can_transfer": False,
    "portfolio_uuid": "portfolio-1",
}

RATES = {"data": {"currency": "USD", "rates": {"AMP": "2500", "XRP": "2", "ADA": "4", "USD": "1.0"}}}


@pytest.mark.asyncio
async def test_investment_activity_retains_nontrades_and_original_source_facts_in_one_walk() -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("synthetic-wallet", "XRP", "0")]
    accounts[0]["currency"]["id"] = "invented-currency-id"
    buy = _transaction("api-trade-A", "buy", "12", "84")
    buy["buy"] = {
        "total": {"amount": "84", "currency": "USD"},
        "subtotal": {"amount": "82", "currency": "USD"},
        "fee": {"amount": "3", "currency": "USD"},
    }
    transfer = _transaction(
        "api-withdrawal",
        "send",
        "-0.12345678901234567890123456789",
        "-84",
        created_at="2026-01-02T12:30:40.123456789+02:30",
    )
    transfer["network"] = {"status": "unconfirmed", "hash": "invented-network-reference"}
    transfer["description"] = "PRIVATE DESCRIPTION MUST NOT BE STORED"
    failed = _transaction("api-failed", "send", "-2", "-10", status="failed")
    failed["network"] = {"transaction_fee": {"amount": "0.0000000000000000001", "currency": "XRP"}}
    handler = _history_handler(
        accounts,
        {
            "synthetic-wallet": [
                _tx_page([buy], "1"),
                _tx_page([transfer, failed]),
            ]
        },
    )
    requested = []

    def counted(request: httpx.Request) -> Response:
        requested.append(request.url.path)
        return handler(request)

    with _patched_client(counted):
        activity = await CoinbaseProvider().get_investment_activity(_credentials(private_pem))
    assert len(requested) == 3  # one account read, two history pages, no duplicate walk
    assert [trade.external_id for trade in activity.trades] == ["api-trade-A"]
    purchase, withdrawal, failure = activity.observations
    assert purchase.legs[0].execution_id == "api-trade-A"
    assert purchase.legs[0].unit_price_origin == "derived_execution"
    assert purchase.legs[0].execution_currency == "USD"
    assert (purchase.legs[0].total, purchase.legs[0].subtotal, purchase.legs[0].fee) == (
        Decimal("84"),
        Decimal("82"),
        Decimal("3"),
    )
    assert withdrawal.account_external_id == PORTFOLIO_ID
    assert withdrawal.holding_external_id == withdrawal.source_account_id == "synthetic-wallet"
    assert withdrawal.legs[0].provider_asset_id == "invented-currency-id"
    assert withdrawal.legs[0].quantity == Decimal("0.12345678901234567890123456789")
    assert withdrawal.legs[0].direction == "out"
    assert withdrawal.event_time_raw == "2026-01-02T12:30:40.123456789+02:30"
    assert withdrawal.time_precision == "fractional"
    assert (withdrawal.provider_status, withdrawal.network_status) == ("completed", "unconfirmed")
    assert withdrawal.settlement_status == "pending"
    assert withdrawal.legs[0].valuation_amount == Decimal("84")
    assert withdrawal.legs[0].total is withdrawal.legs[0].acquisition_basis is None
    assert withdrawal.legs[0].external_funding_amount is None
    assert "PRIVATE DESCRIPTION" not in withdrawal.model_dump_json()
    assert failure.settlement_status == "failed"
    assert failure.legs[0].fee == Decimal("0.0000000000000000001")


@pytest.mark.asyncio
async def test_json_monetary_numbers_are_decoded_without_a_float_round_trip() -> None:
    with _patched_client(
        lambda request: httpx.Response(
            200,
            content=b'{"amount":0.12345678901234567890123456789}',
        )
    ):
        payload = await CoinbaseProvider()._get("/synthetic")
    assert payload["amount"] == Decimal("0.12345678901234567890123456789")


@pytest.mark.asyncio
async def test_holdings_keep_the_provider_currency_identity_for_evidence_matching() -> None:
    private_pem, _ = _generate_key()
    account = _account("synthetic-wallet", "XRP", "12")
    account["currency"]["id"] = "invented-currency-id"
    with _patched_client(_routing_handler([_page([account])])):
        holdings = await CoinbaseProvider().get_holdings(_credentials(private_pem))
    assert holdings[0].metadata is not None
    assert holdings[0].metadata["provider_asset_id"] == "invented-currency-id"


@pytest.mark.asyncio
async def test_a_usd_income_price_keeps_its_spot_origin_and_eur_native_valuation() -> None:
    private_pem, _ = _generate_key()
    income = _transaction(
        "synthetic-income",
        "earn_payout",
        "12",
        "70",
        native_currency="EUR",
        created_at="2026-01-02T12:00:00Z",
    )
    with _patched_client(
        _history_handler(
            [_account("synthetic-wallet", "XRP", "12")],
            {"synthetic-wallet": [_tx_page([income])]},
            spot={("XRP-USD", "2026-01-02"): "7"},
        )
    ):
        activity = await CoinbaseProvider().get_investment_activity(_credentials(private_pem))
    leg = activity.observations[0].legs[0]
    assert activity.trades[0].price == leg.unit_price == Decimal("7")
    assert (leg.execution_currency, leg.unit_price_origin) == ("USD", "derived_spot")
    assert (leg.valuation_amount, leg.valuation_currency) == (Decimal("70"), "EUR")
    assert leg.total is leg.acquisition_basis is leg.external_funding_amount is None


def _routing_handler(
    pages: list[dict[str, Any]],
    *,
    permissions: dict[str, Any] | None = None,
    rates: dict[str, Any] | None = None,
) -> Callable[[Request], Response]:
    """Serve /v2/accounts pages in order, plus permissions and rate lookups."""
    state = {"page": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v3/brokerage/key_permissions":
            return httpx.Response(200, json=permissions or READ_ONLY_PERMISSIONS)
        if path == "/v2/exchange-rates":
            return httpx.Response(200, json=rates if rates is not None else RATES)
        assert path == "/v2/accounts"
        index = state["page"]
        # A restart of the walk (get_accounts, then get_holdings) replays page 1.
        if request.url.params.get("starting_after") is None:
            index = 0
        state["page"] = index + 1
        return httpx.Response(200, json=pages[index])

    return handler


def test_parse_api_key_reads_portal_download() -> None:
    private_pem, _ = _generate_key()
    assert _parse_api_key(_key_file(private_pem)) == (KEY_NAME, private_pem.strip())


def test_parse_api_key_accepts_legacy_field_names() -> None:
    private_pem, _ = _generate_key()
    raw = json.dumps({"apiKeyName": KEY_NAME, "private_key": private_pem})
    assert _parse_api_key(raw)[0] == KEY_NAME


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not json at all",
        "[1, 2, 3]",
        json.dumps({"privateKey": "-----BEGIN EC PRIVATE KEY-----x"}),
        json.dumps({"name": KEY_NAME}),
        json.dumps({"name": KEY_NAME, "privateKey": "not-a-pem"}),
    ],
)
def test_parse_api_key_rejects_malformed_input(raw: str) -> None:
    with pytest.raises(ValueError, match=r"Coinbase (API|private) key"):
        _parse_api_key(raw)


def test_rows_tolerates_malformed_payloads() -> None:
    assert _rows("nope") == []
    assert _rows({"data": "nope"}) == []
    assert _rows({"data": [{"id": "a"}, "junk", None]}) == [{"id": "a"}]


def test_missing_credentials_raise_session_expired() -> None:
    with pytest.raises(SessionExpiredError):
        CoinbaseProvider._key_pair({})
    with pytest.raises(SessionExpiredError):
        CoinbaseProvider._key_pair({"key_name": KEY_NAME})


def test_plaintext_key_is_still_readable() -> None:
    """Mirrors the write path: `encrypt` returns None without a usable secret
    key, and the connect flow then stores the PEM as-is.
    """
    private_pem, _ = _generate_key()
    assert CoinbaseProvider._key_pair({"key_name": KEY_NAME, "private_key": private_pem}) == (KEY_NAME, private_pem)


def test_parse_api_key_rejects_a_non_ecdsa_key() -> None:
    """ES256 needs an EC key; an RSA PEM parses but could never sign."""
    rsa_pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode()
    )
    with pytest.raises(ValueError, match="ECDSA"):
        _parse_api_key(json.dumps({"name": KEY_NAME, "privateKey": rsa_pem}))


@pytest.mark.asyncio
async def test_token_claim_covers_method_host_and_path_without_query() -> None:
    private_pem, public_pem = _generate_key()
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers["Authorization"].removeprefix("Bearer ")
        captured["claims"] = jwt.decode(
            token,
            public_pem,
            algorithms=["ES256"],
            options={"verify_aud": False},
        )
        captured["header"] = jwt.get_unverified_header(token)
        return httpx.Response(200, json=_page([]))

    provider = CoinbaseProvider()
    with _patched_client(handler):
        await provider.get_accounts(_credentials(private_pem))

    claims, header = captured["claims"], captured["header"]
    assert claims == {
        "sub": KEY_NAME,
        "iss": "cdp",
        "nbf": claims["nbf"],
        "exp": claims["nbf"] + TOKEN_LIFETIME_SECONDS,
        "uri": "GET api.coinbase.com/v2/accounts",
    }
    assert header == {"alg": "ES256", "typ": "JWT", "kid": KEY_NAME, "nonce": header["nonce"]}
    assert header["nonce"]


@pytest.mark.asyncio
async def test_signed_uri_stays_stable_across_paged_requests() -> None:
    """The query string is excluded, so every page signs the same claim."""
    private_pem, public_pem = _generate_key()
    uris: list[str] = []
    pages = [
        _page([_account("a1", "XRP", "1")], next_cursor="a1"),
        _page([_account("a2", "AMP", "2")]),
    ]
    inner = _routing_handler(pages)

    def handler(request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("Authorization")
        if authorization:
            claims = jwt.decode(
                authorization.removeprefix("Bearer "),
                public_pem,
                algorithms=["ES256"],
                options={"verify_aud": False},
            )
            uris.append(claims["uri"])
        return inner(request)

    provider = CoinbaseProvider()
    with _patched_client(handler):
        holdings = await provider.get_holdings(_credentials(private_pem))

    assert [h.external_id for h in holdings] == ["a1", "a2"]
    assert uris == ["GET api.coinbase.com/v2/accounts"] * 2


@pytest.mark.asyncio
async def test_public_price_request_is_unsigned() -> None:
    private_pem, _ = _generate_key()
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/exchange-rates":
            seen["authorization"] = request.headers.get("Authorization")
            return httpx.Response(200, json=RATES)
        return httpx.Response(200, json=_page([_account("a1", "XRP", "1")]))

    provider = CoinbaseProvider()
    with _patched_client(handler):
        await provider.get_holdings(_credentials(private_pem))

    assert seen["authorization"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permissions", "expected_fragment"),
    [
        ({"can_view": True, "can_trade": True, "can_transfer": False}, "trade"),
        ({"can_view": True, "can_trade": False, "can_transfer": True}, "transfer"),
        ({"can_view": True, "can_trade": True, "can_transfer": True}, "trade and transfer"),
        ({"can_view": False, "can_trade": False, "can_transfer": False}, "cannot view"),
    ],
)
async def test_key_without_read_only_scope_is_rejected(permissions: dict[str, bool], expected_fragment: str) -> None:
    private_pem, _ = _generate_key()
    handler = _routing_handler([_page([])], permissions=permissions)

    provider = CoinbaseProvider()
    with _patched_client(handler), pytest.raises(ProviderUserActionRequired) as exc:
        await provider.handle_oauth_callback(_key_file(private_pem))

    assert exc.value.code == "credentials_not_read_only"
    assert expected_fragment in str(exc.value)


@pytest.mark.asyncio
async def test_handle_oauth_callback_stores_key_encrypted_and_lists_accounts() -> None:
    private_pem, _ = _generate_key()
    handler = _routing_handler([_page([_account("a1", "XRP", "77.5")])])

    provider = CoinbaseProvider()
    with _patched_client(handler):
        connection = await provider.handle_oauth_callback(_key_file(private_pem))

    assert connection.external_id == PORTFOLIO_ID
    assert connection.institution_name == "Coinbase"
    assert [a.external_id for a in connection.accounts] == [PORTFOLIO_ID]
    # The PEM is never stored in the clear, and never under a plaintext key.
    assert connection.credentials["key_name"] == KEY_NAME
    assert "private_key" not in connection.credentials
    assert private_pem not in connection.credentials["private_key_enc"]
    assert CoinbaseProvider._key_pair(connection.credentials)[1] == private_pem.strip()


@pytest.mark.asyncio
async def test_empty_account_list_yields_no_accounts_or_holdings() -> None:
    private_pem, _ = _generate_key()
    handler = _routing_handler([_page([])])

    provider = CoinbaseProvider()
    with _patched_client(handler):
        assert await provider.get_accounts(_credentials(private_pem)) == []
        assert await provider.get_holdings(_credentials(private_pem)) == []


@pytest.mark.asyncio
async def test_zero_balance_accounts_are_enumerated_not_skipped() -> None:
    private_pem, _ = _generate_key()
    pages = [_page([_account("a1", "XRP", "0.00000000"), _account("a2", "AMP", "5")])]

    provider = CoinbaseProvider()
    with _patched_client(_routing_handler(pages)):
        accounts = await provider.get_accounts(_credentials(private_pem))
        holdings = await provider.get_holdings(_credentials(private_pem))

    assert [a.external_id for a in accounts] == [PORTFOLIO_ID]
    assert [h.external_id for h in holdings] == ["a1", "a2"]
    empty = next(h for h in holdings if h.external_id == "a1")
    assert empty.quantity == Decimal("0.00000000")
    assert empty.current_value == Decimal("0")


@pytest.mark.asyncio
async def test_many_coins_collapse_into_one_exchange_account() -> None:
    """CONTEXT.md: crypto is an asset class, not a kind of Account.

    Tax character attaches to a Wallet and a Wallet is minted per provider
    account, so one row per coin would ask the user to classify the same
    exchange account once per token they have ever held.
    """
    private_pem, _ = _generate_key()
    pages = [
        _page(
            [
                _account("a1", "XRP", "77.5"),
                _account("a2", "ADA", "10"),
                _account("a3", "AMP", "0"),
                _account("a4", "USD", "12.34", name="Cash (USD)", fiat=True),
            ]
        )
    ]

    provider = CoinbaseProvider()
    with _patched_client(_routing_handler(pages)):
        accounts = await provider.get_accounts(_credentials(private_pem))
        holdings = await provider.get_holdings(_credentials(private_pem))

    exchange, fiat = accounts
    assert exchange.external_id == PORTFOLIO_ID
    assert exchange.name == "Coinbase"
    # An account balance is the account's total, holdings included — what
    # Liquid Cash is derived by subtracting from (CONTEXT.md). XRP 77.5 @ 0.5
    # plus ADA 10 @ 0.25; the empty AMP wallet adds nothing.
    assert (exchange.type, exchange.balance, exchange.currency) == (
        "investment",
        Decimal("41.25"),
        "USD",
    )
    assert exchange.has_holdings is True
    # A fiat wallet is genuinely its own cash account, and has no holding.
    assert (fiat.external_id, fiat.type, fiat.balance, fiat.currency) == (
        "a4",
        "cash",
        Decimal("12.34"),
        "USD",
    )
    assert fiat.has_holdings is False
    assert {h.external_id for h in holdings} == {"a1", "a2", "a3"}
    assert {h.account_external_id for h in holdings} == {PORTFOLIO_ID}


@pytest.mark.asyncio
async def test_every_holding_is_attributable_to_a_listed_account() -> None:
    """What the allowlist gate needs to be able to filter on.

    ``_sync_holdings`` keeps a holding only when its ``account_external_id``
    is in the set ``_syncable_accounts`` produced from ``get_accounts``, so an
    unattributed holding would be dropped for every connection with an
    allowlist configured.
    """
    private_pem, _ = _generate_key()
    pages = [
        _page([_account("a1", "XRP", "1"), _account("a2", "AMP", "0")], next_cursor="a2"),
        _page([_account("a3", "USD", "5", fiat=True)]),
    ]

    provider = CoinbaseProvider()
    with _patched_client(_routing_handler(pages)):
        accounts = await provider.get_accounts(_credentials(private_pem))
        holdings = await provider.get_holdings(_credentials(private_pem))

    listed = {a.external_id for a in accounts}
    # The exchange account, plus the one fiat wallet — not one row per coin.
    assert listed == {PORTFOLIO_ID, "a3"}
    assert {h.account_external_id for h in holdings} == {PORTFOLIO_ID}
    assert {h.external_id for h in holdings} == {"a1", "a2"}


@pytest.mark.asyncio
async def test_a_second_portfolio_listed_first_does_not_rename_the_exchange_account() -> None:
    """The account's external id keys its wallet and the history filed there."""
    private_pem, _ = _generate_key()
    newer = {**_account("b1", "AMP", "1"), "portfolio_id": "second-portfolio", "created_at": "2026-11-01T00:00:00Z"}
    original = {**_account("a1", "XRP", "1"), "created_at": "2021-01-01T00:00:00Z"}
    undated = {**_account("a2", "USD", "5", fiat=True), "portfolio_id": "second-portfolio"}

    provider = CoinbaseProvider()
    with _patched_client(_routing_handler([_page([undated, newer, original])])):
        accounts = await provider.get_accounts(_credentials(private_pem))
        holdings = await provider.get_holdings(_credentials(private_pem))

    assert [a.external_id for a in accounts if a.type == "investment"] == [PORTFOLIO_ID]
    assert {(h.external_id, h.account_external_id) for h in holdings} == {("a1", PORTFOLIO_ID), ("b1", PORTFOLIO_ID)}


@pytest.mark.asyncio
async def test_long_asset_code_does_not_leak_into_the_currency_column() -> None:
    private_pem, _ = _generate_key()
    pages = [_page([_account("a1", "CORECHAIN", "3.5")])]
    rates = {"data": {"rates": {"CORECHAIN": "50"}}}

    provider = CoinbaseProvider()
    with _patched_client(_routing_handler(pages, rates=rates)):
        accounts = await provider.get_accounts(_credentials(private_pem))
        holdings = await provider.get_holdings(_credentials(private_pem))

    assert accounts[0].currency == "USD"
    assert holdings[0].currency == "USD"
    assert holdings[0].ticker == "CORECHAIN"


@pytest.mark.asyncio
async def test_unusable_stored_key_reads_as_an_expired_session() -> None:
    """A rotated SECRET_KEY leaves an undecryptable PEM behind."""
    provider = CoinbaseProvider()
    with pytest.raises(SessionExpiredError):
        await provider.get_accounts({"key_name": KEY_NAME, "private_key": "-----BEGIN EC PRIVATE KEY-----\ngarbage\n"})


@pytest.mark.asyncio
async def test_account_walk_gives_up_at_the_page_cap() -> None:
    private_pem, _ = _generate_key()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/exchange-rates":
            return httpx.Response(200, json=RATES)
        calls["n"] += 1
        return httpx.Response(
            200,
            json=_page([_account(f"a{calls['n']}", "XRP", "1")], next_cursor=f"c{calls['n']}"),
        )

    provider = CoinbaseProvider()
    with patch("app.providers.coinbase.MAX_PAGES", 3), _patched_client(handler):
        holdings = await provider.get_holdings(_credentials(private_pem))

    assert calls["n"] == 3
    assert len(holdings) == 3


@pytest.mark.asyncio
async def test_account_walk_stops_on_a_repeated_cursor() -> None:
    private_pem, _ = _generate_key()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/exchange-rates":
            return httpx.Response(200, json=RATES)
        calls["n"] += 1
        return httpx.Response(200, json=_page([_account(f"a{calls['n']}", "XRP", "1")], next_cursor="stuck"))

    provider = CoinbaseProvider()
    with _patched_client(handler):
        holdings = await provider.get_holdings(_credentials(private_pem))

    assert calls["n"] == 2
    assert len(holdings) == 2


@pytest.mark.asyncio
async def test_colliding_ticker_is_priced_from_the_crypto_source() -> None:
    """AMP is both a token and Ameriprise Financial (NYSE, ~$500/share).

    Coinbase's own rate table is the only source consulted, so the holding is
    worth its crypto price and cannot pick up the equity's.
    """
    private_pem, _ = _generate_key()
    pages = [_page([_account("a1", "AMP", "1000")])]
    # 2500 AMP per USD → $0.0004 each → 1000 units is $0.40, not $500,000.
    provider = CoinbaseProvider()
    with _patched_client(_routing_handler(pages)):
        holdings = await provider.get_holdings(_credentials(private_pem))

    assert holdings[0].ticker == "AMP"
    assert holdings[0].unit_price == Decimal("0.0004")
    assert holdings[0].current_value == Decimal("0.4")


@pytest.mark.asyncio
async def test_unpriced_asset_is_skipped_unless_the_wallet_is_empty() -> None:
    private_pem, _ = _generate_key()
    pages = [_page([_account("a1", "XRP", "10"), _account("a2", "NOPRICE", "0")])]
    rates = {"data": {"rates": {"XRP": "2"}}}

    provider = CoinbaseProvider()
    with _patched_client(_routing_handler(pages, rates=rates)):
        holdings = await provider.get_holdings(_credentials(private_pem))

    assert [h.external_id for h in holdings] == ["a1", "a2"]
    assert holdings[0].current_value == Decimal("5")
    assert holdings[1].current_value == Decimal("0")


@pytest.mark.asyncio
async def test_unpriced_asset_with_a_balance_is_dropped() -> None:
    private_pem, _ = _generate_key()
    pages = [_page([_account("a1", "NOPRICE", "10")])]

    provider = CoinbaseProvider()
    with _patched_client(_routing_handler(pages, rates={"data": {"rates": {}}})):
        assert await provider.get_holdings(_credentials(private_pem)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rates",
    [
        {"data": {"rates": {"XRP": "0"}}},
        {"data": {"rates": {"XRP": "not-a-number"}}},
        {"data": {"rates": "malformed"}},
        {"data": "malformed"},
        {},
    ],
)
async def test_malformed_rate_payloads_drop_the_holding_rather_than_raise(rates: dict[str, Any]) -> None:
    private_pem, _ = _generate_key()
    pages = [_page([_account("a1", "XRP", "10")])]

    provider = CoinbaseProvider()
    with _patched_client(_routing_handler(pages, rates=rates)):
        assert await provider.get_holdings(_credentials(private_pem)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_auth_failures_ask_the_user_to_reconnect(status: int) -> None:
    private_pem, _ = _generate_key()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"errors": [{"id": "unauthorized"}]})

    provider = CoinbaseProvider()
    with _patched_client(handler), pytest.raises(ProviderUserActionRequired) as exc:
        await provider.get_accounts(_credentials(private_pem))

    assert exc.value.code == "credentials_invalid"


@pytest.mark.asyncio
async def test_rate_limit_surfaces_as_provider_rate_limited() -> None:
    private_pem, _ = _generate_key()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"errors": [{"id": "rate_limit_exceeded"}]})

    provider = CoinbaseProvider()
    with _patched_client(handler), pytest.raises(ProviderRateLimited):
        await provider.get_accounts(_credentials(private_pem))


@pytest.mark.asyncio
async def test_server_error_propagates() -> None:
    private_pem, _ = _generate_key()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal error")

    provider = CoinbaseProvider()
    with _patched_client(handler), pytest.raises(httpx.HTTPStatusError):
        await provider.get_accounts(_credentials(private_pem))


@pytest.mark.asyncio
async def test_non_json_success_response_is_reported() -> None:
    private_pem, _ = _generate_key()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>maintenance</html>")

    provider = CoinbaseProvider()
    with _patched_client(handler), pytest.raises(RuntimeError, match="non-JSON"):
        await provider.get_accounts(_credentials(private_pem))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data": None},
        {"data": {"not": "a list"}},
        {"data": [{"name": "no id"}], "pagination": "malformed"},
        {"data": [{"id": "a1", "balance": "malformed", "currency": "malformed"}]},
    ],
)
async def test_malformed_account_payloads_do_not_raise(payload: dict[str, Any]) -> None:
    private_pem, _ = _generate_key()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/exchange-rates":
            return httpx.Response(200, json=RATES)
        return httpx.Response(200, json=payload)

    provider = CoinbaseProvider()
    with _patched_client(handler):
        await provider.get_accounts(_credentials(private_pem))
        await provider.get_holdings(_credentials(private_pem))


def _transaction(
    tx_id: str,
    tx_type: str,
    quantity: str,
    fiat: str,
    *,
    code: str = "XRP",
    status: str = "completed",
    created_at: str = "2024-03-04T18:30:00Z",
    native_currency: str = "USD",
) -> dict[str, Any]:
    return {
        "id": tx_id,
        "type": tx_type,
        "status": status,
        "amount": {"amount": quantity, "currency": code},
        "native_amount": {"amount": fiat, "currency": native_currency},
        "created_at": created_at,
    }


def _history_handler(
    accounts: list[dict[str, Any]],
    history: dict[str, list[dict[str, Any]]],
    *,
    fail_after: int | None = None,
    spot: dict[tuple[str, str], str] | None = None,
    spot_requests: list[tuple[str, str]] | None = None,
) -> Callable[[Request], Response]:
    """Serve one page of accounts, then each account's paged transactions.

    `history` maps an account id to the pages of its history, so a walk can be
    made to run one page or five. `fail_after` makes the Nth transaction
    request return 500, standing in for a network drop mid-pagination.

    `spot` maps (pair, date) to the historical price the public table answers
    with; anything absent 404s, which is what Coinbase does for an asset it
    never listed or a date older than the window it keeps. `spot_requests`
    collects every lookup, so a test can pin that the backfill is memoized.
    """
    seen = {"tx_requests": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v2/exchange-rates":
            return httpx.Response(200, json=RATES)
        if path == "/v2/accounts":
            return httpx.Response(200, json=_page(accounts))
        if path.startswith("/v2/prices/"):
            pair = path.split("/")[3]
            day = request.url.params.get("date", "")
            if spot_requests is not None:
                spot_requests.append((pair, day))
            amount = (spot or {}).get((pair, day))
            if amount is None:
                return httpx.Response(404, json={"errors": [{"id": "not_found"}]})
            base = pair.split("-")[0]
            return httpx.Response(200, json={"data": {"amount": amount, "base": base, "currency": "USD"}})
        account_id = path.split("/")[3]
        seen["tx_requests"] += 1
        if fail_after is not None and seen["tx_requests"] > fail_after:
            return httpx.Response(500, json={"errors": [{"id": "internal"}]})
        pages = history.get(account_id, [{"data": [], "pagination": {}}])
        cursor = request.url.params.get("starting_after")
        index = 0 if cursor is None else int(cursor)
        return httpx.Response(200, json=pages[index])

    return handler


def _tx_page(rows: list[dict[str, Any]], next_cursor: str | None = None) -> dict[str, Any]:
    return {"data": rows, "pagination": {"next_starting_after": next_cursor}}


@pytest.mark.asyncio
async def test_buys_and_sells_become_trades_with_a_derived_unit_price() -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {
        "a1": [
            _tx_page(
                [
                    _transaction("tx-buy", "buy", "20", "50.00"),
                    _transaction("tx-sell", "sell", "-5", "-20.00", created_at="2025-01-02T00:15:00Z"),
                ]
            )
        ]
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert [(t.external_id, t.kind) for t in trades] == [("tx-buy", "buy"), ("tx-sell", "sell")]
    buy, sell = trades
    assert buy.holding_external_id == "a1"
    assert (buy.quantity, buy.price, buy.occurred_at) == (
        Decimal("20"),
        Decimal("2.5"),
        datetime(2024, 3, 4, 18, 30, tzinfo=UTC),
    )
    # A sell reports both sides negative; the ledger stores magnitudes.
    assert (sell.quantity, sell.price, sell.occurred_at) == (
        Decimal("5"),
        Decimal("4"),
        datetime(2025, 1, 2, 0, 15, tzinfo=UTC),
    )
    assert (buy.notes, sell.notes) == (None, None)


def _fill(
    tx_id: str,
    quantity: str,
    fiat: str,
    *,
    code: str = "HBAR",
    product: str = "HBAR-USDC",
    order_side: str = "buy",
    commission: str = "0",
    created_at: str = "2024-12-19T19:51:18Z",
) -> dict[str, Any]:
    """One leg of an Advanced Trade fill, in the shape the v2 API returns."""
    return {
        "id": tx_id,
        "type": "advanced_trade_fill",
        "status": "completed",
        "amount": {"amount": quantity, "currency": code},
        "native_amount": {"amount": fiat, "currency": "USD"},
        "created_at": created_at,
        "advanced_trade_fill": {
            "commission": commission,
            "fill_price": "0.26",
            "order_id": "order-1",
            "order_side": order_side,
            "product_id": product,
        },
    }


@pytest.mark.asyncio
async def test_an_advanced_trade_fill_is_a_trade() -> None:
    """The surface an account that actually trades reports every disposal on."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "HBAR", "1867.7")]
    history = {"a1": [_tx_page([_fill("f-1", "1867.7", "486.37")])]}

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert len(trades) == 1
    assert trades[0].kind == "buy"
    assert trades[0].quantity == Decimal("1867.7")
    # The common disposal on a real account, and a plain one: nothing to note.
    assert trades[0].notes is None


@pytest.mark.asyncio
async def test_both_legs_of_a_fill_are_read_by_sign_not_by_order_side() -> None:
    """A fill is filed in both wallets it moved, and both say `order_side: buy`.

    Buying HBAR with USDC writes +1867.7 to the HBAR wallet and -485.602 to the
    USDC wallet. Reading `order_side` would book the second as a *purchase* of
    USDC — inflating a stablecoin position by the size of every trade ever made
    through it.
    """
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "HBAR", "1867.7"), _account("a2", "USDC", "500")]
    history = {
        "a1": [_tx_page([_fill("f-1", "1867.7", "486.37")])],
        "a2": [_tx_page([_fill("f-2", "-485.602", "-485.60", code="USDC", order_side="buy")])],
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    by_id = {t.external_id: t for t in trades}
    assert by_id["f-1"].kind == "buy"
    assert by_id["f-1"].holding_external_id == "a1"
    assert by_id["f-2"].kind == "sell"
    assert by_id["f-2"].holding_external_id == "a2"
    assert by_id["f-2"].quantity == Decimal("485.602")


@pytest.mark.asyncio
async def test_a_sell_side_fill_disposes_of_the_base_asset() -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "ADA", "100")]
    history = {
        "a1": [
            _tx_page(
                [
                    _fill(
                        "f-1",
                        "-505.21499099",
                        "-388.89",
                        code="ADA",
                        product="ADA-USD",
                        order_side="sell",
                    )
                ]
            )
        ]
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert trades[0].kind == "sell"
    assert trades[0].quantity == Decimal("505.21499099")


@pytest.mark.asyncio
async def test_a_fill_commission_is_not_added_to_the_basis() -> None:
    """The legs balance to the stablecoin conversion, so nothing was deducted."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "HBAR", "1867.7")]
    history = {"a1": [_tx_page([_fill("f-1", "1867.7", "486.37", commission="13.9610575")])]}

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert trades[0].price == Decimal("486.37") / Decimal("1867.7")


@pytest.mark.asyncio
async def test_history_is_walked_to_cursor_exhaustion() -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {
        "a1": [
            _tx_page([_transaction("tx-1", "buy", "1", "2")], next_cursor="1"),
            _tx_page([_transaction("tx-2", "buy", "1", "3")], next_cursor="2"),
            _tx_page([_transaction("tx-3", "buy", "1", "4")]),
        ]
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert [t.external_id for t in trades] == ["tx-1", "tx-2", "tx-3"]


@pytest.mark.asyncio
async def test_a_single_page_history_needs_no_second_request() -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    handler = _history_handler(accounts, {"a1": [_tx_page([_transaction("tx-1", "buy", "1", "2")])]})
    requests: list[str] = []

    def counting(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return handler(request)

    provider = CoinbaseProvider()
    with _patched_client(counting):
        trades = await provider.get_trades(_credentials(private_pem))

    assert [t.external_id for t in trades] == ["tx-1"]
    assert requests.count("/v2/accounts/a1/transactions") == 1


@pytest.mark.asyncio
async def test_an_empty_history_yields_no_trades() -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "0")]

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, {"a1": [_tx_page([])]})):
        assert await provider.get_trades(_credentials(private_pem)) == []


@pytest.mark.asyncio
async def test_an_error_mid_pagination_raises_rather_than_truncating() -> None:
    """Half a history reads as a whole one, so the walk must not return it."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {
        "a1": [
            _tx_page([_transaction("tx-1", "buy", "1", "2")], next_cursor="1"),
            _tx_page([_transaction("tx-2", "buy", "1", "3")]),
        ]
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history, fail_after=1)), pytest.raises(httpx.HTTPStatusError):
        await provider.get_trades(_credentials(private_pem))


@pytest.mark.asyncio
async def test_a_history_longer_than_the_page_cap_raises_rather_than_truncating() -> None:
    """A prefix of someone's trading is not a smaller cost basis, it is a wrong one."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/accounts":
            return httpx.Response(200, json=_page(accounts))
        calls["n"] += 1
        return httpx.Response(
            200,
            json=_tx_page(
                [_transaction(f"tx-{calls['n']}", "buy", "1", "2")],
                next_cursor=f"c{calls['n']}",
            ),
        )

    provider = CoinbaseProvider()
    with (
        patch("app.providers.coinbase.MAX_PAGES", 3),
        _patched_client(handler),
        pytest.raises(RuntimeError, match="partial history"),
    ):
        await provider.get_trades(_credentials(private_pem))


@pytest.mark.asyncio
async def test_zero_balance_wallets_still_give_up_their_history() -> None:
    """A position sold to nothing is exactly where realised gain comes from."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "0")]
    history = {"a1": [_tx_page([_transaction("tx-1", "buy", "1", "2")])]}

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert [t.external_id for t in trades] == ["tx-1"]


@pytest.mark.asyncio
async def test_fiat_wallet_history_is_not_a_trade() -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("cash", "USD", "500", fiat=True)]
    history = {"cash": [_tx_page([_transaction("tx-1", "buy", "1", "2", code="USD")])]}

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        assert await provider.get_trades(_credentials(private_pem)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        # Moves the position but states no basis event of its own.
        _transaction("tx", "send", "1", "2"),
        # Fiat, not a position.
        _transaction("tx", "fiat_deposit", "1", "2"),
        # Income arriving negative is a payout reversed, not a disposal.
        _transaction("tx", "interest", "-1", "-2"),
        # Not settled: a pending buy can still fail, a canceled one never was.
        _transaction("tx", "buy", "1", "2", status="pending"),
        _transaction("tx", "buy", "1", "2", status="canceled"),
        # Nothing to divide by, nothing to identify it, nothing to date it.
        _transaction("tx", "buy", "0", "2"),
        _transaction("", "buy", "1", "2"),
        _transaction("tx", "buy", "1", "2", created_at="not a timestamp"),
        # Four rows for four bounds, and each one has to clear the other
        # three to reach the guard it names: `price` and `quantity` are both
        # NUMERIC(38, 18), where a number past the top fails the write after
        # the rest of the sync is staged, and one below the bottom is rounded
        # to zero and reconciles.
        _transaction("tx", "buy", "1", "1E+21"),
        _transaction("tx", "buy", "1E+19", "0.02", code="SHIB"),
        _transaction("tx", "buy", "1E+21", "1E+21", code="SHIB"),
        _transaction("tx", "buy", "1E-19", "0.02", code="SHIB"),
        # Not a number, and one that raises on the first comparison rather
        # than at the parse.
        _transaction("tx", "buy", "NaN", "2"),
        _transaction("tx", "buy", "1", "Infinity"),
        # Income nothing can price: no spot answer inside the window Coinbase
        # keeps, and a zero-basis lot would reconcile on quantity while
        # understating the basis by the whole reward.
        _transaction("tx", "earn_payout", "4", "0"),
        {"id": "tx", "type": "buy", "status": "completed"},
        {"id": "tx", "type": "buy", "status": "completed", "amount": "nope", "native_amount": "nope"},
        # A well-formed quantity whose value is not an object at all: the row
        # gets as far as being priced, and there is nothing there to price it.
        {
            "id": "tx",
            "type": "buy",
            "status": "completed",
            "amount": {"amount": "1", "currency": "XRP"},
            "native_amount": "nope",
            "created_at": "2024-03-04T18:30:00Z",
        },
        _transaction("tx", "buy", "not a number", "2"),
        # No stated value and no spot price to stand in for one: a trade
        # priced at nothing would be a basis of zero the user never paid.
        _transaction("tx", "buy", "1", "not a number"),
        _transaction("tx", "buy", "1", "0"),
    ],
)
async def test_rows_that_state_no_recordable_trade_are_skipped(row: dict[str, Any]) -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, {"a1": [_tx_page([row])]})):
        assert await provider.get_trades(_credentials(private_pem)) == []


#: Every transaction type Coinbase's own reference enumerates, verbatim
#: (docs.cdp.coinbase.com/coinbase-app/track-apis/transactions, read
#: 2026-08-24), against what each one means for a position, plus the seven a
#: real account emits that the reference does not list. Hand-copied rather
#: than derived from the table under test: a wrong class is a silently wrong
#: cost basis, so changing one has to be done twice, deliberately.
VENDOR_TX_TYPES = {
    "advanced_trade_fill": TX_TRADE,
    "buy": TX_TRADE,
    "clawback": TX_UNRECORDED,
    "derivatives_settlement": TX_UNRECORDED,
    "earn_payout": TX_INCOME,
    "fcm_futures_usdc_sell": TX_TRADE,
    "fcm_futures_usdc_sell_additional_encumberment_rollup": TX_TRADE,
    "fiat_deposit": TX_UNRECORDED,
    "fiat_withdrawal": TX_UNRECORDED,
    "incentives_rewards_payout": TX_INCOME,
    "incentives_shared_clawback": TX_UNRECORDED,
    "intx_deposit": TX_UNRECORDED,
    "intx_withdrawal": TX_UNRECORDED,
    "receive": TX_UNRECORDED,
    "request": TX_UNRECORDED,
    "retail_simple_dust": TX_TRADE,
    "sell": TX_TRADE,
    "send": TX_UNRECORDED,
    "staking_transfer": TX_UNRECORDED,
    "subscription": TX_UNRECORDED,
    "subscription_rebate": TX_INCOME,
    "trade": TX_TRADE,
    "transfer": TX_UNRECORDED,
    "tx": TX_UNKNOWN,
    "unstaking_transfer": TX_UNRECORDED,
    "unsupported_asset_recovery": TX_UNRECORDED,
    "unwrap_asset": TX_TRADE,
    "vault_withdrawal": TX_UNRECORDED,
    "wrap_asset": TX_TRADE,
    # Not in the vendor reference: the reward types a real account emits, and
    # the transfer names from before the Advanced surface.
    "staking_reward": TX_INCOME,
    "inflation_reward": TX_INCOME,
    "interest": TX_INCOME,
    "exchange_deposit": TX_UNRECORDED,
    "exchange_withdrawal": TX_UNRECORDED,
    "pro_deposit": TX_UNRECORDED,
    "pro_withdrawal": TX_UNRECORDED,
}


@pytest.mark.parametrize(("tx_type", "tx_class"), sorted(VENDOR_TX_TYPES.items()))
def test_every_type_the_vendor_enumerates_means_what_it_says(tx_type: str, tx_class: str) -> None:
    """`tx` is the only one left unknown, and the vendor names it that itself."""
    assert _classify_transaction(tx_type) == tx_class


def test_a_type_nobody_has_seen_is_unknown_rather_than_a_trade() -> None:
    assert _classify_transaction("teleportation_reward") == TX_UNKNOWN
    assert _classify_transaction(None) == TX_UNKNOWN
    assert _classify_transaction("") == TX_UNKNOWN


def test_classification_is_case_and_whitespace_insensitive() -> None:
    assert _classify_transaction("  Advanced_Trade_Fill ") == TX_TRADE


@pytest.mark.asyncio
async def test_an_unclassified_type_is_reported_and_reaches_no_ledger(caplog: pytest.LogCaptureFixture) -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {
        "a1": [
            _tx_page(
                [
                    _transaction("tx-1", "teleport", "1", "2"),
                    _transaction("tx-2", "tx", "1", "2"),
                ]
            )
        ]
    }

    provider = CoinbaseProvider()
    with caplog.at_level(logging.WARNING), _patched_client(_history_handler(accounts, history)):
        assert await provider.get_trades(_credentials(private_pem)) == []

    reported = "\n".join(caplog.messages)
    assert "cannot read as a trade" in reported
    assert "teleport" in reported
    assert "tx" in reported


@pytest.mark.asyncio
async def test_a_convert_is_recorded_as_its_two_sides() -> None:
    """Converting USDC into XRP sells one and buys the other, not "a buy".

    Coinbase files the convert once in each wallet, and the sign of each row
    is what says which side it is — so the two land on two different ledgers
    with two different bases.
    """
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "100"), _account("a2", "USDC", "0")]
    history = {
        "a1": [_tx_page([_transaction("tx-convert-xrp", "trade", "100", "50.00")])],
        "a2": [_tx_page([_transaction("tx-convert-usdc", "trade", "-50", "-50.00", code="USDC")])],
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    bought = next(t for t in trades if t.holding_external_id == "a1")
    sold = next(t for t in trades if t.holding_external_id == "a2")
    assert (bought.kind, bought.quantity, bought.price) == (
        "buy",
        Decimal("100"),
        Decimal("0.5"),
    )
    assert (sold.kind, sold.quantity, sold.price) == ("sell", Decimal("50"), Decimal("1"))
    assert "trade" in (bought.notes or "")


@pytest.mark.asyncio
async def test_a_transfer_moves_the_position_without_touching_the_ledger() -> None:
    """Basis travels with a transfer, so recording one invents a lot."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "110")]
    history = {
        "a1": [
            _tx_page(
                [
                    _transaction("tx-in", "receive", "100", "50.00"),
                    _transaction("tx-buy", "buy", "10", "6.00"),
                ]
            )
        ]
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert [t.external_id for t in trades] == ["tx-buy"]


@pytest.mark.asyncio
async def test_an_explicitly_identified_legacy_reward_opens_an_income_lot() -> None:
    """Old rewards called `send` are income only when their row says so."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "6")]
    earn = _transaction("tx-earn", "send", "4", "6.00")
    earn.update(
        {
            "description": "Earn Task",
            "from": {"resource": "user"},
            "network": {"status": "off_blockchain"},
        }
    )
    referral = _transaction("tx-referral", "send", "2", "5.00")
    referral.update(
        {
            "description": ("Congrats! You just earned a $5 bonus for inviting your friend Example to Coinbase."),
            "from": {"resource": "user"},
            "network": {"status": "off_blockchain"},
        }
    )

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, {"a1": [_tx_page([earn, referral])]})):
        trades = await provider.get_trades(_credentials(private_pem))

    assert [(trade.external_id, trade.kind, trade.price, trade.notes) for trade in trades] == [
        ("tx-earn", "buy", Decimal("1.5"), "Coinbase Earn — income at receipt"),
        (
            "tx-referral",
            "buy",
            Decimal("2.5"),
            "Coinbase referral bonus — income at receipt",
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch",
    [
        {"description": "Earn Task"},
        {
            "description": "Earn Task",
            "from": {"resource": "user"},
            "network": {"status": "confirmed"},
        },
        {
            "description": "Earn Task",
            "from": {"resource": "account"},
            "network": {"status": "off_blockchain"},
        },
    ],
)
async def test_a_send_without_complete_reward_provenance_remains_a_transfer(
    patch: dict[str, str] | dict[str, str | dict[str, str]],
) -> None:
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "4")]
    row = _transaction("tx-in", "send", "4", "6.00")
    row.update(patch)

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, {"a1": [_tx_page([row])]})):
        assert await provider.get_trades(_credentials(private_pem)) == []


@pytest.mark.asyncio
async def test_a_reward_is_income_at_receipt_and_opens_a_lot() -> None:
    """Free units would understate basis and overstate the eventual gain."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {"a1": [_tx_page([_transaction("tx-1", "staking_reward", "10", "6.00")])]}

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert len(trades) == 1
    assert trades[0].kind == "buy"
    assert trades[0].quantity == Decimal("10")
    assert trades[0].price == Decimal("0.6")
    assert trades[0].notes == "Coinbase staking_reward — income at receipt"


@pytest.mark.asyncio
async def test_a_disposal_is_never_priced_from_the_spot_table(caplog: pytest.LogCaptureFixture) -> None:
    """The backfill is for income, where there is no execution price to lose.

    A reward is worth what the asset was worth when it landed, which is what
    the spot table answers. A sell has a price of its own, and substituting
    the day's for it moves realised gain by whatever the asset did that day —
    quantity untouched, so nothing downstream would notice. Whether the row
    states its value in the wrong currency or states none at all, it is left
    off rather than repriced.
    """
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {
        "a1": [
            _tx_page(
                [
                    _transaction(
                        "tx-eur", "buy", "4", "9.00", native_currency="EUR", created_at="2025-06-01T12:00:00Z"
                    ),
                    _transaction("tx-unstated", "sell", "-4", "0", created_at="2025-06-01T13:00:00Z"),
                ]
            )
        ]
    }
    asked: list[tuple[str, str]] = []

    provider = CoinbaseProvider()
    with (
        caplog.at_level(logging.WARNING),
        _patched_client(
            _history_handler(
                accounts,
                history,
                spot={("XRP-USD", "2025-06-01"): "2.50"},
                spot_requests=asked,
            )
        ),
    ):
        assert await provider.get_trades(_credentials(private_pem)) == []
    assert asked == []
    # Counted and said once, since a clean sync that derives nothing is
    # otherwise indistinguishable from one with nothing to derive.
    assert "left 2 ledgerable transactions off the ledger" in "\n".join(caplog.messages)


@pytest.mark.asyncio
async def test_income_stated_in_another_currency_is_still_valued_at_the_day() -> None:
    """A reward has no execution price to lose, so the currency it failed to
    state a USD value in makes no difference to what it was worth.
    """
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {
        "a1": [
            _tx_page(
                [
                    _transaction(
                        "tx-1", "interest", "4", "9.00", native_currency="EUR", created_at="2025-06-01T12:00:00Z"
                    )
                ]
            )
        ]
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history, spot={("XRP-USD", "2025-06-01"): "2.50"})):
        trades = await provider.get_trades(_credentials(private_pem))

    assert [(t.kind, t.quantity, t.price) for t in trades] == [("buy", Decimal("4"), Decimal("2.50"))]


@pytest.mark.asyncio
async def test_the_backfill_is_asked_once_per_asset_and_day() -> None:
    """A daily staking payout would otherwise re-ask the same question forever."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {
        "a1": [
            _tx_page(
                [
                    _transaction("tx-1", "staking_reward", "1", "0", created_at="2025-06-01T01:00:00Z"),
                    _transaction("tx-2", "staking_reward", "1", "0", created_at="2025-06-01T23:00:00Z"),
                    _transaction("tx-3", "staking_reward", "1", "0", created_at="2025-06-02T01:00:00Z"),
                ]
            )
        ]
    }
    asked: list[tuple[str, str]] = []

    provider = CoinbaseProvider()
    with _patched_client(
        _history_handler(
            accounts,
            history,
            spot={("XRP-USD", "2025-06-01"): "2.50", ("XRP-USD", "2025-06-02"): "2.60"},
            spot_requests=asked,
        )
    ):
        trades = await provider.get_trades(_credentials(private_pem))

    assert asked == [("XRP-USD", "2025-06-01"), ("XRP-USD", "2025-06-02")]
    assert [t.price for t in trades] == [Decimal("2.50"), Decimal("2.50"), Decimal("2.60")]


@pytest.mark.asyncio
async def test_a_clawback_is_not_a_disposal_at_the_day_it_lands() -> None:
    """A clawback rescinds income; it is priced by the row that takes the
    units back, which for a year-old reward would book that year of
    appreciation as a realised gain on units nobody sold.
    """
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "0")]
    history = {
        "a1": [
            _tx_page(
                [
                    _transaction("tx-payout", "incentives_rewards_payout", "5", "2.50"),
                    _transaction(
                        "tx-clawback", "incentives_shared_clawback", "-5", "-15.00", created_at="2025-01-01T18:30:00Z"
                    ),
                ]
            )
        ]
    }

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert [(t.external_id, t.kind) for t in trades] == [("tx-payout", "buy")]


@pytest.mark.asyncio
async def test_past_the_lookup_cap_the_backfill_stops_asking_and_keeps_the_rest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Refusing the whole history instead would discard every row that needed
    no lookup at all, and skip the recompute `_sync_trades` runs every sync —
    leaving a holding whose quantity is today's and whose basis is last
    sync's.
    """
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    rows = [_transaction("tx-buy", "buy", "10", "25.00")] + [
        _transaction(f"tx-{n}", "staking_reward", "1", "0", created_at=f"2025-06-{1 + n:02d}T12:00:00Z")
        for n in range(6)
    ]
    asked: list[tuple[str, str]] = []
    spot = {("XRP-USD", f"2025-06-{1 + n:02d}"): "2.50" for n in range(6)}

    provider = CoinbaseProvider()
    with (
        caplog.at_level(logging.WARNING),
        patch("app.providers.coinbase.MAX_SPOT_LOOKUPS", 2),
        _patched_client(_history_handler(accounts, {"a1": [_tx_page(rows)]}, spot=spot, spot_requests=asked)),
    ):
        trades = await provider.get_trades(_credentials(private_pem))

    assert len(asked) == 2
    # Once, not once per row past it.
    assert sum("hit the 2-price cap" in m for m in caplog.messages) == 1
    # The stated buy, plus the two rewards priced before the cap was reached.
    assert [t.external_id for t in trades] == ["tx-buy", "tx-0", "tx-1"]


@pytest.mark.asyncio
async def test_a_spot_lookup_failing_for_any_other_reason_raises() -> None:
    """A rate limit is not "this asset has no price"; a half-priced history is
    the confidently wrong cost basis `get_trades` promises never to return.
    """
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {"a1": [_tx_page([_transaction("tx-1", "staking_reward", "4", "0")])]}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/accounts":
            return httpx.Response(200, json=_page(accounts))
        if request.url.path.startswith("/v2/prices/"):
            return httpx.Response(500, json={"errors": [{"id": "internal"}]})
        return httpx.Response(200, json=history["a1"][0])

    provider = CoinbaseProvider()
    with _patched_client(handler), pytest.raises(httpx.HTTPStatusError):
        await provider.get_trades(_credentials(private_pem))


@pytest.mark.asyncio
async def test_a_local_timestamp_is_converted_to_utc() -> None:
    """19:30 in Los Angeles is the next day in UTC, and Coinbase says so."""
    private_pem, _ = _generate_key()
    accounts = [_account("a1", "XRP", "10")]
    history = {"a1": [_tx_page([_transaction("tx-1", "buy", "1", "2", created_at="2024-03-04T19:30:00-08:00")])]}

    provider = CoinbaseProvider()
    with _patched_client(_history_handler(accounts, history)):
        trades = await provider.get_trades(_credentials(private_pem))

    assert trades[0].occurred_at == datetime(2024, 3, 5, 3, 30, tzinfo=UTC)


@pytest.mark.asyncio
async def test_transactions_are_left_to_the_trade_ledger() -> None:
    private_pem, _ = _generate_key()
    assert await CoinbaseProvider().get_transactions(_credentials(private_pem), "a1") == []


@pytest.mark.asyncio
async def test_refresh_credentials_validates_and_passes_through() -> None:
    private_pem, _ = _generate_key()
    credentials = _credentials(private_pem)
    assert await CoinbaseProvider().refresh_credentials(credentials) is credentials
    with pytest.raises(SessionExpiredError):
        await CoinbaseProvider().refresh_credentials({"key_name": KEY_NAME})


def test_provider_identity() -> None:
    provider = CoinbaseProvider()
    assert (provider.name, provider.flow_type) == ("coinbase", "token")
    with pytest.raises(NotImplementedError):
        provider.get_oauth_url("https://example.test", "state")
