"""The account of a synced wallet, against real PostgreSQL.

SQLite compares whole rows without complaint; PostgreSQL refuses `DISTINCT` over an
account's JSON columns, which turned the wallet list into a 500.
"""

from collections.abc import Callable
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.services import asset_group_service
from tests.test_account_balances_scope_postgres import _user_and_workspace


@pytest.mark.asyncio
@pytest.mark.parametrize("accounts", [1, 2])
async def test_a_synced_wallet_names_its_account_only_when_there_is_one(
    postgres_sessions: Callable[[], AsyncSession], accounts: int
) -> None:
    async with postgres_sessions() as session:
        user, workspace = await _user_and_workspace(session, "home")
        group = AssetGroup(
            id=uuid4(), user_id=user.id, workspace_id=workspace.id, source="simplefin", name="Synced wallet"
        )
        rows = [
            Account(
                id=uuid4(),
                user_id=user.id,
                workspace_id=workspace.id,
                external_id=f"provider-{index}",
                name=f"Brokerage {index}",
                type="investment",
                balance=Decimal(100),
                currency="USD",
            )
            for index in range(accounts)
        ]
        session.add_all([group, *rows])
        await session.flush()
        # Two holdings per account: the join repeats the account, the answer must not.
        session.add_all(
            Asset(
                user_id=user.id,
                workspace_id=workspace.id,
                group_id=group.id,
                name=f"Holding {number}",
                type="investment",
                currency="USD",
                account_external_id=row.external_id,
            )
            for row in rows
            for number in range(2)
        )
        await session.commit()

        read = await asset_group_service.get_group(session, group.id, workspace.id, user.id)

        assert read is not None
        assert read.account_id == (rows[0].id if accounts == 1 else None)
