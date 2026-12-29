"""One bank behind a SimpleFIN connection wants a new sign-in; the others carry on."""

import base64
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.providers.simplefin import SimpleFinProvider
from app.providers.simplefin_errors import spares
from app.schemas.bank_connection import BankConnectionRead
from app.services.account_service import get_accounts
from app.services.balance_explanation_service import explain_balance
from app.services.connection_service import handle_oauth_callback, sync_connection
from app.services.notification_service import _connection_wanted
from tests.test_providers_simplefin import _patched_client
from tests.test_sync_rate_limit import _sync_patches

_HEALTHY_BANK = "CON-contoso"
_BROKEN_BANK = "CON-northwind"
_SECOND_LOGIN = "CON-northwind-sam"
_SETUP_TOKEN = base64.b64encode(b"https://bridge.example/claim").decode()
_BRIDGE_TEXT = "Connection to Northwind Bank may need attention. Auth required"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ({"code": "con.auth", "conn_id": _BROKEN_BANK}, True),
        ({"code": "act.failed", "account_id": "other-account", "conn_id": _HEALTHY_BANK}, True),
        ({"code": "con.auth", "conn_id": _HEALTHY_BANK}, False),
        ({"code": "act.failed", "account_id": "mine"}, False),
        ({"code": "gen.auth"}, False),
    ],
    ids=["other-bank", "other-account", "my-bank", "my-account", "untied"],
)
def test_an_error_concerns_only_what_it_names(error: dict[str, str], expected: bool) -> None:
    assert spares({"errlist": [error]}, "mine", _HEALTHY_BANK) is expected


def test_a_bank_error_concerns_an_account_whose_bank_is_unknown() -> None:
    assert not spares({"errlist": [{"code": "con.auth", "conn_id": _BROKEN_BANK}]}, "mine", None)


def test_a_bare_error_line_the_list_does_not_repeat_names_no_account() -> None:
    error = {"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT}
    assert spares({"errlist": [error], "errors": [_BRIDGE_TEXT]}, "mine", _HEALTHY_BANK)
    assert not spares({"errlist": [error], "errors": ["Something else"]}, "mine", _HEALTHY_BANK)
    assert not spares({"errors": [_BRIDGE_TEXT]}, "mine", _HEALTHY_BANK)


def _stamp(days_ago: float) -> int:
    return int((datetime.now(UTC) - timedelta(days=days_ago)).timestamp())


def _row(external_id: str, amount: str, days_ago: int, *, pending: bool = False) -> dict[str, Any]:
    stamp = _stamp(days_ago)
    return {
        "id": external_id,
        "amount": amount,
        "description": "Corner Cafe",
        "transacted_at": stamp,
        "posted": 0 if pending else stamp,
        "pending": pending,
    }


class _Bridge:
    def __init__(self) -> None:
        self.errors: list[dict[str, str]] = []
        self.balance_age = {"acc-contoso": 0, "acc-northwind": 0}
        self.unlisted: set[str] = set()
        self.second_login = False
        # What a read filtered to one account repeats: its own login's errors as the real bridge does, or "all", "none".
        self.filtered_reads = "own"
        self.listing_lines: list[str] = []
        self.rows: dict[str, list[dict[str, Any]]] = {
            "acc-contoso": [_row("hold-contoso", "-20.00", 10, pending=True)],
            "acc-northwind": [_row("hold-northwind", "-30.00", 10, pending=True)],
        }

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/claim":
            return httpx.Response(200, text="https://u:p@bridge.example/simplefin")
        wanted = request.url.params.get_list("account")
        accounts = [
            {
                "id": account_id,
                "name": name,
                "conn_id": bank,
                "currency": "USD",
                "balance": "100.00",
                "balance-date": _stamp(self.balance_age.get(account_id, 0)),
                "transactions": self.rows.get(account_id, []),
            }
            for account_id, name, bank in (
                ("acc-contoso", "Everyday Checking", _HEALTHY_BANK),
                ("acc-northwind", "Travel Card", _BROKEN_BANK),
                *((("acc-sam", "Holiday Card", _SECOND_LOGIN),) if self.second_login else ()),
            )
            if account_id not in self.unlisted and (not wanted or account_id in wanted)
        ]
        connections = [
            {"conn_id": _HEALTHY_BANK, "name": "Contoso Credit Union"},
            {"conn_id": _BROKEN_BANK, "name": "Northwind Bank"},
        ]
        if "acc-northwind" in self.unlisted:
            connections.pop()
        if self.second_login:
            connections.append({"conn_id": _SECOND_LOGIN, "name": "Northwind Bank  Sam"})
        errors = self.errors
        if wanted and self.filtered_reads != "all":
            own = {account[key] for account in accounts for key in ("id", "conn_id")}
            named = [(error, {error.get("conn_id"), error.get("account_id")} - {None}) for error in errors]
            errors = [error for error, names in named if self.filtered_reads == "own" and (not names or names & own)]
        reply: dict[str, object] = {"errlist": errors, "connections": connections, "accounts": accounts}
        if not wanted and self.listing_lines:
            reply["errors"] = self.listing_lines
        return httpx.Response(200, json=reply)


async def _sync(session: AsyncSession, bridge: _Bridge, connection: BankConnection) -> BankConnection:
    connection_id, workspace_id, user_id = connection.id, connection.workspace_id, connection.user_id
    with _patched_client(bridge.respond), _sync_patches(SimpleFinProvider()):
        await sync_connection(session, connection_id, workspace_id, user_id)
    session.expire_all()
    refreshed = await session.get(BankConnection, connection_id)
    assert refreshed is not None
    return refreshed


async def _connected(
    session: AsyncSession,
    bridge: _Bridge,
    user: User,
    workspace: Workspace,
    settings: dict[str, Any] | None = None,
) -> BankConnection:
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        provider="simplefin",
        external_id="bridge",
        institution_name="All banks",
        credentials={"access_url": "https://u:p@bridge.example/simplefin"},
        status="active",
        settings=settings or {},
        created_at=datetime.now(UTC),
    )
    session.add(connection)
    await session.commit()
    return await _sync(session, bridge, connection)


async def _rows(session: AsyncSession) -> dict[str, Transaction]:
    found = await session.scalars(select(Transaction).where(Transaction.source == "sync"))
    return {row.external_id: row for row in found if row.external_id}


async def _break_a_bank(session: AsyncSession, bridge: _Bridge, error: dict[str, str]) -> None:
    """The holds post under new ids, after one earlier read that already missed them."""
    for hold in (await _rows(session)).values():
        hold.sync_metadata = {
            **(hold.sync_metadata or {}),
            "pending_missing_since": (datetime.now(UTC) - timedelta(days=3)).isoformat(),
        }
    await session.commit()
    bridge.errors = [error]
    bridge.balance_age["acc-northwind"] = 20
    bridge.rows = {
        "acc-contoso": [_row("posted-contoso", "-23.00", 9)],
        "acc-northwind": [_row("posted-northwind", "-33.00", 9)],
    }


async def _link_times(session: AsyncSession) -> dict[str, datetime | None]:
    accounts = await session.scalars(select(Account))
    links = {}
    for account in accounts:
        await session.refresh(account, ["connection_links"])
        links[account.external_id or ""] = account.connection_links[0].last_synced_at
    return links


async def _data_ages(session: AsyncSession, connection: BankConnection) -> dict[str, int]:
    found = await get_accounts(session, connection.workspace_id, include_closed=False)
    return {
        link["external_id"]: (datetime.now(UTC) - link["last_data_at"]).days
        for account in found
        for link in account["connection_links"]
    }


async def test_data_that_stopped_arriving_keeps_its_own_time(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    bridge = _Bridge()
    bridge.balance_age["acc-northwind"] = 20
    bridge.errors = [{"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT}]

    connection = await _connected(session, bridge, test_user, test_workspace)

    assert await _data_ages(session, connection) == {"acc-contoso": 0, "acc-northwind": 20}
    assert connection.last_data_at is not None


async def test_connecting_while_a_bank_is_broken_already_names_it(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    bridge = _Bridge()
    bridge.errors = [{"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT}]
    with _patched_client(bridge.respond), _sync_patches(SimpleFinProvider()):
        connection = await handle_oauth_callback(
            session,
            test_workspace.id,
            test_user.id,
            _SETUP_TOKEN,
            provider_name="simplefin",
        )

    read = BankConnectionRead.model_validate(connection)
    assert read.status == "error"
    assert read.last_sync_failure is not None
    assert read.last_sync_failure.names == ["Northwind Bank"]
    assert read.last_data_at is not None


async def test_a_connection_set_to_sync_nothing_is_not_flagged(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    bridge = _Bridge()
    bridge.errors = [{"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT}]

    connection = await _connected(session, bridge, test_user, test_workspace, {"account_allowlist": []})

    assert connection.last_sync_failure is None


@pytest.mark.parametrize("filtered_reads", ["own", "all", "none"])
async def test_one_broken_bank_leaves_the_other_alone(
    session: AsyncSession, test_user: User, test_workspace: Workspace, filtered_reads: str
) -> None:
    bridge = _Bridge()
    bridge.filtered_reads = filtered_reads
    connection = await _connected(session, bridge, test_user, test_workspace)
    assert connection.status == "active"
    checkpoint, links_before = connection.last_sync_at, await _link_times(session)
    error = {"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT}
    await _break_a_bank(session, bridge, error)

    connection = await _sync(session, bridge, connection)

    read = BankConnectionRead.model_validate(connection)
    assert read.status == "error"
    assert read.last_sync_failure is not None
    assert read.last_sync_failure.names == ["Northwind Bank"]
    assert read.last_sync_failure.message is None
    rows = await _rows(session)
    assert rows["hold-contoso"].is_ignored
    assert not rows["hold-northwind"].is_ignored
    assert read.last_sync_at == checkpoint
    assert read.last_data_at is not None
    assert checkpoint is not None
    assert read.last_data_at.replace(tzinfo=None) > checkpoint.replace(tzinfo=None)
    links = await _link_times(session)
    assert links["acc-northwind"] == links_before["acc-northwind"]
    assert links["acc-contoso"] != links_before["acc-contoso"]
    synced: dict[str | None, datetime | None] = {}
    refresh: dict[str | None, str] = {}
    for account in await session.scalars(select(Account)):
        detail = await explain_balance(session, account.workspace_id, account=account, connection=connection)
        synced[account.external_id] = detail.last_successful_sync_at
        refresh[account.external_id] = detail.refresh_status
    assert refresh == {"acc-contoso": "active", "acc-northwind": "error"}
    healthy, broken = synced["acc-contoso"], synced["acc-northwind"]
    assert healthy is not None
    assert broken is not None
    assert healthy > broken
    [wanted] = _connection_wanted(connection, [connection.user_id])
    assert wanted.data["names"] == ["Northwind Bank"]


async def test_a_bare_line_only_the_listing_carries_does_not_hold_a_clean_read(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    bridge = _Bridge()
    connection = await _connected(session, bridge, test_user, test_workspace)
    await _break_a_bank(session, bridge, {"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT})
    bridge.listing_lines = ["Something the list does not repeat"]

    await _sync(session, bridge, connection)

    rows = await _rows(session)
    assert rows["hold-contoso"].is_ignored
    assert not rows["hold-northwind"].is_ignored


async def test_two_logins_at_one_bank_are_each_named_and_the_rest_carry_on(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    bridge = _Bridge()
    bridge.second_login = True
    connection = await _connected(session, bridge, test_user, test_workspace)
    await _break_a_bank(session, bridge, {"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT})
    bridge.errors.append({"code": "con.auth", "conn_id": _SECOND_LOGIN, "msg": _BRIDGE_TEXT})

    connection = await _sync(session, bridge, connection)

    failure = BankConnectionRead.model_validate(connection).last_sync_failure
    assert failure is not None
    assert failure.names == ["Northwind Bank", "Northwind Bank  Sam"]
    rows = await _rows(session)
    assert rows["hold-contoso"].is_ignored
    assert not rows["hold-northwind"].is_ignored


@pytest.mark.parametrize("filtered_reads", ["own", "all", "none"])
async def test_an_error_that_names_nothing_is_shown_and_holds_everything(
    session: AsyncSession, test_user: User, test_workspace: Workspace, filtered_reads: str
) -> None:
    bridge = _Bridge()
    bridge.filtered_reads = filtered_reads
    connection = await _connected(session, bridge, test_user, test_workspace)
    await _break_a_bank(session, bridge, {"code": "con.auth", "msg": _BRIDGE_TEXT})

    connection = await _sync(session, bridge, connection)

    failure = BankConnectionRead.model_validate(connection).last_sync_failure
    assert failure is not None
    assert (failure.names, failure.message) == ([], _BRIDGE_TEXT)
    rows = await _rows(session)
    assert not rows["hold-contoso"].is_ignored
    assert not rows["hold-northwind"].is_ignored
    ages = await _data_ages(session, connection)
    assert ages["acc-contoso"] == 0


async def test_an_account_error_names_the_account(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    bridge = _Bridge()
    connection = await _connected(session, bridge, test_user, test_workspace)
    renamed = await session.scalar(select(Account).where(Account.external_id == "acc-northwind"))
    assert renamed is not None
    renamed.display_name = "Holiday card"
    await session.commit()
    bridge.errors = [{"code": "con.auth", "account_id": "acc-northwind", "msg": _BRIDGE_TEXT}]

    connection = await _sync(session, bridge, connection)

    failure = BankConnectionRead.model_validate(connection).last_sync_failure
    assert failure is not None
    assert failure.names == ["Holiday card"]


async def test_a_connection_that_does_not_track_the_broken_bank_is_not_flagged(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    bridge = _Bridge()
    settings = {"account_allowlist": ["acc-contoso"]}
    connection = await _connected(session, bridge, test_user, test_workspace, settings)
    bridge.errors = [{"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT}]

    connection = await _sync(session, bridge, connection)

    assert connection.status == "active"
    assert connection.last_sync_failure is None


@pytest.mark.parametrize("unlisted", [set(), {"acc-northwind"}], ids=["still-listed", "left-out"])
async def test_a_closed_account_at_the_broken_bank_does_not_flag_the_connection(
    session: AsyncSession, test_user: User, test_workspace: Workspace, unlisted: set[str]
) -> None:
    bridge = _Bridge()
    connection = await _connected(session, bridge, test_user, test_workspace)
    closed = await session.scalar(select(Account).where(Account.external_id == "acc-northwind"))
    assert closed is not None
    closed.is_closed = True
    await session.commit()
    bridge.unlisted = unlisted
    bridge.errors = [{"code": "con.auth", "conn_id": _BROKEN_BANK, "msg": _BRIDGE_TEXT}]

    connection = await _sync(session, bridge, connection)

    assert connection.last_sync_failure is None
