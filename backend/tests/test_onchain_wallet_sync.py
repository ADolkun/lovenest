"""A watched wallet syncs when its sources answered: node fallback, token reads, unpriced tokens.

Every upstream is faked through httpx.MockTransport; no address here is anybody's wallet.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from unittest.mock import patch

import httpx
import pytest

from app.providers import onchain
from app.providers.onchain import CHAINS
from tests.test_providers_onchain import EVM, _patched_client, _settings

ETHEREUM = CHAINS["ethereum"]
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
