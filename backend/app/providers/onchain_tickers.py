"""Which listed token symbols may become a holding's ticker.

Positions consolidate on the ticker and a symbol is whatever its issuer chose:
"ETH" on Ethereum's list is The Infinite Garden.
"""

from app.services.cash_equivalent import CASH_EQUIVALENT_TICKERS

# Coins of their own chains, so a token using the name is something else.
_NATIVE_COINS = frozenset(
    "ADA APT ATOM AVAX BCH BNB BTC DOGE DOT ETC ETH HYPE LTC MATIC MON POL SOL SUI TON TRX XLM XMR XRP".split()
)

# Stablecoins share their symbols with lookalikes, so only these contracts get them.
# USDE is pinned without being filed as cash: it is not a guaranteed dollar.
_PINNED_CONTRACTS = {
    "ethereum": {
        "BUSD": "0x4fabb145d64652a948d72533023f6e7a623c7c53",
        "DAI": "0x6b175474e89094c44da98b954eedeac495271d0f",
        "EURC": "0x1abaea1f7c830bd89acc67ec4af516284b1bc33c",
        "FDUSD": "0xc5f0f7b66764f6ec8c8dff7ba683102295e16409",
        "GUSD": "0x056fd409e1d7a124bd7017459dfea2f387b6d5cd",
        "PYUSD": "0x6c3ea9036406852006290770bedfcaba0e23a0e8",
        "TUSD": "0x0000000000085d4780b73119b644ae5ecd22b376",
        "USDC": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
        "USDE": "0x4c9edd5852cd905f086c759e8383e09bff1e68b3",
        "USDP": "0x8e870d67f660d95d5be530380d0ec0bd388289e1",
        "USDT": "0xdac17f958d2ee523a2206206994597c13d831ec7",
    },
    "base": {
        "DAI": "0x50c5725949a6f0c72e6c4a641f24049a917db0cb",
        "EURC": "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42",
        "USDC": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
        "USDE": "0x5d3a1ff2b6bab83b63cd9ad0787074081a52ef34",
        "USDT": "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2",
    },
    "polygon": {
        "BUSD": "0x9c9e5fd8bbc25984b178fdce6117defa39d2db39",
        "DAI": "0x8f3cf7ad23cd3cadbd9735aff958023239c6a063",
        "PYUSD": "0x99af3eea856556646c98c8b9b2548fe815240750",
        "TUSD": "0x2e1ad108ff1d8c782fcbbb89aad783ac49586756",
        "USDC": "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359",
        "USDT": "0x9417669fbf23357d2774e9d421307bd5ea1006d2",
    },
    "solana": {
        "DAI": "EjmyN6qEC1Tf1JxiG1ae7UTJhUxSwk1TCWNWqxWV4J6o",
        "EURC": "HzwqbKZw8HxMN6bF2yFZNrht3c2iXXzpKcFu7uBEDKtr",
        "FDUSD": "9zNQRsGLjNKwCUU5Gq5LR8beUCPzQMVMqKAi3SSZh54u",
        "PYUSD": "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo",
        "USDC": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "USDE": "DEkqHyPN7GMRJ5cArtQFAWefqbZb33Hyf6s5iCwjEonT",
        "USDP": "HVbpJAQGNpkgBaYBZQBR1t7yFdvaYVp2vCQQfKKEN4tM",
        "USDT": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
    },
}


def listed_ticker(chain_key: str, contract: str, symbol: str) -> str | None:
    """The symbol, or None when a holding under it would join another asset."""
    key = symbol.strip().upper()
    if key in _NATIVE_COINS:
        return None
    if key in CASH_EQUIVALENT_TICKERS | {"USDE"} and _PINNED_CONTRACTS.get(chain_key, {}).get(key) != contract:
        return None
    return symbol
