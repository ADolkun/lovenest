"""A watched wallet syncs when its sources answered: node fallback, token reads, unpriced tokens.

Every upstream is faked through httpx.MockTransport; no address here is anybody's wallet.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from decimal import Decimal
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.models.workspace import Workspace
from app.providers import onchain, register_provider
from app.providers.base import PartialHoldings
from app.providers.onchain import CHAINS, SOLANA_TOKEN_PROGRAMS, OnChainProvider
from app.services import account_service
from app.services.connection_service import sync_connection
from tests.test_onchain_holdings_sync import _assets, _connection
from tests.test_providers_onchain import (
    EVM,
    MINT_A,
    MINT_B,
    A,
    _jupiter_row,
    _patched_client,
    _settings,
    _token_account,
    _token_handler,
)

ETHEREUM = CHAINS["ethereum"]
BASE = CHAINS["base"]
OWN_NODE = "https://own.synthetic.invalid/rpc"
ONE_ETH = "0xde0b6b3a7640000"


def _result(value: object) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": value})


def _refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("wrong version number", request=request)


@pytest.mark.parametrize(
    "broken",
    [
        _refused,
        lambda _request: httpx.Response(403),
        lambda _request: _result(None),
        lambda _request: httpx.Response(200, json={"error": {"code": -32000, "message": "no"}}),
    ],
    ids=["connection", "http", "unusable", "rpc-error"],
)
async def test_a_balance_read_goes_on_to_the_next_node(broken: Callable[[httpx.Request], httpx.Response]) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        return broken(request) if request.url.host == "own.synthetic.invalid" else _result(ONE_ETH)

    with _settings(onchain_rpc_urls={"ethereum": OWN_NODE}), _patched_client(handler):
        assert await onchain.native_balance(ETHEREUM, EVM) == Decimal("1")

    assert asked == ["own.synthetic.invalid", httpx.URL(ETHEREUM.default_rpc_url).host]


async def test_a_balance_is_a_gap_only_when_every_node_fails() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(503)

    with (
        _settings(onchain_rpc_urls={"ethereum": OWN_NODE}),
        _patched_client(handler),
        pytest.raises(RuntimeError, match="HTTP 503"),
    ):
        await onchain.native_balance(ETHEREUM, EVM)

    assert asked == [OWN_NODE, *ETHEREUM.default_rpc_urls]


def test_the_deployments_node_comes_first_and_is_not_listed_twice() -> None:
    builtin = ETHEREUM.default_rpc_url

    with _settings(onchain_rpc_urls={"ethereum": OWN_NODE}):
        assert onchain.rpc_urls(ETHEREUM)[:2] == [OWN_NODE, builtin]
        assert onchain.rpc_url(ETHEREUM) == OWN_NODE
    with _settings(onchain_rpc_urls={"ethereum": builtin}):
        assert onchain.rpc_urls(ETHEREUM).count(builtin) == 1


async def test_a_node_that_failed_is_asked_last_for_the_rest_of_the_observation() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "lite-api.jup.ag":
            return httpx.Response(200, json=[])
        asked.append(request.url.host)
        if request.url.host == "own.synthetic.invalid":
            return _refused(request)
        return _result({"value": [] if b"getTokenAccountsByOwner" in request.content else 0})

    with (
        _settings(onchain_rpc_urls={"solana": OWN_NODE}),
        _patched_client(handler),
        patch.object(onchain, "usd_spot_prices", return_value={}),
    ):
        holdings = await onchain.OnChainProvider().get_holdings({"addresses": [f"solana:{'A' * 44}"]})

    assert json.loads(json.dumps(holdings[0].metadata))["onchain_observation"]["complete"] is True
    assert asked.count("own.synthetic.invalid") == 1


def _contract(number: int) -> str:
    return f"0x{number:040x}"


USDC, DUST, NOPRICE, DOUBTED, BROKEN = (_contract(n) for n in range(1, 6))


def _listed(*contracts: str) -> list[dict[str, object]]:
    return [{"chainId": 8453, "address": c, "symbol": f"T{int(c, 16)}", "decimals": 6} for c in contracts]


def _aggregate_targets(data: str) -> list[str]:
    """The contracts an ``aggregate3`` call asks, read back from its ABI encoding."""
    words = [data[10:][i : i + 64] for i in range(0, len(data) - 10, 64)]
    count = int(words[1], 16)
    return ["0x" + words[2 + int(words[2 + i], 16) // 32][24:] for i in range(count)]


def _aggregate_answer(balances: list[int | None]) -> str:
    """``Result[]``: a balance, or a reverted call for None."""

    def word(number: int) -> str:
        return f"{number:064x}"

    bodies = [
        word(0) + word(64) + word(0) if raw is None else word(1) + word(64) + word(32) + word(raw) for raw in balances
    ]
    offsets: list[str] = []
    position = len(bodies) * 32
    for body in bodies:
        offsets.append(word(position))
        position += len(body) // 2
    return "0x" + word(32) + word(len(bodies)) + "".join(offsets) + "".join(bodies)


class _Chain:
    """A token list, a node with Multicall3, and DefiLlama."""

    def __init__(
        self,
        balances: dict[str, int | None],
        *,
        listed: list[dict[str, object]] | None = None,
        prices: dict[str, tuple[str, float]] | None = None,
        down: str | None = None,
    ) -> None:
        self.balances = balances
        self.listed = _listed(*balances) if listed is None else listed
        self.prices = {} if prices is None else prices
        self.down = down
        self.lists = 0
        self.asked: list[int] = []
        self.priced: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "tokens.coingecko.com":
            self.lists += 1
            return httpx.Response(503) if self.down == "list" else httpx.Response(200, json={"tokens": self.listed})
        if host == "coins.llama.fi":
            keys = request.url.path.rsplit("/", 1)[1].split(",")
            self.priced += [key.split(":")[1] for key in keys]
            if self.down == "prices":
                return httpx.Response(503)
            coins = {
                key: {"price": float(price), "confidence": confidence}
                for key in keys
                if (contract := key.split(":")[1]) in self.prices
                for price, confidence in [self.prices[contract]]
            }
            return httpx.Response(200, json={"coins": coins})
        call = json.loads(request.content)
        if call["method"] == "eth_getBalance":
            return _result(ONE_ETH)
        if self.down == "node":
            return httpx.Response(503)
        targets = _aggregate_targets(call["params"][0]["data"])
        self.asked.append(len(targets))
        return _result(_aggregate_answer([self.balances.get(target, 0) for target in targets]))


async def test_only_listed_tokens_with_a_balance_are_held_and_priced() -> None:
    chain = _Chain(
        {USDC: 2_500_000, DUST: 0, "0x" + "ee" * 20: 9},
        listed=_listed(USDC, DUST),
        prices={USDC: ("1.0", 0.99)},
    )
    with _settings(), _patched_client(chain):
        read = await onchain.token_holdings(BASE, EVM)

    [held] = read.items
    assert (held.contract, held.symbol, held.quantity, held.usd_price) == (USDC, "T1", Decimal("2.5"), Decimal("1.0"))
    assert held.trusted
    assert chain.priced == [USDC]
    assert not read.reasons


async def test_a_held_token_without_a_confident_price_is_listed_without_one() -> None:
    chain = _Chain({NOPRICE: 1_000_000, DOUBTED: 1_000_000}, prices={DOUBTED: ("7", 0.83)})
    with _settings(), _patched_client(chain):
        read = await onchain.token_holdings(BASE, EVM)

    assert {(t.contract, t.quantity, t.usd_price) for t in read.items} == {
        (NOPRICE, Decimal("1"), None),
        (DOUBTED, Decimal("1"), None),
    }
    assert not read.reasons


@pytest.mark.parametrize(
    ("down", "reason"),
    [("list", "token_index_unavailable"), ("prices", "token_price_unavailable")],
)
async def test_a_failed_list_or_price_request_is_a_gap_not_an_empty_wallet(down: str, reason: str) -> None:
    with _settings(), _patched_client(_Chain({USDC: 1}, down=down)):
        read = await onchain.token_holdings(BASE, EVM)

    assert read.items == []
    assert read.reasons == {reason}


@pytest.mark.parametrize(
    "chain",
    [
        _Chain({USDC: 1}, listed=[]),
        _Chain({USDC: None, DUST: None, NOPRICE: None}),
    ],
    ids=["empty-list", "no-contract-answers"],
)
async def test_an_unusable_answer_is_a_gap_not_an_empty_wallet(chain: _Chain) -> None:
    with _settings(), _patched_client(chain):
        read = await onchain.token_holdings(BASE, EVM)

    assert read.items == []
    assert read.reasons in ({"token_index_unreadable"}, {"token_inventory_unreadable"})


async def test_balances_no_node_will_give_fail_the_token_read() -> None:
    with _settings(), _patched_client(_Chain({USDC: 1}, down="node")), pytest.raises(RuntimeError, match="HTTP 503"):
        await onchain.token_holdings(BASE, EVM)


async def test_the_token_list_is_kept_for_a_day() -> None:
    chain = _Chain({USDC: 0})
    now = [1000.0]
    with _settings(), _patched_client(chain), patch.object(onchain.time, "monotonic", lambda: now[0]):
        await onchain.token_holdings(BASE, EVM)
        now[0] += 23 * 3600
        await onchain.token_holdings(BASE, EVM)
        assert chain.lists == 1
        now[0] += 2 * 3600
        await onchain.token_holdings(BASE, EVM)
    assert chain.lists == 2


async def test_balances_are_asked_in_batches() -> None:
    chain = _Chain({}, listed=_listed(*(_contract(n) for n in range(1, 1002))))
    with _settings(), _patched_client(chain):
        await onchain.token_holdings(BASE, EVM)
    assert sorted(chain.asked) == [1, 500, 500]


def _solana_wallet(*mints: str, known: dict[str, bool]) -> Callable[[httpx.Request], httpx.Response]:
    """One whole coin of each mint; Jupiter knows those in ``known``, vouched or not."""
    return _token_handler(
        accounts={SOLANA_TOKEN_PROGRAMS[0]: [_token_account(mint, "1000000", 6) for mint in mints]},
        jupiter=[_jupiter_row(mint, f"S{mint[:6]}", "2", vouched) for mint, vouched in known.items()],
        native=10**9,
    )


async def test_a_wallet_with_a_token_nobody_prices_counts_as_synced(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    register_provider("onchain", OnChainProvider)
    conn = await _connection(session, test_user, test_workspace)
    handler = _solana_wallet(MINT_A, MINT_B, known={MINT_A: True})

    with (
        _settings(),
        _patched_client(handler),
        patch.object(onchain, "usd_spot_prices", return_value={"SOL": Decimal("100")}),
    ):
        synced, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert synced.status == "active"
    [account] = await account_service.get_accounts(session, test_workspace.id)
    assert account["balance_explanation"].amount == 102
    assert account["balance_explanation"].coverage == "complete"
    assert account["balance_explanation"].unpriced_count == 1
    unknown = (await _assets(session, conn))[f"solana:{A}:{MINT_B}"]
    assert unknown.name == "NNNN…NNNN · Solana AAAA…AAAA"
    assert unknown.ticker is None
    assert unknown.units == 1
    assert not unknown.is_archived


async def test_the_cap_leaves_out_only_unvouched_tokens_and_keeps_their_old_assets() -> None:
    limit = onchain.MAX_TOKENS_PER_ADDRESS
    vouched = {f"good{i}z".ljust(44, "9"): True for i in range(limit + 1)}
    junk = {f"junk{i}z".ljust(44, "9"): False for i in range(limit + 3)}
    mints = vouched | junk
    provider = OnChainProvider()

    with (
        _settings(),
        _patched_client(_solana_wallet(*mints, known=mints)),
        patch.object(onchain, "usd_spot_prices", return_value={"SOL": Decimal("100")}),
        pytest.raises(PartialHoldings) as raised,
    ):
        await provider.get_holdings({"addresses": [f"solana:{A}"]})

    listed = {h.external_id.rpartition(":")[2] for h in raised.value.holdings}
    assert listed >= set(vouched)
    assert len(listed & set(junk)) == limit
    assert set(raised.value.unreadable) == {f"solana:{A}:{mint}" for mint in set(junk) - listed}
    assert provider.holdings_observation is not None
    assert provider.holdings_observation["complete"] is True
    assert provider.holdings_observation["unreadable_count"] == 0
    assert provider.holdings_observation["unpriced_count"] == limit + 3


async def test_a_contract_that_answers_no_balance_keeps_its_asset_and_is_not_a_gap() -> None:
    chain = _Chain({USDC: 1_000_000, BROKEN: None}, prices={USDC: ("1", 0.99)})
    provider = OnChainProvider()

    with (
        _settings(),
        _patched_client(chain),
        patch.object(onchain, "usd_spot_prices", return_value={"ETH": Decimal("2000")}),
        pytest.raises(PartialHoldings) as raised,
    ):
        await provider.get_holdings({"addresses": [f"base:{EVM}"]})

    assert raised.value.unreadable == [f"base:{EVM}:{BROKEN}"]
    assert provider.holdings_observation is not None
    assert provider.holdings_observation["complete"] is True
    assert provider.holdings_observation["unpriced_count"] == 0


@pytest.mark.parametrize(("dead", "usable"), [(3, True), (4, False)])
async def test_a_batch_with_more_than_a_few_unanswered_contracts_is_not_believed(dead: int, usable: bool) -> None:
    contracts = [_contract(n) for n in range(1, 101)]
    chain = _Chain(dict.fromkeys(contracts[:dead]), listed=_listed(*contracts))
    with _settings(), _patched_client(chain):
        read = await onchain.token_holdings(BASE, EVM)

    assert read.reasons == (set() if usable else {"token_inventory_unreadable"})


BASE_USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"


@pytest.mark.parametrize(
    ("contract", "symbol", "ticker"),
    [
        (DUST, "eth", None),
        (DUST, "Btc", None),
        (DUST, "XRP", None),
        (DUST, "HYPE", None),
        (DUST, "TON", None),
        (DUST, "MON", None),
        (DUST, "USDe", None),
        ("0x5d3a1ff2b6bab83b63cd9ad0787074081a52ef34", "USDe", "USDe"),
        (DUST, "usdc", None),
        (DUST, "SPAXX", None),
        (BASE_USDC, "USDC", "USDC"),
        (DUST, "AERO", "AERO"),
    ],
)
async def test_a_listed_symbol_that_belongs_to_another_asset_is_no_ticker(
    contract: str, symbol: str, ticker: str | None
) -> None:
    listed: list[dict[str, object]] = [{"chainId": 8453, "address": contract, "symbol": symbol, "decimals": 6}]
    chain = _Chain({contract: 2_000_000}, listed=listed, prices={contract: ("3", 0.99)})

    with (
        _settings(),
        _patched_client(chain),
        patch.object(onchain, "usd_spot_prices", return_value={"ETH": Decimal("2000")}),
    ):
        holdings = await OnChainProvider().get_holdings({"addresses": [f"base:{EVM}"]})

    [token] = [h for h in holdings if h.external_id.endswith(contract)]
    assert token.ticker == ticker
    assert token.name.startswith(f"{symbol} · Base")
    assert token.current_value == Decimal("6")


async def test_a_second_solana_token_calling_itself_usdc_does_not_join_the_real_one() -> None:
    handler = _token_handler(
        accounts={SOLANA_TOKEN_PROGRAMS[0]: [_token_account(m, "1000000", 6) for m in (MINT_A, MINT_B)]},
        jupiter=[_jupiter_row(m, "USDC", "1", True) for m in (MINT_A, MINT_B)],
        native=10**9,
    )

    with (
        _settings(),
        _patched_client(handler),
        patch.object(onchain, "usd_spot_prices", return_value={"SOL": Decimal("100")}),
    ):
        holdings = await OnChainProvider().get_holdings({"addresses": [f"solana:{A}"]})

    tickers = {h.external_id.rpartition(":")[2]: h.ticker for h in holdings}
    assert (tickers[MINT_A], tickers[MINT_B]) == ("USDC", None)


async def test_polygons_native_coin_is_not_counted_again_as_a_token() -> None:
    native_contract = "0x0000000000000000000000000000000000001010"
    listed: list[dict[str, object]] = [
        {"chainId": 137, "address": c, "symbol": "POL", "decimals": 18} for c in (native_contract, DUST)
    ]
    chain = _Chain({native_contract: 10**18}, listed=listed)

    with _settings(), _patched_client(chain):
        read = await onchain.token_holdings(CHAINS["polygon"], EVM)

    assert read.items == []
    assert chain.asked == [1]


@pytest.mark.parametrize(
    ("chain", "logged"),
    [(_Chain({USDC: 1, BROKEN: None}), []), (_Chain({USDC: 1}, down="prices"), [1])],
    ids=["unanswered-contract", "gap"],
)
async def test_a_partial_read_is_logged_only_for_a_gap_and_names_no_address(
    chain: _Chain,
    logged: list[int],
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    register_provider("onchain", OnChainProvider)
    conn = await _connection(session, test_user, test_workspace)
    conn.credentials = {"addresses": [f"base:{EVM}"]}
    await session.commit()

    with (
        _settings(),
        _patched_client(chain),
        patch.object(onchain, "usd_spot_prices", return_value={"ETH": Decimal("2000")}),
        caplog.at_level(logging.WARNING, logger="app.services.connection_service"),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert f"base:{EVM}" in await _assets(session, conn)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Partial holdings")]
    assert lines == [f"Partial holdings for connection {conn.id}: {n} scope(s) unreadable" for n in logged]
    assert not any(EVM in line for line in lines)
