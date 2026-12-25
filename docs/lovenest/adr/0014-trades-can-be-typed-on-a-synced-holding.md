# Trades can be typed on a synced holding, and the provider's rows stay closed

Upstream's ADR 0081 leaves a synced holding read-only: a trade typed on it is
refused, and so is a buy by ticker that would land on it. This fork does not
follow that. On a holding with a bank, exchange or wallet connection, a person
can add a buy or a sell, buy into it by ticker, and edit or delete a trade they
typed or imported.

A provider states what is held today and often not how it came to be. A wallet
read reports no purchases, and an exchange history can stop short of the whole
story (Lovenest ADR 0007). Tax lots and cost basis come from the trade ledger
alone (Lovenest ADR 0002), so without typed trades those holdings would have
neither, with no way to supply them. This fork allowed it before upstream's
rule arrived.

## What stays the provider's

The units. `recompute_and_cache` leaves them at the reported figure when a
person changes the ledger, so a typed buy adds history and does not add shares
the provider has not seen.

The rows the provider reported. `_raise_if_provider_trade` in
`services/asset_transaction_service.py` answers 409 to an edit or a delete of
one, because the sync rewrites those rows and would undo the change without
saying so. Before upstream's version this fork allowed both.

Splits are refused on a synced holding, as before: the provider's units already
reflect one. A sell ahead of the buys that cover it is refused, as on any
holding.

## Consequences

A typed trade writes cost basis from the ledger at once, whether or not the
ledger adds up to the reported units, so a part-recorded history shows the basis
of the part that is recorded. The reconciliation of Lovenest ADR 0007 belongs to
the sync, which derives nothing from a ledger that does not reconcile and so
does not correct that figure either. A provider that states a purchase price of
its own still overwrites that one.

Carried by `tests/test_asset_synced_hand_trades.py` and
`tests/test_asset_transactions_api.py`.
