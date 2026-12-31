"""SimpleFIN Bridge provider.

SimpleFIN (https://www.simplefin.org) is a read-only financial interchange
protocol. The user gets a Setup Token from a SimpleFIN server (typically the
SimpleFIN Bridge at https://bridge.simplefin.org), pastes it into Securo,
and Securo claims an Access URL that embeds Basic Auth credentials. From then
on, ``GET {access_url}/accounts?version=2`` returns accounts + transactions
+ holdings in a single JSON document.

The protocol is intentionally simple: there's no OAuth dance, no widget, no
on-demand refresh, no MFA. Every read goes to the bridge, which pulls from
the bank on its own schedule. Rate limits (24 req/day per access token for
the all-accounts endpoint, plus per-account quotas) are documented at
https://beta-bridge.simplefin.org/info/developers — we don't try to enforce
them client-side; the bridge surfaces warnings in the ``errlist`` response.

All SimpleFIN-specific shapes (Setup Token base64, ``errlist`` codes, 45-day
window, ``balance-date`` epoch seconds) are contained in this module.
"""
from __future__ import annotations

import base64
import binascii
import logging
import re
from asyncio import sleep
from collections.abc import Collection, Iterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from time import monotonic
from typing import Any, Optional
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from app.agents.services.crypto import decrypt, encrypt
from app.core.config import Settings
from app.providers.favicon import favicon_url_for
from app.providers.simplefin_errors import concerns, logins, spares
from app.providers.base import (
    AccountData,
    BankProvider,
    ConnectionData,
    HoldingData,
    ProviderUnavailableError,
    ProviderUserActionRequired,
    SessionExpiredError,
    TransactionData,
    TransactionCoverage,
    iso_currency as _iso_currency,
    normalize_ticker as _ticker,
    to_decimal as _to_decimal,
)

logger = logging.getLogger(__name__)

# The Bridge warns (gen.api) above its recommended 45-day request range.
# Stay within that range: warned/truncated reads cannot establish absence.
SIMPLEFIN_MAX_WINDOW_DAYS = 45
SIMPLEFIN_DEFAULT_HISTORY_DAYS = 45  # routine overlap, not the per-request cap
SIMPLEFIN_INITIAL_HISTORY_DAYS = 365  # ~1 year backfill on first connect
# The bridge holds a request for up to 80 s, then redirects to the same address: asked again, it goes on with the job
# it already started.
SIMPLEFIN_HTTP_TIMEOUT = 100.0
# The pauses before asking again. The bridge allows 24 listings a day, and as many reads of each account, and may count
# each repeat: about 5 scheduled syncs, each with 2 listings and these 2 repeats, leave room for a manual one.
SIMPLEFIN_REPEAT_PAUSES = (10.0, 30.0)
# No repeat starts later than this into a sync, so that its answer, however slow, still comes within the 300 s that the
# proxy (frontend/default.conf.template) gives "Sync now".
SIMPLEFIN_REPEAT_LIMIT = 180.0
_NOT_READY = "not_ready"

# Error codes that signal the user must re-authorize via the Bridge (the
# stored Access URL is no longer valid). Everything else under con.* / act.*
# is treated as transient and surfaces as a warning, not a hard failure.
_REAUTH_ERROR_CODES = frozenset({"gen.auth", "con.auth"})


def _decode_setup_token(raw: str) -> str:
    """Decode a SimpleFIN Setup Token (Base64-encoded URL).

    The token comes straight from the Bridge's setup page; users paste it in
    with surrounding whitespace and sometimes line breaks, so we normalize.
    """
    cleaned = "".join(raw.split())
    if not cleaned:
        raise ValueError("SimpleFIN setup token is empty")
    # Re-pad to a multiple of 4; SimpleFIN tokens are technically already
    # padded but pasted versions sometimes lose the trailing '='.
    padding = (-len(cleaned)) % 4
    cleaned = cleaned + ("=" * padding)
    try:
        decoded = base64.b64decode(cleaned, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise ValueError("SimpleFIN setup token is not valid base64") from exc
    if not decoded.startswith(("http://", "https://")):
        raise ValueError("SimpleFIN setup token did not decode to a URL")
    return decoded


def _epoch_to_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    try:
        seconds = int(value)
        if seconds <= 0:
            return None
        # UTC, not the app timezone: banks send date-only postings as noon UTC
        # or as the bank's local midnight, which a US-zone conversion would
        # move to the previous day. Actual Budget's importer does the same.
        return datetime.fromtimestamp(seconds, tz=timezone.utc).date()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _balance_metadata(raw: dict, *, has_errors: bool) -> dict:
    # https://www.simplefin.org/protocol.html: balance-date is the source
    # balance timestamp. Holdings' `created` is not a valuation timestamp.
    observed_at = None
    try:
        timestamp = raw.get("balance-date")
        seconds = int(timestamp) if isinstance(timestamp, (str, int)) and not isinstance(timestamp, bool) else 0
        if seconds > 0:
            observed_at = datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    holdings = raw.get("holdings")
    complete = isinstance(holdings, list) and not has_errors and all(
        isinstance(h, dict) and h.get("id") and _to_decimal(h.get("market_value")) is not None
        for h in holdings
    )
    return {
        "observed_at": observed_at, "observation_basis": "source",
        "value_available": _to_decimal(raw.get("balance")) is not None,
        "currency_available": _iso_currency(raw.get("currency")) is not None,
        "coverage": "complete" if _to_decimal(raw.get("balance")) is not None and not has_errors else "unknown",
        "holdings_count": len(holdings) if isinstance(holdings, list) else None,
        "holdings_complete": complete,
    }


def _accounts_url_and_auth(access_url: str) -> tuple[str, Optional[tuple[str, str]]]:
    parsed = urlsplit(access_url.rstrip("/"))
    if parsed.username is None:
        return f"{access_url.rstrip('/')}/accounts", None
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    url = urlunsplit((parsed.scheme, host, f"{parsed.path}/accounts", parsed.query, ""))
    return url, (unquote(parsed.username), unquote(parsed.password or ""))


def _why_unavailable(resp: httpx.Response) -> str | None:
    """Why the bridge has no data for now, or None when this answer says something else."""
    if resp.status_code in {502, 503, 504}:
        return f"HTTP {resp.status_code}"
    if resp.next_request is None:
        return None
    asked, told = resp.request.url, resp.next_request.url
    if told.path.rstrip("/").endswith("/maintenance"):
        return "maintenance"
    same = (told.scheme, told.host, told.port, told.path) == (asked.scheme, asked.host, asked.port, asked.path)
    return _NOT_READY if same else None


def _redact_userinfo(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.username is None:
        return url
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, f"***:***@{host}", parsed.path, parsed.query, parsed.fragment))


def _build_holding_data(
    raw: dict,
    account_currency: str,
    account_external_id: Optional[str],
    account_name: Optional[str] = None,
) -> Optional[HoldingData]:
    """Map one SimpleFIN holding row to HoldingData.

    Returns None for rows the sync must drop: no id to key an upsert on, or no
    market value, which is the only figure SimpleFIN always reports — without
    it there is no position to record.
    """
    holding_id = str(raw.get("id") or "")
    if not holding_id:
        return None
    market_value = _to_decimal(raw.get("market_value"))
    if market_value is None:
        return None
    shares = _to_decimal(raw.get("shares"))
    cost_basis = _to_decimal(raw.get("cost_basis"))
    return HoldingData(
        external_id=holding_id,
        name=raw.get("description") or raw.get("symbol") or holding_id,
        currency=_iso_currency(raw.get("currency"), account_currency) or account_currency,
        ticker=_ticker(raw.get("symbol")),
        current_value=market_value,
        quantity=shares,
        unit_price=market_value / shares if shares else None,
        # SimpleFIN's `purchase_price` is per share; ours is the total cost
        # basis, which is `cost_basis` here. Without one the holding records no
        # basis at all: deriving from shares × per-share price would read as a
        # reported total (issue #72). A zero counts as missing — bridges send
        # 0.00 for "not populated", and a real zero basis would report the
        # whole market value as gain.
        purchase_price=cost_basis or None,
        # No purchase_date: SimpleFIN exposes no acquisition date. `created` is
        # when the aggregator first saw the holding, so using it stamps every
        # synced position with the sync date and silently breaks any
        # holding-period figure. Left unset instead; real acquisition dates
        # come from the one-time export.
        isin=raw.get("isin"),
        account_external_id=account_external_id,
        account_name=account_name,
        metadata={
            "symbol": raw.get("symbol"),
            "cost_basis": str(raw.get("cost_basis"))
            if raw.get("cost_basis") is not None
            else None,
        },
    )


# Words that name a credit card, in the languages the bridge's connectors
# carry. A bare "card" is not one of them: "debit card" and "credit union"
# both contain a card word and neither is a card (issue #352).
_CREDIT_CARD_WORDS = (
    "credit card",
    "creditcard",
    "visa",
    "mastercard",
    "master card",
    "amex",
    "american express",
    "carta di credito",
    "carte de crédit",
    "cartão de crédito",
)
_SAVINGS_WORDS = ("savings", "saving", "poupança", "poupanca")
_CHECKING_WORDS = ("checking", "chequing", "conta corrente")
# A word that reads like a card's but names something else; the card match is
# skipped for these, so "Debit Card" stays a cash account.
_NOT_A_CARD_WORDS = ("debit", "débito", "debito", "credit union")


def _infer_account_type(name: str, balance: Decimal) -> str:
    """The best default type for an account SimpleFIN does not type.

    The protocol exposes no account-type field, so every account used to land
    as ``checking`` and the user had to fix each card, savings and brokerage
    one by hand after the first connect (issue #352). This is only a default:
    the type override the user picks survives every later sync (#271 / #305),
    so a wrong guess costs the one click it already cost for every account.

    The name is read before the sign, so an overdrawn checking account is not
    taken for a card. Only a name that says nothing leaves the sign to decide,
    where a negative balance means what the account owes — how this protocol
    reports a card.
    """
    lowered = " ".join((name or "").lower().split())

    def says(words: tuple[str, ...]) -> bool:
        # Whole words only: "Visalia Money Market" is not a Visa card.
        return any(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered) for word in words)

    is_cash = says(_SAVINGS_WORDS + _CHECKING_WORDS)
    says_card = says(_CREDIT_CARD_WORDS)
    says_not_a_card = says(_NOT_A_CARD_WORDS)
    if says_card and not says_not_a_card and not is_cash:
        return "credit_card"
    if says(_SAVINGS_WORDS):
        return "savings"
    if is_cash:
        return "checking"
    return "credit_card" if balance < 0 else "checking"


def _account_currency(raw_acc: dict) -> str:
    """The currency an account is stored in, as ``_parse_accounts`` stores it.

    Every read of an account's currency goes through here. ``get_holdings``
    used to fall back to the raw value, so a loosely formatted account
    currency (``"usd"``, or a custom-currency URL, which the SimpleFIN spec
    allows) gave a holding without its own currency a different label from
    its account. The sync matches the two exactly before deducting the
    holding from the balance, so the portfolio was counted twice again
    (issue #343); a URL would also overflow ``assets.currency``.
    """
    return _iso_currency(raw_acc.get("currency"), "USD") or "USD"


def _surface_errors(
    errlist: list[dict], context: str, *, has_usable_data: bool = False
) -> list[dict]:
    """Raise for auth errors only when the response has no usable data.

    SimpleFIN's spec says: *Always show those errors to your end users.* The
    Bridge can return top-level ``con.auth`` warnings for one institution while
    still returning fresh account data for other institutions under the same
    Access URL. In that partial-success case, log the warning and keep the sync
    moving so one stale sub-connection does not block every healthy account.
    """
    if not errlist:
        return []
    reauth = [e for e in errlist if (e.get("code") or "").lower() in _REAUTH_ERROR_CODES]
    if reauth and not has_usable_data:
        first = reauth[0]
        raise ProviderUserActionRequired(
            first.get("msg") or first.get("message") or "Reauthorize at SimpleFIN Bridge",
            code="credentials_invalid",
            help_url="https://bridge.simplefin.org/",
        )
    for entry in errlist:
        logger.warning(
            "SimpleFIN %s warning code=%s msg=%s",
            context,
            entry.get("code"),
            entry.get("msg") or entry.get("message"),
        )
    return reauth


def _positions_value(raw_acc: dict) -> Decimal:
    """Market value of the positions SimpleFIN lists inside this account.

    SimpleFIN returns a brokerage as one account whose ``balance`` is the
    whole portfolio (positions plus cash), with the positions themselves
    under ``holdings``. The holdings sync stores those as assets, so the
    account balance would count the same money again (issue #343, the
    SimpleFIN shape of #843). The provider only reports the portion here;
    the sync decides whether to subtract it, and only while a live holding
    is counted for this account (connection_service._auto_invested_deductions).

    Counts a position only when it carries an id and a market value (the
    same two things get_holdings requires before importing it) and is
    quoted in the account's currency; a position in another currency cannot
    be subtracted from this balance, so it is left in. Not clamped to the
    balance: positions worth more than the balance mean a margin debit, and
    the negative cash residual is what the reports count as the liability,
    so net worth still equals the balance the broker reported.
    """
    acc_currency = _account_currency(raw_acc)
    total = Decimal("0")
    for raw in raw_acc.get("holdings") or []:
        if not isinstance(raw, dict):
            continue
        if not str(raw.get("id") or ""):
            continue
        value = _to_decimal(raw.get("market_value"))
        # NaN would raise on the comparison below; Infinity is not a value.
        if value is None or not value.is_finite() or value <= 0:
            continue
        if (_iso_currency(raw.get("currency"), acc_currency) or acc_currency) != acc_currency:
            continue
        total += value
    return total


class SimpleFinProvider(BankProvider):
    """SimpleFIN Bridge connector."""

    def __init__(self, settings: Settings | None = None) -> None:
        super().__init__(settings)
        self.action_required_warnings: list[dict] = []
        # Structurally incomplete/partial reads, even when rows can be imported.
        # Missing source freshness withholds coverage without freezing cursors.
        self.incomplete_account_ids: set[str] = set()
        self._transaction_coverage: dict[str, TransactionCoverage] = {}
        # What the last account listing said: each account's bank login, and that bank's name.
        self.account_conn_ids: dict[str, str] = {}
        self.connection_names: dict[str, str] = {}
        self._listed_logins: set[str] = set()
        # Logins the connection has stored, which a listing may leave out.
        self.stored_conn_ids: set[str] = set()
        # The listing's `errlist`: a read filtered to one account may leave an entry out.
        self._listed_errors: list[dict[str, object]] = []
        # An instance serves one sync. Its listings share their repeats, and each account has its own, as in the quota.
        self._began = monotonic()
        self._pauses: dict[str | None, Iterator[float]] = {}

    @property
    def known_logins(self) -> set[str]:
        return self._listed_logins | self.stored_conn_ids

    @property
    def transaction_coverage(self) -> dict[str, TransactionCoverage]:
        return self._transaction_coverage

    @property
    def name(self) -> str:
        return "simplefin"

    @property
    def flow_type(self) -> str:
        return "token"

    # ----- credentials / access URL handling --------------------------------

    @staticmethod
    def _access_url(credentials: dict) -> str:
        enc = (credentials or {}).get("access_url_enc")
        if enc:
            decoded = decrypt(enc)
            if decoded:
                return decoded
        # Backward compat / dev: also accept plaintext.
        return (credentials or {}).get("access_url") or ""

    async def _client(self, credentials: dict | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=SIMPLEFIN_HTTP_TIMEOUT,
            headers={
                "Accept": "application/json",
                "User-Agent": "Securo/0.1 (+https://usesecuro.com)",
            },
        )

    async def _ask(
        self, client: httpx.AsyncClient, url: str, params: dict[str, str], auth: tuple[str, str] | None
    ) -> httpx.Response:
        """Ask the bridge, and again while it says that its answer is not ready.

        A repeat is our own request once more, never the address in the redirect: the credentials go nowhere else,
        and the answer is for the dates and the account that were asked for.
        """
        pauses = self._pauses.setdefault(params.get("account"), iter(SIMPLEFIN_REPEAT_PAUSES))
        while True:
            try:
                resp = await client.get(url, params=params, auth=auth)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                raise ProviderUnavailableError("SimpleFIN Bridge did not answer", detail=type(exc).__name__) from exc
            reason = _why_unavailable(resp)
            if reason is None:
                return resp
            pause = next(pauses, None) if reason == _NOT_READY and self.asks_again else None
            if pause is None or monotonic() - self._began + pause > SIMPLEFIN_REPEAT_LIMIT:
                raise ProviderUnavailableError(f"SimpleFIN Bridge is not available ({reason})", detail=reason)
            logger.info("SimpleFIN Bridge has no answer ready; asking again in %.0f s", pause)
            await sleep(pause)

    async def _fetch_accounts(
        self,
        credentials: dict,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        account_id: Optional[str] = None,
        pending: bool = True,
    ) -> dict:
        access_url = self._access_url(credentials)
        if not access_url:
            raise SessionExpiredError("SimpleFIN access URL is missing")
        params: dict[str, Any] = {"version": "2"}
        if pending:
            params["pending"] = "1"
        if start_date:
            params["start-date"] = str(int(datetime.combine(
                start_date, datetime.min.time(), tzinfo=timezone.utc,
            ).timestamp()))
        if end_date:
            params["end-date"] = str(int(datetime.combine(
                end_date, datetime.min.time(), tzinfo=timezone.utc,
            ).timestamp()))
        if account_id:
            params["account"] = account_id
        url, auth = _accounts_url_and_auth(access_url)
        async with await self._client(credentials) as client:
            resp = await self._ask(client, url, params, auth)
        if resp.status_code in (401, 403):
            raise ProviderUserActionRequired(
                f"SimpleFIN refused the request ({resp.status_code})",
                code="credentials_invalid",
                help_url="https://bridge.simplefin.org/",
            )
        resp.raise_for_status()
        return resp.json() or {}

    # ----- connection flow ---------------------------------------------------

    def get_oauth_url(self, *args, **kwargs):
        raise NotImplementedError("SimpleFIN uses paste-a-token flow, not OAuth redirect")

    async def handle_oauth_callback(self, code: str) -> ConnectionData:
        """Claim a SimpleFIN Access URL from a Setup Token.

        The endpoint name is a leftover from the OAuth flow but the contract
        — "given an opaque code, produce a ConnectionData" — applies cleanly
        to token-paste providers. The Setup Token is a single-use base64
        string from a SimpleFIN server; claiming it yields an Access URL that
        embeds Basic Auth credentials for subsequent reads.
        """
        claim_url = _decode_setup_token(code)
        async with await self._client() as client:
            try:
                claim_resp = await client.post(
                    claim_url, headers={"Content-Length": "0"}
                )
            except httpx.HTTPError as exc:
                message = str(exc).replace(claim_url, _redact_userinfo(claim_url))
                raise RuntimeError(
                    f"SimpleFIN claim request failed: {message}"
                ) from exc
        if claim_resp.status_code == 403:
            # The bridge returns 403 when a setup token is reused.
            raise ProviderUserActionRequired(
                "SimpleFIN setup token has already been used or expired. "
                "Generate a fresh token from the SimpleFIN Bridge.",
                code="setup_token_used",
                help_url="https://bridge.simplefin.org/",
            )
        if claim_resp.status_code >= 400:
            raise RuntimeError(
                f"SimpleFIN claim returned {claim_resp.status_code}: "
                f"{claim_resp.text[:200]}"
            )
        access_url = (claim_resp.text or "").strip().strip('"')
        if not access_url.startswith(("http://", "https://")):
            raise RuntimeError("SimpleFIN claim did not return a URL")

        credentials: dict[str, Any] = {
            "access_url_enc": encrypt(access_url) or access_url,
            "claimed_at": datetime.now(timezone.utc).isoformat(),
        }

        # Pull the account list once so we can return an institution name and
        # the initial AccountData list. Transactions are filtered out here;
        # they're fetched per-account by ``get_transactions``.
        payload = await self._fetch_accounts(credentials, pending=False)
        # A multi-institution bridge can carry a con.auth warning for one
        # institution while still returning usable accounts from the others;
        # in that case keep the claim moving instead of failing it outright.
        warnings = _surface_errors(
            payload.get("errlist") or [],
            context="claim",
            has_usable_data=bool(payload.get("accounts") or []),
        )
        self.action_required_warnings.extend(warnings)
        self._note_listing(payload)
        institution_name, accounts = self._parse_accounts(payload)
        return ConnectionData(
            external_id=self._stable_external_id(payload, claim_url),
            institution_name=institution_name,
            credentials=credentials,
            accounts=accounts,
            # SimpleFIN has no logo image, but its org metadata carries the
            # bank's website — derive a favicon from it (same approach as
            # asset logos).
            logo_url=favicon_url_for(self._org_website(payload)),
        )

    @staticmethod
    def _org_website(payload: dict) -> Optional[str]:
        """Best-effort bank website from a SimpleFIN /accounts payload.

        The Bridge returns the institution on a top-level ``connections``
        entry as ``org_url`` (e.g. ``"https://beta-bridge.simplefin.org"``),
        with ``sfin_url`` as a backup. Older/spec-style servers instead attach
        an ``org`` object (``url``/``domain``) to each account, so we check
        that too. Returns None when nothing usable is present.
        """
        for src in (payload.get("connections") or []):
            url = src.get("org_url") or src.get("url") or src.get("sfin_url")
            if url:
                return url
        for acc in (payload.get("accounts") or []):
            org = acc.get("org") or {}
            url = org.get("url") or org.get("domain") or org.get("sfin-url")
            if url:
                return url
        return None

    async def get_institution_logo(self, credentials: dict) -> Optional[str]:
        payload = await self._fetch_accounts(credentials, pending=False)
        return favicon_url_for(self._org_website(payload))

    @staticmethod
    def _stable_external_id(payload: dict, fallback: str) -> str:
        """Produce a stable external id for this connection.

        Prefer the first connection's ``conn_id`` (per the SimpleFIN spec each
        Access URL is one Connection at most), else the first account's
        ``conn_id``, else fall back to the claim URL hash. Falling back to the
        claim URL keeps the id deterministic across re-claims of the same
        setup token.
        """
        conns = payload.get("connections") or []
        if conns and conns[0].get("conn_id"):
            return str(conns[0]["conn_id"])
        for acc in payload.get("accounts") or []:
            if acc.get("conn_id"):
                return str(acc["conn_id"])
        # Hash the claim URL so we don't leak it.
        import hashlib

        return "simplefin-" + hashlib.sha256(fallback.encode("utf-8")).hexdigest()[:24]

    # ----- account / transaction reads --------------------------------------

    @staticmethod
    def _institutions_by_conn_id(payload: dict) -> dict[str, tuple[str, Optional[str]]]:
        """conn_id → (institution name, favicon logo URL) from connections[].

        One Setup Token can span several institutions; connections[] has one
        entry per institution, matched to accounts by conn_id (issue #345).
        """
        by_conn_id: dict[str, tuple[str, Optional[str]]] = {}
        for conn in payload.get("connections") or []:
            conn_id = conn.get("conn_id")
            name = conn.get("name")
            if not conn_id or not name:
                continue
            url = conn.get("org_url") or conn.get("url") or conn.get("sfin_url")
            by_conn_id[str(conn_id)] = (name, favicon_url_for(url) if url else None)
        return by_conn_id

    @staticmethod
    def _account_institution_hint(
        raw_acc: dict, by_conn_id: dict[str, tuple[str, Optional[str]]]
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """(external_id, name, logo) of the institution owning one account.

        The Bridge puts institutions in a top-level connections[] matched by
        conn_id; spec-style servers attach an ``org`` object to each account
        instead — same fallback _org_website already does. All-None when the
        payload carries neither.
        """
        conn_id = raw_acc.get("conn_id")
        if conn_id and str(conn_id) in by_conn_id:
            name, logo = by_conn_id[str(conn_id)]
            return str(conn_id), name, logo
        org = raw_acc.get("org") or {}
        name = org.get("name") or org.get("domain")
        if not name:
            return None, None, None
        url = org.get("url") or org.get("domain") or org.get("sfin-url")
        ext = org.get("id") or org.get("domain")
        return (
            str(ext) if ext else None,
            name,
            favicon_url_for(url) if url else None,
        )

    @staticmethod
    def _parse_accounts(payload: dict[str, Any], known: Collection[str] = ()) -> tuple[str, list[AccountData]]:
        connections = payload.get("connections") or []
        institution_name = (
            connections[0].get("name") if connections else "SimpleFIN Connection"
        )
        by_conn_id = SimpleFinProvider._institutions_by_conn_id(payload)
        accounts: list[AccountData] = []
        for raw in payload.get("accounts") or []:
            balance = _to_decimal(raw.get("balance")) or Decimal("0")
            currency = _account_currency(raw)
            account_id = str(raw.get("id") or "")
            if not account_id:
                continue
            name = raw.get("name") or "Account"
            inst_ext, inst_name, inst_logo = SimpleFinProvider._account_institution_hint(
                raw, by_conn_id
            )

            accounts.append(
                AccountData(
                    external_id=account_id,
                    name=name,
                    type=_infer_account_type(name, balance),
                    balance=balance,
                    currency=currency,
                    has_holdings=bool(raw.get("holdings")),
                    institution_external_id=inst_ext,
                    institution_name=inst_name,
                    institution_logo_url=inst_logo,
                    balance_metadata=_balance_metadata(
                        raw, has_errors=not spares(payload, account_id, str(raw.get("conn_id") or "") or None, known),
                    ),
                    auto_invested_balance=_positions_value(raw),
                )
            )
        return institution_name or "SimpleFIN Connection", accounts

    def _note_listing(self, payload: dict[str, object]) -> None:
        accounts = payload.get("accounts")
        self.account_conn_ids = {
            str(raw["id"]): str(raw["conn_id"])
            for raw in (accounts if isinstance(accounts, list) else [])
            if raw.get("id") and raw.get("conn_id")
        }
        self.connection_names = {
            conn_id: name for conn_id, (name, _) in self._institutions_by_conn_id(payload).items()
        }
        self._listed_logins = logins(payload)
        errlist = payload.get("errlist")
        self._listed_errors = [
            error for error in (errlist if isinstance(errlist, list) else []) if isinstance(error, dict)
        ]

    async def get_accounts(self, credentials: dict) -> list[AccountData]:
        payload = await self._fetch_accounts(credentials, pending=False)
        warnings = _surface_errors(
            payload.get("errlist") or [],
            context="get_accounts",
            has_usable_data=bool(payload.get("accounts") or []),
        )
        self.action_required_warnings.extend(warnings)
        self._note_listing(payload)
        _, accounts = self._parse_accounts(payload, self.stored_conn_ids)
        return accounts

    async def get_transactions(
        self,
        credentials: dict,
        account_external_id: str,
        since: Optional[date] = None,
        payee_source: str = "auto",
    ) -> list[TransactionData]:
        # Evidence belongs to this invocation only. Mark incomplete up front
        # so exceptions (including transport failures) cannot leave stale proof.
        self._transaction_coverage.clear()
        self.incomplete_account_ids.add(account_external_id)
        complete = True
        source_coverage_valid = True
        observed_at: Optional[datetime] = None
        now = datetime.now(timezone.utc)
        # SimpleFIN request windows are epoch-based and use UTC boundaries,
        # independent of Securo's configurable application calendar.
        end_date = now.date()
        if since is None:
            start_date = end_date - timedelta(days=SIMPLEFIN_INITIAL_HISTORY_DAYS)
        else:
            # The Bridge can expose bank transactions weeks after their posted
            # date. Always re-read one full provider window so delayed rows are
            # eventually recovered instead of aging out of the sync cursor.
            start_date = min(
                since,
                end_date - timedelta(days=SIMPLEFIN_DEFAULT_HISTORY_DAYS - 1),
            )
        # An old sync cursor must not create an unbounded number of requests.
        # Coverage describes only this bounded range, never the omitted past.
        start_date = max(
            start_date, end_date - timedelta(days=SIMPLEFIN_INITIAL_HISTORY_DAYS),
        )
        # Walk in chunks within the Bridge's recommended request range.
        transactions: list[TransactionData] = []
        seen_ids: set[str] = set()
        cursor = start_date
        end_exclusive = end_date + timedelta(days=1)
        while cursor < end_exclusive:
            chunk_end = min(
                cursor + timedelta(days=SIMPLEFIN_MAX_WINDOW_DAYS),
                end_exclusive,
            )
            try:
                payload = await self._fetch_accounts(
                    credentials,
                    start_date=cursor,
                    end_date=chunk_end,
                    account_id=account_external_id,
                    pending=True,
                )
            except ProviderUserActionRequired as exc:
                # The bridge refused the request outright (HTTP 401/403):
                # this account's auth expired. Same wall as the errlist case
                # below, reached the other way. One account's expiry must not
                # abort the whole connection's sync (issue #1077): record the
                # warning so the sync layer flags the connection, keep what
                # we already fetched for this account, and let the other
                # accounts sync normally. The access URL itself is never
                # invalidated, so the user reauthorizes the affected bank at
                # the bridge and the next sync picks this account back up
                # without touching the token.
                self.action_required_warnings.append(
                    {"code": exc.code, "msg": str(exc), "account_id": account_external_id}
                )
                logger.warning(
                    "SimpleFIN get_transactions: bridge refused the request "
                    "for account %s (code=%s); skipping it for this sync",
                    account_external_id,
                    exc.code,
                )
                self.incomplete_account_ids.add(account_external_id)
                return transactions
            if not isinstance(payload, dict):
                complete = False
                cursor = chunk_end
                continue
            raw_accounts = payload.get("accounts")
            if not isinstance(raw_accounts, list):
                raw_accounts = []
                complete = False
            if any(not isinstance(acc, dict) for acc in raw_accounts):
                complete = False
            matching_accounts = [
                raw_acc for raw_acc in raw_accounts if isinstance(raw_acc, dict)
                if str(raw_acc.get("id") or "") == account_external_id
            ]
            if len(matching_accounts) != 1:
                complete = False
            conn_id = str(matching_accounts[0].get("conn_id") or "") or None if matching_accounts else None
            conn_id = conn_id or self.account_conn_ids.get(account_external_id)
            known = self.known_logins
            listed = any(concerns(error, account_external_id, conn_id, known) for error in self._listed_errors)
            if listed or not spares(payload, account_external_id, conn_id, known):
                complete = False
            for scope in matching_accounts:
                for field in ("errlist", "errors"):
                    if field in scope and scope[field] != []:
                        complete = False
            raw_errors = payload.get("errlist")
            errlist = [
                e for e in raw_errors
                if isinstance(e, dict) and isinstance(e.get("code", ""), str)
            ] if isinstance(raw_errors, list) else []
            reauth = [
                e for e in errlist
                if (e.get("code") or "").lower() in _REAUTH_ERROR_CODES
            ]
            if reauth:
                # Reauth warnings are always recorded, so the connection
                # stays flagged for reauthorization. When the bridge answered
                # but has no data for this account, its sub-connection's auth
                # expired: soft-skip it instead of aborting the whole
                # connection's sync (issue #1077). The next sync retries
                # automatically once the user reauthorizes the affected bank
                # at the bridge; no new token is required.
                for e in reauth:
                    logger.warning(
                        "SimpleFIN get_transactions: account %s warning "
                        "code=%s msg=%s",
                        account_external_id,
                        e.get("code"),
                        e.get("msg") or e.get("message"),
                    )
                self.action_required_warnings.extend(reauth)
                if not matching_accounts:
                    logger.warning(
                        "SimpleFIN get_transactions: account %s needs "
                        "reauthorization (codes=%s); skipping it for this "
                        "sync",
                        account_external_id,
                        [e.get("code") for e in reauth],
                    )
                    self.incomplete_account_ids.add(account_external_id)
                    return transactions
            warnings = _surface_errors(
                [
                    e for e in errlist
                    if (e.get("code") or "").lower() not in _REAUTH_ERROR_CODES
                ],
                context="get_transactions",
                has_usable_data=bool(matching_accounts),
            )
            self.action_required_warnings.extend(warnings)
            for raw_acc in matching_accounts:
                source_time = _balance_metadata(raw_acc, has_errors=False)["observed_at"]
                source_time = datetime.fromisoformat(source_time) if source_time else None
                if (
                    source_time is None
                    or not timedelta(0) <= now - source_time <= timedelta(hours=48)
                    or (observed_at is not None and source_time != observed_at)
                ):
                    source_coverage_valid = False
                if source_time is not None:
                    observed_at = source_time
                raw_transactions = raw_acc.get("transactions")
                if not isinstance(raw_transactions, list):
                    complete = False
                    continue
                for raw_txn in raw_transactions:
                    try:
                        parsed = self._build_transaction(raw_txn, payee_source) if isinstance(raw_txn, dict) else None
                    except (TypeError, ValueError, AttributeError, OverflowError):
                        parsed = None
                    if parsed is None:
                        complete = False
                    if parsed and parsed.external_id not in seen_ids:
                        seen_ids.add(parsed.external_id)
                        transactions.append(parsed)
            cursor = chunk_end
        if complete:
            self.incomplete_account_ids.discard(account_external_id)
        if complete and source_coverage_valid and observed_at is not None:
            self._transaction_coverage[account_external_id] = TransactionCoverage(
                start_date=start_date, end_date=end_exclusive, observed_at=observed_at,
            )
        return transactions

    def parse_raw_transaction(
        self, raw: dict, payee_source: str = "auto"
    ) -> Optional[TransactionData]:
        return self._build_transaction(raw, payee_source)

    @staticmethod
    def _build_transaction(raw: dict, payee_source: str) -> Optional[TransactionData]:
        # JSON booleans are the only valid status signal. In particular,
        # bool("false") would invent a pending hold from malformed data.
        if "pending" in raw and not isinstance(raw["pending"], bool):
            return None
        txn_id = str(raw.get("id") or "")
        if not txn_id:
            return None
        amount_raw = _to_decimal(raw.get("amount"))
        if amount_raw is None:
            return None
        txn_type = "debit" if amount_raw < 0 else "credit"
        amount = amount_raw.copy_abs()
        posted = _epoch_to_date(raw.get("posted"))
        transacted = _epoch_to_date(raw.get("transacted_at"))
        txn_date = posted or transacted
        if not txn_date:
            return None
        description = (
            raw.get("description")
            or raw.get("payee")
            or raw.get("memo")
            or "Transaction"
        ).strip()[:500]
        status = "pending" if raw.get("pending") else "posted"
        payee: Optional[str]
        if payee_source == "none":
            payee = None
        else:
            payee = (raw.get("payee") or "").strip() or None
        return TransactionData(
            external_id=txn_id,
            description=description,
            amount=amount,
            date=txn_date,
            type=txn_type,
            # None (not a fallback) when the connector sends something that
            # isn't an ISO code: the sync layer already resolves a null
            # transaction currency to the account's, then the user's.
            currency=_iso_currency(raw.get("currency"), None),
            status=status,
            payee=payee,
            raw_data=raw,
        )

    async def get_holdings(self, credentials: dict) -> list[HoldingData]:
        payload = await self._fetch_accounts(credentials, pending=False)
        warnings = _surface_errors(
            payload.get("errlist") or [],
            context="get_holdings",
            has_usable_data=bool(payload.get("accounts") or []),
        )
        self.action_required_warnings.extend(warnings)
        holdings: list[HoldingData] = []
        for raw_acc in payload.get("accounts") or []:
            acc_currency = _account_currency(raw_acc)
            account_id = str(raw_acc.get("id") or "") or None
            account_name = raw_acc.get("name")
            for raw in raw_acc.get("holdings") or []:
                parsed = _build_holding_data(
                    raw, acc_currency, account_id, account_name
                )
                if parsed is not None:
                    holdings.append(parsed)
        return holdings

    async def refresh_credentials(self, credentials: dict) -> dict:
        if not self._access_url(credentials):
            raise SessionExpiredError("SimpleFIN access URL missing")
        return credentials
