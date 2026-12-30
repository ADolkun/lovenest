"""Lovenest — Tax & Planning companion app.

Read-only FastAPI sidecar that adds tax/planning tools to Lovenest.
Tax math lives in tax_engine (owned elsewhere); this module only wires HTTP
endpoints and read-only Postgres reporting for the write-off tab.
"""

import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import tax_engine
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)

PORT = int(os.environ.get("PORT", "8088"))
DATABASE_URL = os.environ.get("DATABASE_URL", "")
HUB_WORKSPACE_ID = os.environ.get("HUB_WORKSPACE_ID", "")
INVESTMENT_WORKSPACE_ID = os.environ.get("INVESTMENT_WORKSPACE_ID", "")
BACKEND_URL = os.environ.get("BACKEND_URL", "http://backend:8000").rstrip("/")

# Public sub-path the reverse proxy mounts this app under (it strips the prefix
# before forwarding, so backend routes stay unprefixed). Injected into the page
# as <base> so the SPA's relative asset/API URLs resolve under it. "/" serves
# from the root unchanged for direct :8088 access.
BASE_PATH = "/" + os.environ.get("BASE_PATH", "/tax").strip("/")
BASE_HREF = BASE_PATH if BASE_PATH.endswith("/") else BASE_PATH + "/"

YTD_START = "2026-01-01"
HERE = Path(__file__).absolute().parent
INDEX_HTML = HERE / "index.html"

# Tag matched in transaction notes free-text. Captures the full tag including
# any subtag, e.g. "#ded", "#ded-charity", "#ded-salt". The trailing lookahead
# requires a token boundary so "#dedicated" / "#deductible" don't match as a
# bare "#ded".
DED_TAG_RE = re.compile(r"#ded(?:-[a-z0-9_]+)?(?![a-z0-9_-])", re.IGNORECASE)

# Copied from backend/app/services/transaction_semantics.py, which decides which
# rows repay a card rather than buy or refund something; test_app_ledger fails
# when the two drift apart.
_BANK_DEBIT_CARD_PAYMENT_MARKERS = (
    ("CHASE CREDIT CRD", "AUTOPAY"),
    ("CAPITAL ONE", "CRCARDPMT"),
    ("BANK OF AMERICA", "PAYMENT"),
    ("BK OF AMER VISA", "PMT"),
    ("AMERICAN EXPRESS", "ACH PMT"),
    ("APPLECARD GSBANK", "PAYMENT"),
    ("WELLS FARGO CARD", "CCPYMT"),
    ("WF CREDIT CARD", "AUTO PAY"),
)

_CARD_CREDIT_PAYMENT_MARKERS = (
    ("ACH DEPOSIT INTERNET TRANSFER FROM ACCOUNT",),
    ("AUTOMATIC PAYMENT",),
    ("AUTOPAY PAYMENT",),
    ("AUTOPAY PYMT",),
    ("BA ELECTRONIC PAYMENT",),
    ("CAPITAL ONE MOBILE PYMT",),
    ("ONLINE/MOBILE PAYMENT",),
    ("ONLINE/MOBILE RECURRING",),
    ("PENDING PAYMENT",),
)
# For a card credit filed under a transfer category.
_FILED_PAYMENT_MARKERS = (
    ("AUTOPAY",),
    ("PAGAMENTO",),
    ("PAGTO",),
    ("PAYMENT",),
    ("PGTO",),
    ("DEBITO AUTOMATICO",),
    ("DEB AUT",),
)
_FILED_REFUND_MARKERS = (
    ("ESTORN",),
    ("REFUND",),
    ("REEMBOLS",),
    ("DEVOLUC",),
    ("DEVOLV",),
    ("CHARGEBACK",),
    ("CASHBACK",),
    ("CANCEL",),
    ("REVERS",),
)
_LEDGER_PARAMS = {
    f"{prefix}_{i}": [f"%{marker}%" for marker in group]
    for prefix, markers in (
        ("card_pmt", _CARD_CREDIT_PAYMENT_MARKERS),
        ("bank_pmt", _BANK_DEBIT_CARD_PAYMENT_MARKERS),
        ("filed_pmt", _FILED_PAYMENT_MARKERS),
        ("filed_ref", _FILED_REFUND_MARKERS),
    )
    for i, group in enumerate(markers)
}


def _matches_any(t: str, prefix: str) -> str:
    return " OR ".join(f"{t}.description ILIKE ALL (%({key})s)" for key in _LEDGER_PARAMS if key.startswith(prefix))


# Ledger query fragments over a transaction alias, its account and its
# category (LEFT JOINed), mirroring backend/app/services/_query_filters.py.
# A split row has no category of its own, so `c` is each line's in turn.
def _card_payment_sql(t: str, a: str) -> str:
    """What the bank calls a card credit comes first; without its word, the description decides."""
    return f"""(
    ({t}.type = 'credit' AND {t}.card_credit_kind IS NOT DISTINCT FROM 'payment')
    OR ({t}.card_credit_kind IS DISTINCT FROM 'refund' AND (
        ({a}.type = 'credit_card' AND {t}.type = 'credit' AND (
            {_matches_any(t, "card_pmt_")}
            OR UPPER(TRIM({t}.description)) = 'BILL PAYMENT'
            OR (
                EXISTS (SELECT 1 FROM categories {t}_filed
                        WHERE {t}_filed.id = {t}.category_id AND {t}_filed.treat_as_transfer)
                AND ({_matches_any(t, "filed_pmt_")}) AND NOT ({_matches_any(t, "filed_ref_")})
            )
        ))
        OR ({a}.type <> 'credit_card' AND {t}.type = 'debit' AND (
            {_matches_any(t, "bank_pmt_")}
            OR UPPER(TRIM({t}.description)) = 'CAPITAL ONE'
            OR ({t}.description ILIKE '%%BILT CARD%%' AND {t}.description ILIKE '%%PMT%%'
                AND {t}.description NOT ILIKE '%%HOUSING%%' AND {t}.description NOT ILIKE '%%RENT%%')
        ))
    ))
)"""  # noqa: S608 -- only this file's aliases and parameter names


def _counts_as_user_pnl_sql(t: str, a: str, c: str) -> str:
    """`counts_as_user_pnl`: not a matched transfer, ignored, excluded, a card
    payment or a settlement, and not filed under an ignored or transfer-like
    category, except that a card refund still counts under the latter.
    """
    return f"""(
    NOT EXISTS (
        SELECT 1 FROM transactions {t}_pair
        WHERE {t}_pair.transfer_pair_id = {t}.transfer_pair_id AND {t}_pair.id <> {t}.id
    )
    AND {t}.is_ignored = false
    AND NOT {_card_payment_sql(t, a)}
    AND {t}.exclude_from_pnl = false
    AND {t}.source <> 'settlement'
    AND ({c}.id IS NULL OR (
        {c}.is_ignored = false
        AND ({c}.treat_as_transfer = false OR ({a}.type = 'credit_card' AND {t}.type = 'credit'))
    ))
)"""  # noqa: S608 -- this module's SQL only; values are bound


_CARD_PAYMENT_SQL = _card_payment_sql("t", "a")

# ADR 0086: a credit filed under a non-income category, or an uncategorized card
# refund, is money back on spending rather than income.
_SPENDING_OFFSET_SQL = f"""(
    t.type = 'credit' AND NOT {_CARD_PAYMENT_SQL} AND (
        (c.id IS NOT NULL AND c.is_income = false)
        OR (c.id IS NULL AND a.type = 'credit_card')
    )
)"""


# ADR 0033: an allocation counts only while both of its rows count toward user P&L
# and neither is split among people.
def _allocatable_sql(t: str, a: str, c: str) -> str:
    return f"""(
    {_counts_as_user_pnl_sql(t, a, c)} AND {t}.type IN ('debit', 'credit')
    AND NOT EXISTS (SELECT 1 FROM transaction_splits {t}_split WHERE {t}_split.transaction_id = {t}.id)
)"""  # noqa: S608 -- this module's SQL only; values are bound


def _counted_share_sql(t: str, a: str) -> str:
    """The share of a row that counts toward user P&L (`user_pnl_parts`): of a split
    row, its counting lines over its amount; of any other, all of it.
    """
    return f"""COALESCE((
    SELECT COALESCE(SUM({t}_line.amount) FILTER (WHERE {_counts_as_user_pnl_sql(t, a, f"{t}_part")}), 0)
        / NULLIF(ABS({t}.amount), 0)
    FROM transaction_category_lines {t}_line
    JOIN categories {t}_part ON {t}_part.id = {t}_line.category_id
    WHERE {t}_line.transaction_id = {t}.id
    HAVING COUNT(*) > 0
), 1)"""  # noqa: S608 -- this module's SQL only; values are bound


# What the allocations take off this row, on either side of them, at the rate of the
# counterpart (the row that paid back). A counterpart a sync shrank below its
# allocations has them scaled down to fit, and a link moves no more than the
# counted share of either of its rows.
_ALLOCATED_JOIN = f"""
    LEFT JOIN LATERAL (
        SELECT SUM(
            r.amount
            * LEAST(1, ABS(cp.amount) / NULLIF(out_of_cp.total, 0))
            * ABS(COALESCE(cp.amount_primary, cp.amount) / NULLIF(cp.amount, 0))
            * LEAST({_counted_share_sql("cp", "cpa")}, {_counted_share_sql("an", "ana")})
        ) AS amount
        FROM reimbursement_allocations r
        JOIN transactions cp ON cp.id = r.counterpart_id
        JOIN accounts cpa ON cpa.id = cp.account_id
        LEFT JOIN categories cpc ON cpc.id = cp.category_id
        JOIN transactions an ON an.id = r.anchor_id
        JOIN accounts ana ON ana.id = an.account_id
        LEFT JOIN categories anc ON anc.id = an.category_id
        CROSS JOIN LATERAL (
            SELECT SUM(s.amount) AS total FROM reimbursement_allocations s
            WHERE s.counterpart_id = r.counterpart_id
        ) out_of_cp
        WHERE t.id IN (r.anchor_id, r.counterpart_id)
          AND {_allocatable_sql("cp", "cpa", "cpc")}
          AND {_allocatable_sql("an", "ana", "anc")}
    ) allocated ON true
"""  # noqa: S608 -- this module's SQL only; values are bound

# One row of the query for each part of `t`, with the part's category.
_PARTS_JOIN = """
    LEFT JOIN transaction_category_lines l ON l.transaction_id = t.id
    LEFT JOIN categories c ON c.id = COALESCE(l.category_id, t.category_id)
"""

# What the part still counts for in the row's own direction; below zero once an
# expense was paid back more than in full, and then the rest counts the other way.
# The counting parts of a row give up what its links take off, between them.
_PNL_AMOUNT_SQL = f"""(
    (ABS(COALESCE(t.amount_primary, t.amount))
        - CASE
            WHEN allocated.amount IS NULL THEN 0
            WHEN {_counts_as_user_pnl_sql("t", "a", "c")}
                THEN COALESCE(allocated.amount / NULLIF({_counted_share_sql("t", "a")}, 0), 0)
            ELSE 0
        END)
    * COALESCE(l.amount / NULLIF(ABS(t.amount), 0), 1)
)"""

# A provider's own name for one credit: the same in both workspaces when one bank
# account is synced into both.
_CREDIT_KEY_SQL = "a.external_id || chr(31) || t.external_id"

# For the interest on the investment workspace's ledger, which the backend has no
# per-account feed for. Leaves out a payout the backend reads as a dividend, and a
# credit the hub's interest already counts.
_INVESTMENT_ROWS_SQL = f"""NOT (t.description ILIKE '%%dividend%%' AND EXISTS (
        SELECT 1 FROM assets p WHERE p.workspace_id = t.workspace_id AND p.account_external_id = a.external_id
            AND strpos(upper(t.description), '(' || upper(trim(p.ticker)) || ')') > 0
    ))
    AND NOT COALESCE({_CREDIT_KEY_SQL} = ANY(%(hub_counted)s::text[]), false)"""  # noqa: S608 -- this module's SQL only

# Whether any wallet tied to the account is one the backend would report; NULL
# where none is tied to it, as for a bank. A holding is tied to its account as
# holding_account_join does.
_ACCOUNT_TAXABLE_SQL = """(
    SELECT bool_or(w.tax_treatment = 'taxable') FROM asset_groups w
    WHERE w.workspace_id = t.workspace_id AND (
        w.account_id = a.id
        OR EXISTS (
            SELECT 1 FROM assets h WHERE h.group_id = w.id AND h.workspace_id = w.workspace_id
                AND h.connection_id = a.connection_id AND h.account_external_id = a.external_id
        )
    )
)"""

# Says nothing of a second workspace: it also shows to someone who has only one.
_UNREADABLE = "some of your data could not be read; try again"

app = FastAPI(title="Lovenest — Tax & Planning")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def _ytd_end() -> str:
    """Exclusive upper bound that advances daily in the configured timezone."""
    return min(date.today() + timedelta(days=1), date(2027, 1, 1)).isoformat()  # noqa: DTZ011 -- the day in the TZ set


@contextmanager
def db_conn() -> Generator[psycopg.Connection[tuple[Any, ...]]]:
    """Yield a short-lived read-only psycopg connection.

    Driver is imported lazily so the app still boots (and /health works) when
    psycopg or the DB are unavailable. asyncpg-style URLs from the core Lovenest/Securo compose
    (postgresql+asyncpg://) are normalized to a libpq DSN psycopg understands.
    """
    import psycopg  # noqa: PLC0415 -- optional: the app boots without the driver

    dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    conn = psycopg.connect(dsn, connect_timeout=5)
    try:
        conn.read_only = True
        yield conn
    finally:
        conn.close()


def _allowed_workspace_ids() -> set[str]:
    """Workspaces this planner may be used from. Read at call time so a
    redeploy-free config change (and tests) see the current value.
    """
    return {w for w in (HUB_WORKSPACE_ID, INVESTMENT_WORKSPACE_ID) if w}


def _workspace_clause(table_alias: str, workspace_id: str) -> tuple[str, dict[str, str]]:
    """SQL fragment + params restricting rows to one workspace, which must be
    one the backend has confirmed the caller belongs to: the selected one
    (require_auth) or one out of _sources. Passing a configured constant would
    serve its ledger to a non-member. An empty id matches no row, so a missing
    header fails closed.
    """
    return f" AND {table_alias}.workspace_id = %(ws)s", {"ws": workspace_id}


@app.get("/")
def index() -> HTMLResponse:
    with INDEX_HTML.open(encoding="utf-8") as fh:
        html = fh.read()
    return HTMLResponse(
        html.replace("{{BASE_HREF}}", BASE_HREF),
        headers={
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; "
                "connect-src 'self'; base-uri 'self'; frame-ancestors 'none'"
            )
        },
    )


@app.get("/health", response_model=None)
def health() -> dict[str, str]:
    return {"status": "ok"}


def require_auth(
    authorization: str = Header(default=""),
    workspace_id: str = Header(default="", alias="X-Workspace-Id"),
) -> dict[str, str]:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sign in to Lovenest first")
    allowed = _allowed_workspace_ids()
    if allowed and workspace_id not in allowed:
        raise HTTPException(status_code=403, detail="Select a workspace this planner is configured for")
    headers = {
        "Authorization": authorization,
        **({"X-Workspace-Id": workspace_id} if workspace_id else {}),
    }
    # The ledger queries trust X-Workspace-Id, so the backend must confirm the
    # caller belongs to it whether or not an allowlist is configured.
    _confirm_membership(headers)
    return headers


def _confirm_membership(headers: dict[str, str]) -> None:
    """403 where the backend says the caller does not belong to the workspace
    named in `headers`; 401 or 503 where it could not say.
    """
    request = urllib.request.Request(f"{BACKEND_URL}/api/workspaces/current", headers=headers)  # noqa: S310 -- the URL starts with the operator's BACKEND_URL
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 -- the URL starts with the operator's BACKEND_URL
            if response.status != 200:
                raise HTTPException(status_code=401, detail="Invalid Lovenest session")
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 403, 404):
            raise HTTPException(status_code=403, detail="Select a workspace you belong to") from exc
        raise HTTPException(status_code=401, detail="Invalid Lovenest session") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Lovenest authentication unavailable") from exc


@dataclass(frozen=True)
class Sources:
    """The headers to read each kind of figure with, None where unreadable."""

    pay: dict[str, str] | None
    investments: dict[str, str] | None
    combined: bool = False


def _sources(auth: dict[str, str]) -> Sources:
    """With both workspaces configured and the caller a member of both, pay and
    write-offs come from the hub and everything invested from the investment
    workspace, whichever of the two is selected. Otherwise the selected one
    answers for both.
    """
    selected = auth.get("X-Workspace-Id", "")
    if not HUB_WORKSPACE_ID or not INVESTMENT_WORKSPACE_ID or HUB_WORKSPACE_ID == INVESTMENT_WORKSPACE_ID:
        return Sources(auth, auth)
    selected_is_hub = selected == HUB_WORKSPACE_ID
    headers = {**auth, "X-Workspace-Id": INVESTMENT_WORKSPACE_ID if selected_is_hub else HUB_WORKSPACE_ID}
    other: dict[str, str] | None = headers
    try:
        _confirm_membership(headers)
    except HTTPException as exc:
        if exc.status_code == 403:
            return Sources(auth, auth)
        other = None
    if selected_is_hub:
        return Sources(auth, other, combined=True)
    return Sources(other, auth, combined=True)


@app.post("/api/tax/estimate", response_model=None)
def tax_estimate(body: dict[str, Any], _auth: Annotated[dict[str, str], Depends(require_auth)]) -> dict[str, Any]:
    return _calculate(tax_engine.estimate_taxes, body)


@app.post("/api/paycheck", response_model=None)
def paycheck(body: dict[str, Any], _auth: Annotated[dict[str, str], Depends(require_auth)]) -> dict[str, Any]:
    return _calculate(tax_engine.paycheck, body)


@app.post("/api/retirement-plan", response_model=None)
def retirement_plan(body: dict[str, Any], _auth: Annotated[dict[str, str], Depends(require_auth)]) -> dict[str, Any]:
    return _calculate(tax_engine.plan_contributions, body)


@app.post("/api/projection", response_model=None)
def projection(body: dict[str, Any], _auth: Annotated[dict[str, str], Depends(require_auth)]) -> dict[str, Any]:
    return _calculate(tax_engine.project_retirement, body)


def _calculate(fn: Callable[[dict[str, Any]], dict[str, Any]], body: dict[str, Any]) -> dict[str, Any]:
    try:
        return fn(body)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _net_groups(rows: Iterable[tuple[str, float, dict[str, str]]], key_name: str) -> list[dict[str, Any]]:
    """Group signed (key, amount, item) rows, largest net first.

    A group netting to zero or less is dropped, as in the dashboard's category
    breakdown: a refund landing a year after its expense is no deduction now
    and must not shrink the other groups.
    """
    groups: dict[str, dict[str, Any]] = {}
    for key, amount, item in rows:
        group = groups.setdefault(key, {"total": 0.0, "count": 0, "items": []})
        group["total"] += amount
        group["count"] += 1
        group["items"].append({**item, "amount": round(amount, 2)})
    return sorted(
        (
            {key_name: key, "total": round(g["total"], 2), "count": g["count"], "items": g["items"]}
            for key, g in groups.items()
            if round(g["total"], 2) > 0
        ),
        key=lambda x: x["total"],
        reverse=True,
    )


@app.get("/api/writeoffs", response_model=None)
def writeoffs(auth: Annotated[dict[str, str], Depends(require_auth)]) -> dict[str, Any]:
    """YTD-2026 deductible totals from the Lovenest ledger (read-only).

    (a) debits in any category under the "Business / Schedule C" group,
        grouped by category name;
    (b) debits whose notes contain a #ded tag, grouped by the exact tag.
    Only posted, non-ignored rows dated from 2026-01-01. A spending-offset
    credit (refund, reimbursement) filed in the same category or carrying the
    same tag nets against it, and every row counts only for the part no
    reimbursement link covers.

    The category or tag is the user's statement that a row is deductible, so
    the user P&L exclusions (transfers, transfer-like categories,
    exclude_from_pnl, settlements) deliberately do not apply: a #ded-tagged
    fee filed under a transfer category is still a deduction.
    """
    empty: dict[str, Any] = {
        "schedule_c": [],
        "deduction_tags": [],
        "totals": {"schedule_c_total": 0.0, "ded_total": 0.0},
    }

    if not DATABASE_URL:
        empty["error"] = "DATABASE_URL not configured"
        return empty
    if not _allowed_workspace_ids():
        empty["error"] = "no workspace configured — set HUB_WORKSPACE_ID or INVESTMENT_WORKSPACE_ID"
        return empty
    sources = _sources(auth)
    if sources.pay is None:
        empty["error"] = _UNREADABLE
        return empty

    ws_sql, ws_params = _workspace_clause("t", sources.pay.get("X-Workspace-Id", ""))
    params = {"start": YTD_START, "end": _ytd_end(), **ws_params, **_LEDGER_PARAMS}
    signed_amount = f"(CASE WHEN t.type = 'debit' THEN 1 ELSE -1 END * {_PNL_AMOUNT_SQL})::float8"

    try:
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute(
                # pyrefly: ignore[bad-argument-type] -- assembled from this module's literals only
                f"""
                SELECT c.name, t.date, t.description, SUM({signed_amount})
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                {_PARTS_JOIN}
                JOIN category_groups g ON g.id = c.group_id
                {_ALLOCATED_JOIN}
                WHERE (t.type = 'debit' OR {_SPENDING_OFFSET_SQL})
                  AND t.is_ignored = false
                  AND t.status = 'posted'
                  AND t.date >= %(start)s
                  AND t.date < %(end)s
                  AND g.name = 'Business / Schedule C'
                  {ws_sql}
                GROUP BY c.name, t.id
                ORDER BY c.name, t.date DESC
            """,  # noqa: S608 -- this module's SQL only; values are bound
                params,
            )
            schedule_c = _net_groups(
                (
                    (category, amount, {"date": day.isoformat(), "description": description or ""})
                    for category, day, description, amount in cur.fetchall()
                    if amount
                ),
                "category",
            )

            # Tags live as free text in notes, so they are extracted in Python.
            cur.execute(
                # pyrefly: ignore[bad-argument-type] -- assembled from this module's literals only
                f"""
                SELECT t.notes, t.date, t.description, SUM({signed_amount})
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                {_PARTS_JOIN}
                {_ALLOCATED_JOIN}
                WHERE (t.type = 'debit' OR {_SPENDING_OFFSET_SQL})
                  AND t.is_ignored = false
                  AND t.status = 'posted'
                  AND t.date >= %(start)s
                  AND t.date < %(end)s
                  AND t.notes ILIKE '%%#ded%%'
                  {ws_sql}
                GROUP BY t.id
                ORDER BY t.date DESC
            """,  # noqa: S608 -- this module's SQL only; values are bound
                params,
            )
            tagged: list[tuple[str, float, dict[str, str]]] = []
            for notes, day, description, amount in cur.fetchall():
                if not amount:
                    continue
                item = {"date": day.isoformat(), "description": description or "", "notes": notes or ""}
                # A transaction repeating a tag in its notes counts once toward it.
                tagged.extend(
                    (tag, amount, item) for tag in dict.fromkeys(m.lower() for m in DED_TAG_RE.findall(notes or ""))
                )
            deduction_tags = _net_groups(tagged, "tag")

        return {
            "schedule_c": schedule_c,
            "deduction_tags": deduction_tags,
            "totals": {
                "schedule_c_total": round(sum(r["total"] for r in schedule_c), 2),
                "ded_total": round(sum(r["total"] for r in deduction_tags), 2),
            },
        }
    except Exception:  # DB down / driver missing — stay up, report it.
        logger.exception("Tax summary query failed")
        empty["error"] = "database unavailable"
        return empty


def _reportable_gain(auth: dict[str, str]) -> dict[str, Any]:
    """YTD capital gains for the estimator, from the backend rather than this
    app's own SQL: the Taxable-Wallet allowlist that decides what is Reportable
    lives there, and duplicating it here is how a Roth gain ends up taxed.

    `non_reportable_gain` is the rest of the Realised Gain — tax-advantaged
    wallets, wallets marked `other`, and wallet-less holdings — carried only so
    the UI can say what it left out. It must never reach a tax figure.
    """
    url = f"{BACKEND_URL}/api/assets/reportable-gain?start={YTD_START}&end={_ytd_end()}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=auth), timeout=5) as response:  # noqa: S310 -- the URL starts with the operator's BACKEND_URL
            data = json.load(response)
        result: dict[str, Any] = {
            key: float(data[key]) if data.get(key) is not None else None
            for key in ("reportable_gain", "non_reportable_gain")
        }
        for key in (
            "known_reportable_gain",
            "known_non_reportable_gain",
            "basis_complete",
            "non_reportable_basis_complete",
        ):
            if key in data:
                result[key] = data[key]
        if result["reportable_gain"] is None or data.get("basis_complete") is False:
            result["reportable_gain"] = None
            result["gain_error"] = (
                "original acquisition evidence is incomplete; a known subtotal is not a complete reportable gain"
            )
        if result["non_reportable_gain"] is None or data.get("non_reportable_basis_complete") is False:
            result["non_reportable_gain"] = None
            result["non_reportable_gain_error"] = "excluded gains have incomplete acquisition evidence"
    except (OSError, ValueError) as exc:
        # OSError covers URLError and the bare TimeoutError a read timeout
        # raises: a slow backend must degrade to a hint, not 500 the whole form.
        logger.warning("Capital gains feed failed", exc_info=exc)
        return {"gain_error": "capital gains unavailable"}
    else:
        return result


def _reportable_income(auth: dict[str, str]) -> dict[str, Any]:
    """YTD investment income arising in Taxable Wallets, from the backend for
    the same reason the gain comes from there: the allowlist that decides what
    is Reportable lives in one place, and a Roth dividend summed here is money
    the user is taxed on and should not be.

    ``interest_income`` is deliberately *not* taken from this call. The
    backend figure covers income a description attributed to a Holding, while
    the estimator's own interest query also covers the banks — and where a
    broker writes "interest" next to a ticker the two would overlap.
    """
    url = f"{BACKEND_URL}/api/assets/reportable-income?start={YTD_START}&end={_ytd_end()}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=auth), timeout=5) as response:  # noqa: S310 -- the URL starts with the operator's BACKEND_URL
            data = json.load(response)
        return {
            "ordinary_dividends": float(data.get("ordinary_dividends") or 0.0),
            "other_ordinary_income": float(data.get("other_ordinary_income") or 0.0),
            "non_reportable_income": float(data.get("non_reportable_income") or 0.0),
        }
    except (OSError, ValueError) as exc:
        logger.warning("Investment income feed failed", exc_info=exc)
        return {"income_error": "investment income unavailable"}


def _projection_feed(auth: dict[str, str]) -> dict[str, Any]:
    """Live balances, Roth basis and this year's contributions for the
    projection form, straight from the backend under the key names
    tax_engine.project_retirement already reads.

    Deliberately not folded into _reportable_gain: two feeds, two failure
    modes — a projection must not lose its balances because the gain endpoint
    blinked, and neither may substitute a zero for a number it never got.
    """
    url = f"{BACKEND_URL}/api/assets/projection-feed"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=auth), timeout=5) as response:  # noqa: S310 -- the URL starts with the operator's BACKEND_URL
            data = json.load(response)
        if not isinstance(data, dict):
            raise ValueError("unexpected payload")  # noqa: TRY004 -- the except below catches ValueError
    except (OSError, ValueError) as exc:
        # A zero balance is a real answer the engine would act on, so degrade to
        # a hint and let every value key stay absent.
        logger.warning("Projection feed failed", exc_info=exc)
        return {"projection_error": "live balances unavailable"}
    else:
        return data


@app.get("/api/projection-prefill", response_model=None)
def projection_prefill(auth: Annotated[dict[str, str], Depends(require_auth)]) -> dict[str, Any]:
    """Live figures for the projection form. Ages, rates, spend, conversions
    and banked HSA receipts are never in here — nothing in Lovenest knows
    them, so they stay the user's assumptions.
    """
    sources = _sources(auth)
    if sources.investments is None:
        return {"projection_error": "live balances unavailable"}
    return _projection_feed(sources.investments)


def _ledger_income(
    cur: psycopg.Cursor[tuple[Any, ...]],
    workspace_id: str,
    extra_sql: str = "true",
    hub_counted: Iterable[str | None] = (),
) -> tuple[float, float, list[str | None]]:
    """(all income, the interest in it, the keys of the credits making up that
    interest) on one workspace's ledger since YTD_START:
    counts_as_user_pnl for credits and for debits paid back more than in full,
    plus the posted / not-opening-balance filters every user P&L figure adds.
    """
    ws_sql, ws_params = _workspace_clause("t", workspace_id)
    counted = f"GREATEST(CASE WHEN t.type = 'credit' THEN 1 ELSE -1 END * {_PNL_AMOUNT_SQL}, 0)"
    interest_row = "t.type = 'credit' AND t.description ILIKE '%%interest%%'"
    income_sql = f"""
        SELECT COALESCE(SUM({counted}), 0)::float8,
            COALESCE(SUM({counted}) FILTER (WHERE {interest_row}), 0)::float8,
            array_agg({_CREDIT_KEY_SQL}) FILTER (WHERE {interest_row})
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        {_PARTS_JOIN}
        {_ALLOCATED_JOIN}
        WHERE (t.type = 'debit' OR NOT {_SPENDING_OFFSET_SQL})
          AND t.status = 'posted'
          AND t.source <> 'opening_balance'
          AND {_counts_as_user_pnl_sql("t", "a", "c")}
          AND t.date >= %(start)s
          AND t.date < %(end)s
          AND {extra_sql}
          {ws_sql}
    """  # noqa: S608 -- this module's SQL only; values are bound
    cur.execute(
        # pyrefly: ignore[bad-argument-type] -- assembled from this module's literals only
        income_sql,
        {"start": YTD_START, "end": _ytd_end(), "hub_counted": list(hub_counted), **ws_params, **_LEDGER_PARAMS},
    )
    # pyrefly: ignore[not-iterable] -- an aggregate without GROUP BY returns one row
    total, interest, keys = cur.fetchone()
    return total, interest, keys or []


@app.get("/api/prefill", response_model=None)
def prefill(auth: Annotated[dict[str, str], Depends(require_auth)]) -> dict[str, Any]:
    """Best-effort 2026 YTD figures to seed the estimator form.

    total_income: user P&L income — credits filed under an income category, or
    uncategorized and not a card refund. Refunds and reimbursements filed
    under a spending category are money back, not income, and a credit linked
    to the expense it repaid counts only for the part the link leaves over.
    It is the hint for pay, so with two workspaces it is the hub's alone:
    transfers are matched within a workspace, so pay moved on to a broker would
    count again there, and payouts there have their own figures below.
    interest_income: income whose description mentions 'interest' — heuristic,
    surfaced as a suggestion only. With two workspaces both ledgers add up: the
    investment side leaves out what _INVESTMENT_ROWS_SQL does and accounts whose
    wallets are all untaxed. interest_without_wallet is the part of it from
    accounts no wallet is tied to, which may be a cash-only IRA or HSA.
    reportable_gain: Realised Gain arising in Taxable Wallets only.
    ordinary_dividends / other_ordinary_income: investment income arising in
    Taxable Wallets only. Qualified dividends are not derived — the holding
    period they turn on is not in any description — so the user's own figure
    stands.
    """
    sources = _sources(auth)
    investments = sources.investments
    result: dict[str, Any] = {
        "year": 2026,
        "total_income": 0.0,
        "interest_income": 0.0,
        **(_reportable_gain(investments) if investments else {"gain_error": "capital gains unavailable"}),
        **(_reportable_income(investments) if investments else {"income_error": "investment income unavailable"}),
    }

    if not DATABASE_URL:
        result["error"] = "DATABASE_URL not configured"
        return result
    if not _allowed_workspace_ids():
        result["error"] = "no workspace configured — set HUB_WORKSPACE_ID or INVESTMENT_WORKSPACE_ID"
        return result
    if sources.pay is None or investments is None:
        result["error"] = _UNREADABLE
        return result

    try:
        with db_conn() as conn, conn.cursor() as cur:
            total, interest, hub_counted = _ledger_income(cur, sources.pay.get("X-Workspace-Id", ""))
            if sources.combined:
                invest_id = investments.get("X-Workspace-Id", "")
                taxable, unknown = (
                    _ledger_income(
                        cur, invest_id, f"{_INVESTMENT_ROWS_SQL} AND {_ACCOUNT_TAXABLE_SQL} IS {state}", hub_counted
                    )[1]
                    for state in ("TRUE", "NULL")
                )
                interest += taxable + unknown
                if unknown:
                    result["interest_without_wallet"] = round(unknown, 2)
        result["total_income"] = round(total, 2)
        result["interest_income"] = round(interest, 2)
    except Exception:
        logger.exception("Projection feed query failed")
        result["error"] = "database unavailable"
    return result


@app.exception_handler(Exception)
def unhandled(_request: Request, exc: Exception) -> JSONResponse:
    logger.error("Unhandled error", exc_info=exc)
    return JSONResponse(status_code=500, content={"error": "internal error"})
