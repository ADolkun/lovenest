"""The SimpleFIN Bridge has no answer yet, or none for now: the sync asks again within limits, then says so."""

import base64
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.providers.base import ProviderUnavailableError
from app.providers.simplefin import SimpleFinProvider
from app.schemas.bank_connection import BankConnectionRead
from app.services.connection_service import handle_oauth_callback, list_provider_accounts, sync_connection
from app.services.notification_service import _connection_wanted
from tests.test_providers_simplefin import _patched_client
from tests.test_sync_rate_limit import _sync_patches

_CREDENTIALS = {"access_url": "https://made:up@bridge.example/simplefin"}
_LOGIN = httpx.BasicAuth("made", "up")._auth_header

type _Answer = httpx.Response | Exception


def _not_ready(location: str = "/simplefin/accounts?version=2") -> httpx.Response:
    return httpx.Response(307, headers={"Location": location}, json={"x-api-message": ["Response not ready yet."]})


def _listing(*, balance: str = "100.00", rows: Sequence[dict[str, object]] = ()) -> httpx.Response:
    now = int(datetime.now(UTC).timestamp())
    account = {
        "id": "made-up-account",
        "name": "Everyday Checking",
        "currency": "USD",
        "balance": balance,
        "balance-date": now,
        "transactions": list(rows),
    }
    return httpx.Response(200, json={"errlist": [], "connections": [], "accounts": [account]})


class _Bridge:
    """Gives the answers in turn, the last one for good, each after `hold` seconds on a clock of its own."""

    def __init__(self, *answers: _Answer, hold: float = 0.5) -> None:
        self.answers = list(answers)
        self.hold = hold
        self.now = 0.0
        self.asked: list[httpx.Request] = []
        self.pauses: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        self.now += self.hold
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)

    async def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds


type _Open = Callable[[_Bridge], _Bridge]


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Generator[_Open]:
    with ExitStack() as stack:

        def open_bridge(bridge: _Bridge) -> _Bridge:
            monkeypatch.setattr("app.providers.simplefin.sleep", bridge.sleep)
            monkeypatch.setattr("app.providers.simplefin.monotonic", lambda: bridge.now)
            stack.enter_context(_patched_client(bridge))
            return bridge

        yield open_bridge


@pytest.mark.parametrize("host", ["", "https://bridge.example", "https://bridge.example:443"])
@pytest.mark.parametrize(("times", "pauses"), [(1, [10.0]), (2, [10.0, 30.0])])
async def test_an_answer_that_is_not_ready_is_asked_for_again(
    opened: _Open, times: int, pauses: list[float], host: str
) -> None:
    bridge = opened(_Bridge(*[_not_ready(f"{host}/simplefin/accounts?version=2")] * times, _listing()))

    [account] = await SimpleFinProvider().get_accounts(_CREDENTIALS)

    assert account.external_id == "made-up-account"
    assert bridge.pauses == pauses
    assert len(bridge.asked) == times + 1
    assert {str(request.url) for request in bridge.asked} == {"https://bridge.example/simplefin/accounts?version=2"}
    assert {request.headers["Authorization"] for request in bridge.asked} == {_LOGIN}


async def test_a_repeat_keeps_the_dates_and_the_account_whatever_the_redirect_says(opened: _Open) -> None:
    bridge = opened(_Bridge(_not_ready(), _listing()))

    await SimpleFinProvider().get_transactions(_CREDENTIALS, "made-up-account", datetime.now(UTC).date())

    first, second = bridge.asked
    assert first.url.params["account"] == "made-up-account"
    assert first.url == second.url


async def test_a_bridge_that_stays_not_ready_is_asked_a_few_times(opened: _Open) -> None:
    bridge = opened(_Bridge(_not_ready()))
    provider = SimpleFinProvider()

    with pytest.raises(ProviderUnavailableError) as error:
        await provider.get_accounts(_CREDENTIALS)
    assert error.value.detail == "not_ready"
    assert len(bridge.asked) == 3

    # The same listing again, for the holdings: the day's quota is the same too.
    with pytest.raises(ProviderUnavailableError):
        await provider.get_holdings(_CREDENTIALS)
    assert len(bridge.asked) == 4


async def test_each_account_has_repeats_of_its_own(opened: _Open) -> None:
    bridge = opened(_Bridge(*[_not_ready(), _not_ready(), _listing()] * 3))
    provider = SimpleFinProvider()
    today = datetime.now(UTC).date()

    await provider.get_accounts(_CREDENTIALS)
    for account in ("made-up-account", "another-account"):
        await provider.get_transactions(_CREDENTIALS, account, today)

    assert [request.url.params.get("account") for request in bridge.asked] == [
        *[None] * 3,
        *["made-up-account"] * 3,
        *["another-account"] * 3,
    ]


async def test_time_spent_on_answers_and_on_silence_counts_towards_the_limit(opened: _Open) -> None:
    bridge = opened(_Bridge(_listing(), httpx.ReadTimeout("no answer"), _not_ready(), hold=80))
    provider = SimpleFinProvider()
    await provider.get_accounts(_CREDENTIALS)
    with pytest.raises(ProviderUnavailableError):
        await provider.get_holdings(_CREDENTIALS)

    with pytest.raises(ProviderUnavailableError):
        await provider.get_transactions(_CREDENTIALS, "made-up-account", datetime.now(UTC).date())

    assert bridge.pauses == []
    assert len(bridge.asked) == 3


async def test_a_slow_job_is_joined_until_the_time_is_up(opened: _Open) -> None:
    bridge = opened(_Bridge(_not_ready(), _listing(), hold=80))
    assert await SimpleFinProvider().get_accounts(_CREDENTIALS)
    assert len(bridge.asked) == 2

    bridge = opened(_Bridge(_not_ready(), hold=80))
    with pytest.raises(ProviderUnavailableError):
        await SimpleFinProvider().get_accounts(_CREDENTIALS)
    assert len(bridge.asked) == 2
    assert bridge.now < 180


async def test_a_request_may_outlast_the_hold_of_the_bridge() -> None:
    async with await SimpleFinProvider()._client() as client:
        assert client.timeout.read is not None
        assert client.timeout.read > 80


@pytest.mark.parametrize(
    ("answer", "detail"),
    [
        (httpx.Response(303, headers={"Location": "https://bridge.example/maintenance"}), "maintenance"),
        (httpx.Response(502), "HTTP 502"),
        (httpx.Response(503, text="<html>Down for maintenance</html>"), "HTTP 503"),
        (httpx.Response(504), "HTTP 504"),
        (httpx.ReadTimeout("no answer"), "ReadTimeout"),
        (httpx.ConnectError("no route"), "ConnectError"),
    ],
    ids=["maintenance", "502", "503", "504", "timeout", "no-connection"],
)
async def test_a_bridge_that_is_down_is_not_asked_again(opened: _Open, answer: _Answer, detail: str) -> None:
    bridge = opened(_Bridge(answer))

    with pytest.raises(ProviderUnavailableError) as error:
        await SimpleFinProvider().get_accounts(_CREDENTIALS)

    assert error.value.detail == detail
    assert len(bridge.asked) == 1


@pytest.mark.parametrize(
    "location",
    [
        "https://elsewhere.example/simplefin/accounts?version=2",
        "https://bridge.example:8443/simplefin/accounts?version=2",
        "http://bridge.example/simplefin/accounts?version=2",
        "/login",
    ],
    ids=["host", "port", "scheme", "path"],
)
async def test_a_redirect_elsewhere_gets_no_request(opened: _Open, location: str) -> None:
    bridge = opened(_Bridge(_not_ready(location)))

    with pytest.raises(httpx.HTTPStatusError):
        await SimpleFinProvider().get_accounts(_CREDENTIALS)

    assert len(bridge.asked) == 1


async def _connection(session: AsyncSession, user: User, workspace: Workspace) -> BankConnection:
    checkpoint = datetime.now(UTC) - timedelta(hours=10)
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        provider="simplefin",
        external_id="made-up-connection",
        institution_name="Contoso Credit Union",
        logo_url="https://contoso.example/logo.png",
        credentials=_CREDENTIALS,
        status="active",
        last_sync_at=checkpoint,
        created_at=checkpoint,
        settings={"sync_assets": False},
    )
    session.add(connection)
    await session.commit()
    return connection


async def test_a_sync_that_finds_the_bridge_unavailable_keeps_its_read_point(
    session: AsyncSession, test_user: User, test_workspace: Workspace, opened: _Open
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    connection_id, workspace_id, user_id = connection.id, test_workspace.id, test_user.id
    today = int(datetime.now(UTC).timestamp()) - 60
    row: dict[str, object] = {"id": "made-up-row", "amount": "-20.00", "description": "Bookshop", "posted": today}
    opened(_Bridge(_listing()))
    # `_sync_patches` is typed for a mock; the provider here is the real one on a made-up bridge.
    with _sync_patches(cast("AsyncMock", SimpleFinProvider())):
        await sync_connection(session, connection_id, workspace_id, user_id)
    before = (await session.get_one(BankConnection, connection_id)).last_sync_at

    # The listing comes with a new balance, then the account's own read stays not ready.
    opened(_Bridge(_listing(balance="80.00"), _not_ready()))
    with (
        _sync_patches(cast("AsyncMock", SimpleFinProvider())),
        pytest.raises(ProviderUnavailableError),
    ):
        await sync_connection(session, connection_id, workspace_id, user_id)

    session.expire_all()
    connection = await session.get_one(BankConnection, connection_id, populate_existing=True)
    failure = BankConnectionRead.model_validate(connection).last_sync_failure
    assert failure is not None
    assert (failure.code, failure.detail) == ("provider_unavailable", "not_ready")
    assert connection.status == "sync_error"
    assert connection.last_sync_at == before
    balances = select(Account.balance).where(Account.connection_id == connection_id)
    assert [float(value) for value in await session.scalars(balances)] == [100.0]

    opened(_Bridge(_listing(balance="80.00", rows=[row])))
    with _sync_patches(cast("AsyncMock", SimpleFinProvider())):
        connection, _, outcome = await sync_connection(session, connection_id, workspace_id, user_id)
    assert (outcome, connection.status, connection.last_sync_failure) == ("refreshed", "active", None)
    imported = select(Transaction.external_id).where(Transaction.workspace_id == workspace_id)
    assert "made-up-row" in set(await session.scalars(imported))


async def test_a_first_import_that_finds_the_bridge_unavailable_says_so(
    session: AsyncSession, test_user: User, test_workspace: Workspace, opened: _Open
) -> None:
    """The connection stays, and its card does not ask for a new setup token."""
    claim = base64.b64encode(b"https://bridge.example/claim").decode()
    opened(_Bridge(httpx.Response(200, text=_CREDENTIALS["access_url"]), _listing(), _not_ready()))

    with patch("app.services.connection_service.get_provider", return_value=SimpleFinProvider()):
        connection = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, claim, provider_name="simplefin"
        )

    assert connection.status == "sync_error"
    assert connection.last_sync_at is None
    assert connection.last_sync_failure is not None
    assert connection.last_sync_failure["code"] == "provider_unavailable"


async def test_the_account_list_in_the_settings_asks_once(
    session: AsyncSession, test_user: User, test_workspace: Workspace, opened: _Open
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    bridge = opened(_Bridge(_not_ready()))

    with (
        patch("app.services.connection_service.get_provider", return_value=SimpleFinProvider()),
        pytest.raises(ProviderUnavailableError),
    ):
        await list_provider_accounts(connection)

    assert len(bridge.asked) == 1


async def test_sync_now_answers_that_the_provider_is_unavailable(
    session: AsyncSession,
    client: AsyncClient,
    auth_headers: dict[str, str],
    test_user: User,
    test_workspace: Workspace,
    opened: _Open,
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    opened(_Bridge(_not_ready()))

    with patch("app.services.connection_service.get_provider", return_value=SimpleFinProvider()):
        response = await client.post(f"/api/connections/{connection.id}/sync", headers=auth_headers)

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "provider_unavailable"


async def test_a_long_outage_is_told_after_three_failures(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    connection = await _connection(session, test_user, test_workspace)
    failure = {"code": "provider_unavailable", "at": datetime.now(UTC).isoformat(), "detail": "not_ready"}
    for failures, told in ((2, None), (3, "provider_unavailable")):
        connection.settings = {
            "last_sync_failure": failure,
            "sync_backoff": {"failures": failures, "not_doubled": failures},
        }
        codes = [item.data["code"] for item in _connection_wanted(connection, [test_user.id])]
        assert codes == ([told] if told else [])
