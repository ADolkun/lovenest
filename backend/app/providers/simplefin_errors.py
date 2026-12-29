"""Which accounts an error in SimpleFIN's `errlist` is about.

Protocol 2 gives an entry `account_id` when it is about one account and `conn_id` when it is about one
bank's login. An entry with neither could be about any account.
"""

from collections.abc import Mapping
from typing import Any


def concerns(error: Mapping[str, Any], account_id: str, conn_id: str | None) -> bool:
    """Whether `error` may be about this account. What cannot be told counts as yes."""
    if error.get("account_id"):
        return str(error["account_id"]) == account_id
    if error.get("conn_id"):
        return conn_id is None or str(error["conn_id"]) == conn_id
    return True


def spares(payload: Mapping[str, Any], account_id: str, conn_id: str | None) -> bool:
    """Whether every error in this response is about some other account."""
    errlist = payload.get("errlist", [])
    messages = payload.get("errors", [])
    if not isinstance(errlist, list) or not isinstance(messages, list):
        return False
    if any(not isinstance(error, dict) or concerns(error, account_id, conn_id) for error in errlist):
        return False
    # `errors` repeats `errlist` as bare text; a line found only there names no account.
    told = [error.get("msg") for error in errlist]
    return all(message in told for message in messages)
