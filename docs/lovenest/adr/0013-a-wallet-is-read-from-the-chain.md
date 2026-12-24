# A wallet's balances are read from the chain

This amends Lovenest ADR 0010 on where balances come from, which tokens are
listed, and what makes a read incomplete. What it says about Traces stands.

Two wallets stood on "sync error" for weeks. One public node was blocked on the
network, the Blockscout API that listed ERC-20 balances began answering every
program with a browser challenge, and one token without a price made a whole
total unknown. None of the three was the wallet's fault, and the last could be
caused by anyone who sent it a token.

## Several nodes, one for a history

`rpc_urls` in `providers/onchain.py` orders the deployment's own node
(`ONCHAIN_RPC_URLS`) before the built-in ones, and a balance read goes on to the
next one on a connection error, a timeout, an HTTP error or an answer it cannot
use. It is a gap only when all of them fail. A node that failed is asked last
for the rest of that observation.

What a history or a Trace walks stays on the first node, because its cursors and
archives name their source. The first built-in node of each chain therefore has
to work on its own. A Trace's balance reads are ordinary balance reads and fall
back like any other. EVM ordinary and internal transactions are listed by an
index, not by a node.

This means a public node learns a watched or traced address whenever the
deployment's own node fails to answer a balance read.

The first built-in node of Ethereum and Polygon changed. A deployment without
its own node for them must restart a saved history collection or Trace on those
chains; the stored evidence stays.

## A public token list instead of an index

The chain answers `balanceOf` for a contract it is given, but cannot list what
an address holds. So the provider asks every contract on CoinGecko's per-chain
token list, in batches through Multicall3 (`providers/onchain_erc20.py`), and
prices what is held with DefiLlama. Neither needs a key or an account.

Being on the list is what vouches for a token's price. Its symbol becomes a
ticker only where that cannot join it to another asset
(`providers/onchain_tickers.py`): never under the name of a major chain's own
coin, and under a stablecoin's or money-market fund's name only for the pinned
contract. Positions consolidate on the ticker across every account, so a token
named like anything else the household holds, a stock or a token such as UNI,
would still join it; no list here can name those. A token that is not on the list is not seen, and the connect dialog
says so. CoinGecko's lists were chosen over Uniswap's for coverage: on
2026-12-24 they named 5,610, 2,748 and 748 tokens on Ethereum, Base and Polygon,
against 489, 200 and 197. Their symbols are not unique.

A price counts when DefiLlama's confidence reaches `MIN_PRICE_CONFIDENCE`. That
is confidence in the price, not in the depth of the market: a large airdrop of a
thinly traded listed token is valued at its quoted price.

A contract that gives no balance keeps whatever asset it had. It is the one
unread thing that is not a gap, so that one broken token cannot fail a wallet.

## A token without a price is not a failure

A **gap** is what could not be read: a node, the token list, or a price request
failed. The total is then unknown and the old values stay.

A position that was read and has no trusted price is listed with its quantity,
has no value, and is counted by `unpriced_count`, which the balance explanation
shows. It does not make the observation incomplete. A Solana mint that Jupiter
does not know is listed under its short address.

This replaces Lovenest ADR 0010's rule that a token is listed only if the index can price
it. `MAX_TOKENS_PER_ADDRESS` now bounds unvouched tokens alone; the ones it
leaves out keep their assets and are counted as unpriced.

## Outbound calls

This extends the table in ADR 0016. All of these happen only with
`ONCHAIN_ENABLED` and a watched wallet, or a Trace someone asked for.

| Call | Where |
|---|---|
| Public chain nodes and Esplora indexers (`Chain.default_rpc_urls`) | `providers/onchain.py` |
| Coinbase spot prices for native coins | `providers/coinbase.py` |
| CoinGecko token lists, kept for a day | `providers/onchain.py` |
| DefiLlama prices | `providers/onchain.py` |
| Jupiter token data | `providers/onchain.py` |
| Blockscout, for EVM history only | `providers/onchain.py`, `providers/evm_history.py` |
| Etherscan, when a key is set | `providers/onchain.py`, `providers/evm_history.py` |

## Without Blockscout

Blockscout is still the keyless source of EVM history, and its public API
refuses programs. Until `ETHERSCAN_API_KEY` is set, a Trace on Ethereum, Base or
Polygon finds no transfers, and a history collection finds no ordinary or
internal transactions; it discovers ERC-20 transfers only as far as the node's
log limits allow. Solana and Bitcoin are unaffected.

Carried by `tests/test_onchain_wallet_sync.py`.
