"""Access tokens against Lovenest's own routes: the tax and evidence routes
under /api/assets stay closed whatever the scope, and undoing an import needs
the scope of what the undo removes, not only `transactions:write`.
"""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.import_log import ImportLog
from app.models.user import User
from app.models.workspace import Workspace


async def _token(client: AsyncClient, headers: dict[str, Any], scopes: list[str]) -> dict[str, Any]:
    resp = await client.post("/api/access-tokens", headers=headers, json={"name": "script", "scopes": scopes})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


@pytest.mark.asyncio
async def test_an_assets_token_reads_holdings_but_not_tax_or_evidence(
    client: AsyncClient, auth_headers: dict[str, Any]
) -> None:
    bearer = await _token(client, auth_headers, ["assets:write"])
    assert (await client.get("/api/assets", headers=bearer)).status_code == 200
    asset_id = uuid.uuid4()
    for path in (
        "/api/assets/reportable-gain",
        "/api/assets/projection-feed",
        "/api/assets/income",
        f"/api/assets/evidence?group_id={uuid.uuid4()}",
        "/api/assets/timeline",
        f"/api/assets/{asset_id}/tax-lots",
        f"/api/assets/{asset_id}/wash-sale",
    ):
        assert (await client.get(path, headers=bearer)).status_code == 403, path


async def _log(session: AsyncSession, workspace: Workspace, user: User, entity: str) -> ImportLog:
    log = ImportLog(
        user_id=user.id,
        workspace_id=workspace.id,
        entity=entity,
        filename="synthetic.csv",
        format="csv",
        transaction_count=0,
    )
    session.add(log)
    await session.commit()
    return log


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entity", "scopes", "allowed"),
    [
        ("asset_orders", ["transactions:write"], False),
        ("asset_orders", ["transactions:write", "assets:write"], True),
        ("asset_evidence", ["transactions:write", "assets:write"], False),
        ("asset_contributions", ["transactions:write", "assets:write"], False),
        ("transactions", ["transactions:write"], True),
    ],
)
async def test_undoing_an_import_needs_the_scope_of_what_it_removes(
    client: AsyncClient,
    auth_headers: dict[str, Any],
    session: AsyncSession,
    test_workspace: Workspace,
    test_user: User,
    entity: str,
    scopes: list[str],
    allowed: bool,
) -> None:
    log = await _log(session, test_workspace, test_user, entity)
    bearer = await _token(client, auth_headers, scopes)
    resp = await client.delete(f"/api/import-logs/{log.id}", headers=bearer)
    if allowed:
        assert resp.status_code == 204, resp.text
    else:
        assert resp.status_code == 403, resp.text
        assert await session.get(ImportLog, log.id) is not None


@pytest.mark.asyncio
async def test_an_assets_token_neither_sets_nor_reads_a_wallets_tax_treatment(
    client: AsyncClient,
    auth_headers: dict[str, Any],
) -> None:
    """The treatment decides what the tax planner counts, and the tax routes
    are closed to tokens; managing wallets otherwise stays open.
    """
    group = (
        await client.post(
            "/api/asset-groups",
            headers=auth_headers,
            json={"name": "Retirement", "tax_treatment": "roth"},
        )
    ).json()
    bearer = await _token(client, auth_headers, ["assets:write"])

    flip = await client.patch(
        f"/api/asset-groups/{group['id']}",
        headers=bearer,
        json={"tax_treatment": "taxable"},
    )
    assert flip.status_code == 403
    created = await client.post(
        "/api/asset-groups",
        headers=bearer,
        json={"name": "Shelter", "tax_treatment": "hsa"},
    )
    assert created.status_code == 403

    renamed = await client.patch(
        f"/api/asset-groups/{group['id']}",
        headers=bearer,
        json={"name": "Long term"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Long term"
    assert "tax_treatment" not in renamed.json()
    plain = await client.post("/api/asset-groups", headers=bearer, json={"name": "Brokerage"})
    assert plain.status_code == 201
    assert "tax_treatment" not in plain.json()
    listed = (await client.get("/api/asset-groups", headers=bearer, params={"include_empty": True})).json()
    assert listed
    assert all("tax_treatment" not in wallet for wallet in listed)

    own = (await client.get("/api/asset-groups", headers=auth_headers, params={"include_empty": True})).json()
    assert {w["name"]: w["tax_treatment"] for w in own} == {"Long term": "roth", "Brokerage": "taxable"}


_ORDERS_CSV = b"date,ticker,kind,quantity,price\n2026-01-05,ABC,buy,1,10\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["evidence", "opening_lots", "anything"])
async def test_a_token_previews_no_import_mode_but_orders(
    client: AsyncClient, auth_headers: dict[str, Any], mode: str
) -> None:
    bearer = await _token(client, auth_headers, ["assets:write"])
    resp = await client.post(
        "/api/assets/import/preview",
        headers=bearer,
        data={"mode": mode, "group_id": str(uuid.uuid4())},
        files={"file": ("orders.csv", _ORDERS_CSV, "text/csv")},
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["evidence", "opening_lots"])
async def test_a_token_imports_no_evidence(client: AsyncClient, auth_headers: dict[str, Any], mode: str) -> None:
    bearer = await _token(client, auth_headers, ["assets:write"])
    resp = await client.post(
        "/api/assets/import",
        headers=bearer,
        json={"mode": mode, "group_id": str(uuid.uuid4()), "expected_revision": "0" * 64, "observations": []},
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_a_token_still_previews_and_imports_orders(client: AsyncClient, auth_headers: dict[str, Any]) -> None:
    bearer = await _token(client, auth_headers, ["assets:write"])
    # Unreadable columns, so no quote is looked up.
    preview = await client.post(
        "/api/assets/import/preview", headers=bearer, files={"file": ("orders.csv", b"a,b\n1,2\n", "text/csv")}
    )
    assert preview.status_code == 200, preview.text
    wallet = await client.post("/api/asset-groups", headers=auth_headers, json={"name": "Wallet"})
    assert wallet.status_code == 201, wallet.text
    imported = await client.post(
        "/api/assets/import", headers=bearer, json={"orders": [], "group_id": wallet.json()["id"]}
    )
    assert imported.status_code == 200, imported.text


@pytest.mark.asyncio
async def test_a_token_lists_an_evidence_import_without_its_record_counts(
    client: AsyncClient,
    auth_headers: dict[str, Any],
    session: AsyncSession,
    test_workspace: Workspace,
    test_user: User,
) -> None:
    await _log(session, test_workspace, test_user, "asset_evidence")
    bearer = await _token(client, auth_headers, ["transactions:read"])

    [by_token] = (await client.get("/api/import-logs", headers=bearer)).json()
    [by_session] = (await client.get("/api/import-logs", headers=auth_headers)).json()

    assert by_token["evidence"] is None
    assert by_session["evidence"] == {"observations": 0, "applications": 0, "links": 0}
