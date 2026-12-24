"""A proposal with no date takes the workspace's day, not the server's (ADR 0009)."""

import uuid
from datetime import date
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import mcp_server.tools  # noqa: F401 -- importing it registers the tools
from app.core.app_clock import today_in
from app.models.account import Account
from app.models.user import User
from app.models.workspace import Workspace
from mcp_server.auth import CallContext
from mcp_server.registry import call_tool


@pytest.mark.parametrize(
    ("tool", "arguments", "field"),
    [
        ("propose_create_transaction", {}, "date"),
        ("propose_create_recurring_transaction", {"frequency": "weekly"}, "start_date"),
    ],
)
async def test_undated_proposal_uses_the_workspace_day(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    test_account: Account,
    tool: str,
    arguments: dict[str, str],
    field: str,
) -> None:
    # 26 hours apart, so the two never share a date and one always differs from the server's.
    zone = next(
        name
        for name in ("Pacific/Kiritimati", "Etc/GMT+12")
        if today_in(ZoneInfo(name)) != date.today()
    )
    test_workspace.timezone = zone
    await session.commit()

    result = await call_tool(
        session,
        CallContext(user_id=test_user.id, conversation_id=uuid.uuid4()),
        tool,
        {
            "description": "Lunch",
            "amount": 10,
            "type": "debit",
            "account_id": str(test_account.id),
            **arguments,
        },
    )

    assert "proposed" in result, result
    assert result["proposed"][field] == today_in(ZoneInfo(zone)).isoformat()
