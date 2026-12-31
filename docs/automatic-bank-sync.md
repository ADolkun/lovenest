# Automatic bank synchronization

`BANK_SYNC_MIN_INTERVAL_HOURS` controls how old the last successful bank sync
must be before a connection is eligible for automatic synchronization.
The default is **4 hours**, preserving the previous behavior. Any finite,
positive number of hours within Python's supported date range is accepted;
zero, negative/non-finite values and intervals that overflow the sync cutoff
fail startup validation.

Celery beat still checks hourly. Connections with no previous successful sync
remain eligible, and manual/on-demand synchronization is unchanged. A connection
is selected only when `last_sync_at` is strictly older than the cutoff, as before;
therefore the actual period can be longer than the configured minimum by up to
one polling tick (plus execution time). Startup-triggered automatic syncs use
the same eligibility filter.

## PSD2 unattended access

Banks may limit unattended account-information access to **four times per day**
under [Article 36(5)(b) of Delegated Regulation (EU) 2018/389](https://eur-lex.europa.eu/eli/reg_del/2018/389/oj).
For those banks, set `BANK_SYNC_MIN_INTERVAL_HOURS=6` in the worker environment.
The supplied development and production Compose files pass it through the shared
backend environment to API/worker/beat processes. Restart processes after changing
configuration. This setting applies to all bank providers, not just Enable Banking.

This is a spacing policy, **not a strict rolling request quota**: failures and
rate-limited runs do not advance `last_sync_at`. The scheduler then backs off a
connection whose scheduled syncs keep failing, doubling the wait per failure up
to a day, never earlier than a provider's `Retry-After`, and six hours after a
rate limit that names none (`app/tasks/sync_tasks.py`); any successful sync
clears the backoff. A provider that is unavailable (`ProviderUnavailableError`)
is tried again at the normal interval, without doubling. Plugin connections follow their plugin's schedule. Manual syncs, multiple connections to the same bank and paginated
or retried provider requests may also consume access. A six-hour interval alone
does not guarantee compliance with every bank's per-resource accounting policy.
There is no change to provider refresh strategy or transaction fetch windows.

## When the SimpleFIN Bridge is not ready

The bridge holds a request for up to 80 seconds and then redirects to the same
address: asked again, it goes on with the job it already started. A sync repeats
its own request after a pause (`SIMPLEFIN_REPEAT_PAUSES` in
`app/providers/simplefin.py`). The listings of one sync share their few repeats,
and each account has its own, because the bridge counts requests per day in the
same way and may count a repeat. `SIMPLEFIN_REPEAT_LIMIT` is how far into a sync
a repeat may still start. The account list in a connection's settings asks once:
the dialog offers a retry. The sync never sends a request to an address the
bridge redirects to. After the last repeat, and at once for a redirect to
`/maintenance`, a 502, 503 or 504, or no answer at all, the sync ends as
`provider_unavailable` and keeps every checkpoint.

A sync holds its connection's row lock while it waits. Until it ends, a save of
that connection's settings waits, disconnecting it answers `sync_in_progress`,
and whatever writes investments in the workspace, another connection's sync
included, answers `investment_busy` (`lock_workspace` in
`app/services/owned_transfer_service.py`).

## SimpleFIN pending authorizations

A pending authorization is a provider observation, not a settled purchase.
SimpleFIN can remove it after cancellation or replace it with one or several
posted transactions with different IDs and amounts. Date-only timestamps and
merchant text cannot safely identify which posted row replaced a hold.
Differently keyed SimpleFIN pending and posted rows therefore remain separate;
exact-ID posting still upgrades the existing row and preserves its annotations.
Repeated pending observations retain the original authorization snapshot until
posting, including when the authorization amount changes.

The sync rechecks active pending rows within a bounded one-year history horizon,
using 45-day requests. Older or undated holds require manual review. A hold is
retired only inside a successfully read date window, after two source observations
at least two days apart report it absent and its source date is at least seven
days old. Coverage requires the account and transaction list to be present, every
row to parse, no provider error that may concern the account, and a fresh source
balance timestamp. An error naming another account or another known bank login
does not concern it; one naming neither, or a login the listing and the connection
do not know, concerns every account. The bridge prefixes a login with its data
provider in `accounts` and not in `errlist`, so the two spellings are one login.
Repeated reads of the same cached observation do not advance this lifecycle.
A balance timestamp is only a freshness guard, not proof of cancellation.
Missing/closed/excluded accounts and incomplete reads never establish absence.

Retirement sets the existing ignore flag, retaining the row, amount, pending
status, bank payload, notes, category and attachments. App-owned `sync_metadata`
records why and when it happened, separately from bank `raw_data`. Conditional
writes prevent a concurrent user ownership change from being overwritten, and
manual claims merge the latest retirement audit at flush time. The row remains
available in ledger views and no longer counts in monetary totals. An exact-ID
posted return or a newer complete feed containing the hold restores only an
ignore owned by sync. A manual financial edit (status, type,
currency, account, FX override, bill cycle, P&L exclusion, payback or splits
among people or categories; amounts and dates are provider-owned, see below),
ignore toggle or ignore rule takes ownership away from automatic reconciliation.
A financial value or people split sent back unchanged, as the edit dialog does on
every save, is not an edit. Legacy rows whose bank evidence
disagrees with their stored financial fields are left for review. Downgrading
restores sync-owned ignores before removing audit storage; user ignores remain.
Legitimate long holds that remain in the feed are never retired merely because of age.

The migration only adds nullable audit storage; it does not repair historical
transactions. Existing stale rows need subsequent qualifying observations, or a
separately reviewed manual ignore. Posted purchases and refunds are not expired.

## Synchronized transaction edits

Synchronized amounts and booking dates remain provider-owned: changing either
through a transaction edit is rejected with HTTP 400; supplying its existing value
is allowed. Resubmitting unchanged amount, currency, or date values preserves the
stored FX conversion; actual currency edits and explicit FX overrides still apply.
Installment-scoped edits validate every affected row before updating.
Editing a manual transfer leg cannot change its synchronized counterpart's amount,
date, derived FX values, or effective date. Description, notes, and explicitly
requested category propagation remain available. The "post today" action rejects
synchronized anchors; a synchronized counterpart only receives the posted status.
