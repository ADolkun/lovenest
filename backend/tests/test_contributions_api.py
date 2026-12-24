"""The contributions endpoints, the summary, and the projection feed.

What the pure tests cannot reach: tenancy, the write gate, the constraints that
keep meaningless rows out of the table, and the aggregate the tax sidecar's
projection reads.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.user import User
from app.models.workspace import Workspace

TODAY = date.today()


async def _wallet(client: AsyncClient, headers: dict[str, str], name: str, tax_treatment: str = "taxable") -> str:
    response = await client.post(
        "/api/asset-groups",
        json={"name": name, "tax_treatment": tax_treatment},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _contribute(client: AsyncClient, headers: dict[str, str], group_id: str, **overrides: object) -> Response:
    body = {
        "group_id": group_id,
        "kind": "contribution",
        "amount": 1000,
        "date": TODAY.isoformat(),
        **overrides,
    }
    return await client.post("/api/contributions", json=body, headers=headers)


@pytest.mark.asyncio
async def test_a_contribution_and_a_distribution_can_each_be_recorded(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")

    created = await _contribute(client, auth_headers, wallet, amount=5000)
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "contribution"
    assert created.json()["amount"] == 5000.0

    out = await _contribute(client, auth_headers, wallet, kind="distribution", amount=750)
    assert out.status_code == 201, out.text
    assert out.json()["kind"] == "distribution"

    listed = await client.get(f"/api/contributions?group_id={wallet}", headers=auth_headers)
    assert {row["kind"] for row in listed.json()} == {"contribution", "distribution"}


@pytest.mark.asyncio
async def test_net_contribution_falls_when_a_distribution_is_recorded(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    wallet = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    await _contribute(client, auth_headers, wallet, amount=7000)

    before = (await client.get("/api/contributions/summary", headers=auth_headers)).json()
    assert before[0]["net"] == 7000.0

    await _contribute(client, auth_headers, wallet, kind="distribution", amount=1500)
    after = (await client.get("/api/contributions/summary", headers=auth_headers)).json()
    assert after[0]["net"] == 5500.0
    assert after[0]["distributions"] == 1500.0


@pytest.mark.asyncio
async def test_the_summary_carries_the_employer_and_vesting_split(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    wallet = await _wallet(client, auth_headers, "401(k)", tax_treatment="traditional")
    await _contribute(client, auth_headers, wallet, amount=10000)
    await _contribute(
        client,
        auth_headers,
        wallet,
        amount=3000,
        party="employer",
        vested_on=date(TODAY.year + 2, 1, 1).isoformat(),
    )

    summary = (await client.get("/api/contributions/summary", headers=auth_headers)).json()[0]
    assert summary["own_contributions"] == 10000.0
    assert summary["employer_contributions"] == 3000.0
    assert summary["employer_unvested"] == 3000.0
    assert summary["net"] == 10000.0


@pytest.mark.asyncio
async def test_a_year_a_contribution_counts_against_can_differ_from_its_date(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    """A prior-year total typed in today still belongs to that year."""
    wallet = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    await _contribute(client, auth_headers, wallet, amount=5500, tax_year=2019)

    summary = (await client.get("/api/contributions/summary", headers=auth_headers)).json()[0]
    assert [year["tax_year"] for year in summary["years"]] == [2019]

    filtered = await client.get("/api/contributions?tax_year=2019", headers=auth_headers)
    assert len(filtered.json()) == 1
    assert (await client.get(f"/api/contributions?tax_year={TODAY.year}", headers=auth_headers)).json() == []


@pytest.mark.asyncio
async def test_a_tax_year_defaults_to_the_year_it_was_paid(client: AsyncClient, auth_headers: dict[str, str]) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")
    created = await _contribute(client, auth_headers, wallet, date="2024-06-01")
    assert created.json()["tax_year"] == 2024


@pytest.mark.asyncio
async def test_combinations_that_mean_nothing_are_refused(client: AsyncClient, auth_headers: dict[str, str]) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")

    employer_paying_out = await _contribute(client, auth_headers, wallet, kind="distribution", party="employer")
    assert employer_paying_out.status_code == 422

    own_money_vesting = await _contribute(client, auth_headers, wallet, vested_on=TODAY.isoformat())
    assert own_money_vesting.status_code == 422

    nothing_at_all = await _contribute(client, auth_headers, wallet, amount=0)
    assert nothing_at_all.status_code == 422


@pytest.mark.asyncio
async def test_editing_a_row_keeps_the_same_rules(client: AsyncClient, auth_headers: dict[str, str]) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")
    row = (await _contribute(client, auth_headers, wallet, amount=1000)).json()

    edited = await client.patch(f"/api/contributions/{row['id']}", json={"amount": 1200}, headers=auth_headers)
    assert edited.status_code == 200
    assert edited.json()["amount"] == 1200.0

    broken = await client.patch(
        f"/api/contributions/{row['id']}",
        json={"vested_on": TODAY.isoformat()},
        headers=auth_headers,
    )
    assert broken.status_code == 422


@pytest.mark.asyncio
async def test_moving_a_date_moves_the_year_it_counts_against_with_it(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")
    row = (await _contribute(client, auth_headers, wallet, date="2024-06-01")).json()

    moved = await client.patch(f"/api/contributions/{row['id']}", json={"date": "2025-06-01"}, headers=auth_headers)
    assert moved.json()["tax_year"] == 2025

    pinned = await client.patch(
        f"/api/contributions/{row['id']}",
        json={"date": "2026-04-01", "tax_year": 2025},
        headers=auth_headers,
    )
    assert pinned.json()["tax_year"] == 2025


@pytest.mark.asyncio
async def test_a_deleted_row_stops_counting(client: AsyncClient, auth_headers: dict[str, str]) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")
    row = (await _contribute(client, auth_headers, wallet, amount=1000)).json()

    deleted = await client.delete(f"/api/contributions/{row['id']}", headers=auth_headers)
    assert deleted.status_code == 204
    assert (await client.get("/api/contributions/summary", headers=auth_headers)).json() == []
    assert (await client.delete(f"/api/contributions/{row['id']}", headers=auth_headers)).status_code == 404


@pytest.mark.asyncio
async def test_another_workspace_neither_sees_nor_writes_these_rows(
    client: AsyncClient, auth_headers: dict[str, str], other_workspace_headers: dict[str, str]
) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")
    row = (await _contribute(client, auth_headers, wallet, amount=1000)).json()

    assert (await client.get("/api/contributions", headers=other_workspace_headers)).json() == []
    assert (await client.get("/api/contributions/summary", headers=other_workspace_headers)).json() == []

    written = await _contribute(client, other_workspace_headers, wallet, amount=1)
    assert written.status_code == 404

    for method in ("patch", "delete"):
        response = await getattr(client, method)(
            f"/api/contributions/{row['id']}",
            headers=other_workspace_headers,
            **({"json": {"amount": 2}} if method == "patch" else {}),
        )
        assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_viewer_may_read_the_figures_but_not_change_them(
    client: AsyncClient, auth_headers: dict[str, str], viewer_auth_headers: dict[str, str]
) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")
    row = (await _contribute(client, auth_headers, wallet, amount=1000)).json()

    assert (await client.get("/api/contributions/summary", headers=viewer_auth_headers)).status_code == 200
    assert (await _contribute(client, viewer_auth_headers, wallet)).status_code == 403
    assert (await client.delete(f"/api/contributions/{row['id']}", headers=viewer_auth_headers)).status_code == 403


@pytest.mark.asyncio
async def test_a_movement_can_be_refiled_under_another_wallet(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    """The dialog offers the wallet select; the payload has to be honoured, or
    correcting a mis-filed contribution silently does nothing.
    """
    first = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    second = await _wallet(client, auth_headers, "401(k)", tax_treatment="traditional")
    row = (await _contribute(client, auth_headers, first, amount=7000)).json()

    moved = await client.patch(
        f"/api/contributions/{row['id']}",
        headers=auth_headers,
        json={"group_id": second},
    )

    assert moved.status_code == 200
    assert moved.json()["group_id"] == second


@pytest.mark.asyncio
async def test_a_movement_cannot_be_refiled_into_another_workspace(
    client: AsyncClient, auth_headers: dict[str, str], other_workspace_headers: dict[str, str]
) -> None:
    mine = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    theirs = await _wallet(client, other_workspace_headers, "Theirs")
    row = (await _contribute(client, auth_headers, mine, amount=7000)).json()

    refused = await client.patch(
        f"/api/contributions/{row['id']}",
        headers=auth_headers,
        json={"group_id": theirs},
    )

    assert refused.status_code == 404


@pytest.mark.asyncio
async def test_the_summary_reports_the_wallets_own_currency(client: AsyncClient, auth_headers: dict[str, str]) -> None:
    """A contribution carries no currency of its own — it is in the currency
    of the wallet it was paid into. Comparing it against a balance converted
    to the reader's display currency would subtract euros from dollars, and
    two members of one workspace would read different returns off the same
    rows.
    """
    wallet = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    await _contribute(client, auth_headers, wallet, amount=7000)

    summary = (await client.get("/api/contributions/summary", headers=auth_headers)).json()[0]

    # No holdings, so the wallet has no currency and there is nothing to
    # compare against — reported as unknown rather than as a wrong number.
    assert summary["currency"] is None
    assert summary["current_value"] is None
    assert summary["return_net_of_contributions"] is None
    assert summary["net"] == 7000.0


@pytest.mark.parametrize(
    ("prices", "expected_value"),
    [
        ([None], None),
        ([None, Decimal("25")], None),
        ([Decimal("0")], 0.0),
        ([Decimal("25")], 25.0),
    ],
)
async def test_summary_requires_a_complete_valuation_to_report_return(
    session: AsyncSession,
    client: AsyncClient,
    auth_headers: dict[str, str],
    test_user: User,
    test_workspace: Workspace,
    prices: list[None] | list[Decimal | None] | list[Decimal],
    expected_value: float | None,
) -> None:
    wallet = await _wallet(client, auth_headers, "Brokerage")
    await _contribute(client, auth_headers, wallet, amount=1000)
    for index, price in enumerate(prices):
        session.add(
            Asset(
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                group_id=uuid.UUID(wallet),
                name=f"Holding {index}",
                type="crypto",
                currency="BRL",
                valuation_method="market_price",
                units=Decimal("1"),
                last_price=price,
                purchase_price=Decimal("1000"),
            )
        )
    await session.commit()

    summary = (await client.get("/api/contributions/summary", headers=auth_headers)).json()[0]
    assert summary["current_value"] == expected_value
    assert summary["return_net_of_contributions"] == (None if expected_value is None else expected_value - 1000)
    assert summary["net"] == 1000
    assert summary["currency"] == "BRL"


@pytest.mark.asyncio
async def test_a_holding_with_no_fx_rate_still_reports_return_in_its_wallets_currency(
    session: AsyncSession,
    client: AsyncClient,
    auth_headers: dict[str, str],
    test_user: User,
    test_workspace: Workspace,
) -> None:
    # The return compares native amounts in the wallet's own currency, so a
    # missing rate into the reader's currency takes nothing out of it.
    wallet = await _wallet(client, auth_headers, "Euro brokerage")
    await _contribute(client, auth_headers, wallet, amount=1000)
    session.add(
        Asset(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            group_id=uuid.UUID(wallet),
            name="Fund",
            type="stock",
            currency="XTS",
            valuation_method="market_price",
            units=Decimal("1"),
            last_price=Decimal("1200"),
            purchase_price=Decimal("1000"),
        )
    )
    await session.commit()

    groups = (await client.get("/api/asset-groups", headers=auth_headers)).json()
    group = next(g for g in groups if g["id"] == wallet)
    assert group["unconverted_count"] == 1
    assert group["current_value_primary"] == 0.0

    summary = (await client.get("/api/contributions/summary", headers=auth_headers)).json()[0]
    assert summary["currency"] == "XTS"
    assert summary["current_value"] == 1200.0
    assert summary["return_net_of_contributions"] == 200.0


@pytest.mark.asyncio
async def test_the_feed_uses_the_key_names_the_projection_already_reads(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    """The sidecar's engine reads a plain dict; a renamed key is silently
    read as zero, so the contract is the names themselves.
    """
    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    for key in (
        "trad_401k",
        "roth_ira",
        "hsa",
        "taxable",
        "roth_basis",
        "annual_trad_401k",
        "annual_roth",
        "annual_hsa",
        "annual_taxable",
    ):
        assert key in feed, key
    assert feed["annual_is_year_to_date"] is True


@pytest.mark.asyncio
async def test_the_feed_buckets_wallets_by_tax_character(client: AsyncClient, auth_headers: dict[str, str]) -> None:
    roth = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    await _wallet(client, auth_headers, "401(k)", tax_treatment="traditional")
    await _contribute(client, auth_headers, roth, amount=7000)

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert feed["annual_roth"] == 7000.0
    assert feed["annual_trad_401k"] == 0.0
    assert "annual_roth" in feed["live"]
    assert "hsa_receipts" not in feed["live"]


@pytest.mark.asyncio
async def test_a_bucket_with_no_wallet_is_not_claimed_as_live(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    """The zero is this application's, not the user's. Claiming it would
    overwrite a real HSA balance they typed into the planner with 0.
    """
    await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert feed["hsa"] == 0.0
    assert "hsa" not in feed["live"]
    assert "annual_hsa" not in feed["live"]
    assert "roth_ira" in feed["live"]
    assert "roth_basis" in feed["live"]


@pytest.mark.asyncio
async def test_a_tracked_bucket_holding_nothing_is_still_claimed(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    """A wallet the user keeps and has not funded is a real zero."""
    await _wallet(client, auth_headers, "HSA", tax_treatment="hsa")

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert feed["annual_hsa"] == 0.0
    assert "hsa" in feed["live"]
    assert "annual_hsa" in feed["live"]


@pytest.mark.parametrize(
    ("treatment", "balance_key", "annual_key"),
    [
        ("roth", "roth_ira", "annual_roth"),
        ("traditional", "trad_401k", "annual_trad_401k"),
        ("taxable", "taxable", "annual_taxable"),
        ("hsa", "hsa", "annual_hsa"),
    ],
)
async def test_an_incomplete_wallet_keeps_its_whole_bucket_out_of_live_balances(
    session: AsyncSession,
    client: AsyncClient,
    auth_headers: dict[str, str],
    test_user: User,
    test_workspace: Workspace,
    treatment: str,
    balance_key: str,
    annual_key: str,
) -> None:
    # One complete wallet cannot make an incomplete sibling's combined balance
    # authoritative. Both still have valid contribution and basis evidence.
    partial = await _wallet(client, auth_headers, "Missing quote", tax_treatment=treatment)
    complete = await _wallet(client, auth_headers, "Known value", tax_treatment=treatment)
    await _contribute(client, auth_headers, partial, amount=300)
    for wallet, price in ((partial, None), (complete, Decimal("50"))):
        session.add(
            Asset(
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                group_id=uuid.UUID(wallet),
                name="Holding",
                type="crypto",
                currency="BRL",
                valuation_method="market_price",
                units=Decimal("1"),
                last_price=price,
            )
        )
    unaffected_treatment = "taxable" if treatment != "taxable" else "hsa"
    await _wallet(client, auth_headers, "Unaffected", tax_treatment=unaffected_treatment)
    await session.commit()

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert balance_key not in feed["live"]
    assert annual_key in feed["live"]
    assert feed[annual_key] == 300
    assert unaffected_treatment in feed["live"]
    if treatment == "roth":
        assert "roth_basis" in feed["live"]
        assert feed["roth_basis"] == 300


@pytest.mark.asyncio
async def test_a_holding_with_no_fx_rate_keeps_its_bucket_out_of_live_balances(
    session: AsyncSession,
    client: AsyncClient,
    auth_headers: dict[str, str],
    test_user: User,
    test_workspace: Workspace,
) -> None:
    # Upstream #1266 leaves such a holding out of `current_value_primary`
    # rather than adding it at 1:1, so the bucket's balance is short by it.
    roth = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    await _contribute(client, auth_headers, roth, amount=300)
    for currency, price in (("BRL", Decimal("50")), ("XTS", Decimal("70"))):
        session.add(
            Asset(
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                group_id=uuid.UUID(roth),
                name=f"{currency} holding",
                type="stock",
                currency=currency,
                valuation_method="market_price",
                units=Decimal("1"),
                last_price=price,
            )
        )
    await session.commit()

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert feed["roth_ira"] == 50.0
    assert "roth_ira" not in feed["live"]
    assert "annual_roth" in feed["live"]
    assert "roth_basis" in feed["live"]


@pytest.mark.asyncio
async def test_the_feeds_withdrawable_basis_is_the_roth_wallets_net_contribution(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    roth = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    await _contribute(client, auth_headers, roth, amount=7000)
    await _contribute(client, auth_headers, roth, kind="distribution", amount=1000)

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert feed["roth_basis"] == 6000.0


@pytest.mark.asyncio
async def test_one_over_distributed_wallet_does_not_eat_anothers_basis(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    """The penalty rule is applied account by account, so the floor is too."""
    first = await _wallet(client, auth_headers, "Roth IRA A", tax_treatment="roth")
    second = await _wallet(client, auth_headers, "Roth IRA B", tax_treatment="roth")
    await _contribute(client, auth_headers, first, amount=7000)
    await _contribute(client, auth_headers, second, kind="distribution", amount=9000)

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert feed["roth_basis"] == 7000.0


@pytest.mark.asyncio
async def test_the_feed_counts_employer_money_towards_the_year_even_unvested(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    """Unvested money still lands in the account and still compounds."""
    plan = await _wallet(client, auth_headers, "401(k)", tax_treatment="traditional")
    await _contribute(client, auth_headers, plan, amount=20000)
    await _contribute(
        client,
        auth_headers,
        plan,
        amount=5000,
        party="employer",
        vested_on=date(TODAY.year + 2, 1, 1).isoformat(),
    )

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert feed["annual_trad_401k"] == 25000.0


@pytest.mark.asyncio
async def test_the_feed_says_what_it_could_not_bucket(client: AsyncClient, auth_headers: dict[str, str]) -> None:
    other = await _wallet(client, auth_headers, "Trust", tax_treatment="other")
    await _contribute(client, auth_headers, other, amount=1000)

    feed = (await client.get("/api/assets/projection-feed", headers=auth_headers)).json()
    assert set(feed["excluded"]) == {"other", "ungrouped"}
    assert feed["taxable"] == 0.0


@pytest.mark.asyncio
async def test_the_feed_is_scoped_to_one_workspace(
    client: AsyncClient, auth_headers: dict[str, str], other_workspace_headers: dict[str, str]
) -> None:
    roth = await _wallet(client, auth_headers, "Roth IRA", tax_treatment="roth")
    await _contribute(client, auth_headers, roth, amount=7000)

    feed = (await client.get("/api/assets/projection-feed", headers=other_workspace_headers)).json()
    assert feed["annual_roth"] == 0.0
    assert feed["roth_basis"] == 0.0
