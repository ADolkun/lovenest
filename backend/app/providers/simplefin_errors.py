"""Which accounts an error in SimpleFIN's `errlist` is about.

Protocol 2 gives an entry `account_id` when it is about one account and `conn_id` when it is about one
bank's login. An entry with neither, or with a login nobody here knows, could be about any account. The
bridge writes a login with its data provider's prefix in `accounts` and `connections` (`MX-MBR-1`) and
without it in `errlist` (`MBR-1`).
"""

from collections.abc import Collection, Mapping
from typing import Any


def same_login(one: str, other: str) -> bool:
    return one == other or one.endswith(f"-{other}") or other.endswith(f"-{one}")


def known_login(conn_id: str, known: Collection[str]) -> bool:
    return any(same_login(conn_id, login) for login in known)


def logins(payload: Mapping[str, Any]) -> set[str]:
    """Every login a response lists, on its own or on an account."""
    listed: set[str] = set()
    for key in ("connections", "accounts"):
        entries = payload.get(key)
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("conn_id"):
                listed.add(str(entry["conn_id"]))
    return listed


def concerns(error: Mapping[str, Any], account_id: str, conn_id: str | None, known: Collection[str]) -> bool:
    """Whether `error` may be about this account. What cannot be told counts as yes."""
    if error.get("account_id"):
        return str(error["account_id"]) == account_id
    told = str(error.get("conn_id") or "")
    if not told or conn_id is None or same_login(told, conn_id):
        return True
    return not known_login(told, known)


def spares(payload: Mapping[str, Any], account_id: str, conn_id: str | None, known: Collection[str] = ()) -> bool:
    """Whether every error in this response is about some other account."""
    errlist = payload.get("errlist", [])
    messages = payload.get("errors", [])
    if not isinstance(errlist, list) or not isinstance(messages, list):
        return False
    known = {*known, *logins(payload)}
    if any(not isinstance(error, dict) or concerns(error, account_id, conn_id, known) for error in errlist):
        return False
    # `errors` repeats `errlist` as bare text; a line found only there names no account.
    told = [error.get("msg") for error in errlist]
    return all(message in told for message in messages)
