# A lapsed sign-in at one bank is recorded with the provider's words

One SimpleFIN connection reads many banks, and "reauthorize this bank" on it does
not say which. For `reauthorize_at_provider` the sync therefore records the names
of the banks or accounts the provider's errors are about, and where an error names
none, the provider's own message.

This departs from two rules. A recorded sync failure otherwise holds codes only
(`_sync_failure_for` in `services/connection_service.py`), because a provider's
text can carry account ids or names. Upstream's ADR 0041 says notification `data`
holds facts, not sentences. Both stay as they are for every other code. The
message is the one SimpleFIN marks as meant for the user, it is cut to a few
lines, and it is read only inside the workspace that owns the connection.

`services/bank_reauth.py` decides what an error is about, and
`providers/simplefin_errors.py` decides which accounts it may concern. The latter
treats `MX-MBR-1` in an account and `MBR-1` in an error as one login. An error
that names no account and no bank, or a login nobody knows, concerns every
account, so their pending holds and checkpoints wait. An unknown login is shown
even on a connection that tracks no account yet. What the person sees as the age
of an account's data does not wait with them: it is the newer of the checkpoint
and the source's balance time (`services/account_data_times.py`). A quiet account
whose balance time does not move still waits with them.

Tests: `backend/tests/test_sync_bank_reauth.py`.
