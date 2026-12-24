"""The wire formats behind ERC-20 balances: token list, Multicall3, DefiLlama.

A balance is a mapping inside each token's contract, so the chain cannot list
what an address holds. It can answer for contracts it is given: the ones on a
public token list, all of them through Multicall3.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
# Public nodes refuse 1,000 calls in one eth_call and answer 500.
BALANCE_BATCH = 500
# Measured on the public lists: at most one contract per batch never answers.
MAX_UNANSWERED = 3
# Bounded by URL length, not by DefiLlama.
PRICE_BATCH = 100
PRICE_URL = "https://coins.llama.fi/prices/current"
# DefiLlama's confidence is bimodal: liquid markets sit at 0.98 and above.
MIN_PRICE_CONFIDENCE = 0.9
# Polygon's native coin also answers balanceOf here, and is on the list.
NATIVE_ALIASES = frozenset({"0x0000000000000000000000000000000000001010"})

_WORD = 64
_AGGREGATE3 = "0x82ad56cb"  # aggregate3((address,bool,bytes)[])
_BALANCE_OF = "70a08231"  # balanceOf(address)


@dataclass(frozen=True)
class ListedToken:
    contract: str
    symbol: str
    decimals: int


def _word(number: int) -> str:
    return f"{number:064x}"


def parse_token_list(payload: object, chain_id: int) -> list[ListedToken] | None:
    """This chain's tokens, or None when the list cannot say which there are."""
    rows = payload.get("tokens") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    tokens: dict[str, ListedToken] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("chainId") != chain_id:
            continue
        address, symbol, decimals = row.get("address"), row.get("symbol"), row.get("decimals")
        if (
            isinstance(address, str)
            and len(address) == 42
            and address.startswith("0x")
            and isinstance(symbol, str)
            and symbol
            and type(decimals) is int
            and 0 <= decimals <= 255
            and address.lower() not in NATIVE_ALIASES
        ):
            tokens[address.lower()] = ListedToken(address.lower(), symbol, decimals)
    return list(tokens.values()) or None


def balance_call(owner: str, contracts: Sequence[str]) -> str:
    """Calldata asking every contract for ``balanceOf(owner)``, failures allowed."""
    balance_of = _BALANCE_OF + owner[2:].lower().rjust(_WORD, "0")
    size = len(balance_of) // 2
    calls = [
        contract[2:].lower().rjust(_WORD, "0") + _word(1) + _word(96) + _word(size) + balance_of.ljust(2 * _WORD, "0")
        for contract in contracts
    ]
    offsets = [_word(len(calls) * 32 + index * len(calls[0]) // 2) for index in range(len(calls))]
    return _AGGREGATE3 + _word(32) + _word(len(calls)) + "".join(offsets) + "".join(calls)


def decode_balances(result: object, count: int) -> list[int | None] | None:
    """Raw balances in call order, None for a contract that did not answer one.

    None overall when the reply is not ``count`` results, or when so many are
    missing that the node, not the tokens, is at fault: a node short of gas
    fails the later calls of a batch without failing the call.
    """
    if not isinstance(result, str) or not result.startswith("0x"):
        return None
    words = [result[start : start + _WORD] for start in range(2, len(result), _WORD)]
    try:
        if int(words[1], 16) != count:
            return None
        balances: list[int | None] = []
        for index in range(count):
            at = 2 + int(words[2 + index], 16) // 32
            answered = int(words[at], 16) == 1 and int(words[at + 2], 16) == 32
            balances.append(int(words[at + 3], 16) if answered else None)
    except IndexError, ValueError:
        return None
    unanswered = balances.count(None)
    return None if unanswered > MAX_UNANSWERED or unanswered == count > 1 else balances


def parse_prices(payload: object, chain_key: str, contracts: Sequence[str]) -> dict[str, Decimal] | None:
    """Confident USD prices by contract; a contract left out has none."""
    coins = payload.get("coins") if isinstance(payload, dict) else None
    if not isinstance(coins, dict):
        return None
    quoted = {str(key).lower(): coin for key, coin in coins.items()}
    prices: dict[str, Decimal] = {}
    for contract in contracts:
        coin = quoted.get(f"{chain_key}:{contract}")
        if not isinstance(coin, dict):
            continue
        price, confidence = coin.get("price"), coin.get("confidence")
        if (
            isinstance(price, (int, float))
            and isinstance(confidence, (int, float))
            and price >= 0
            and confidence >= MIN_PRICE_CONFIDENCE
        ):
            prices[contract] = Decimal(str(price))
    return prices
