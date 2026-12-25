"""Lovenest adjustments to upstream's reconciliation module."""

import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import Column
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reconciliation import (
    ReconciliationEvent,
    ReconciliationRule,
    ReconciliationSuggestion,
)
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.user import User
from app.models.workspace import Workspace
from app.services import reconciliation_rule_service as rule_service
from app.services.transfer_detection_service import detect_transfer_pairs
from tests import test_transfer_matching_rules as matching


def test_a_rule_can_target_lovenest_cash_accounts() -> None:
    """Lovenest's account type is `cash`; upstream names it `wallet`."""
    clean = rule_service.validate_config(
        {"outcome": "link", "when": {"account_types": ["cash", "checking"]}},
        whole=False,
    )
    assert clean["when"]["account_types"] == ["cash", "checking"]

    with pytest.raises(rule_service.RuleError):
        rule_service.validate_config({"outcome": "link", "when": {"account_types": ["wallet"]}}, whole=False)


@pytest.mark.parametrize(
    "column",
    [
        ReconciliationRule.__table__.c.user_id,
        ReconciliationSuggestion.__table__.c.resolved_by,
        ReconciliationEvent.__table__.c.user_id,
    ],
    ids=["rule-author", "suggestion-resolver", "event-actor"],
)
def test_deleting_a_user_does_not_block_on_reconciliation_audit_columns(column: Column[uuid.UUID]) -> None:
    """`admin_service.delete_user` leaves workspace-owned rows in place."""
    (foreign_key,) = column.foreign_keys
    assert foreign_key.column.table.name == "users"
    assert foreign_key.ondelete == "SET NULL"


@pytest.mark.asyncio
async def test_a_question_about_a_row_linked_since_it_was_asked_says_why_it_is_refused(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
) -> None:
    owner, workspace = test_user.id, test_workspace.id
    source = await matching._account(session, owner, workspace, "Source")
    target = await matching._account(session, owner, workspace, "Target")
    debits = [
        await matching._txn(
            session,
            owner,
            workspace,
            source,
            amount="300.00",
            kind="debit",
            when=matching.TODAY,
            description=f"VIREMENT TRANSFER REF {ref}",
        )
        for ref in ("333300001", "444400001")
    ]
    arriving = await matching._txn(
        session,
        owner,
        workspace,
        target,
        amount="300.00",
        kind="credit",
        when=matching.TODAY,
        description="RECU TRANSFER REF 00001",
    )
    assert await detect_transfer_pairs(session, workspace) == 0
    await session.commit()
    (question, *_) = await matching._pending(session, workspace)
    payback = await matching._txn(
        session,
        owner,
        workspace,
        target,
        amount="20.00",
        kind="credit",
        when=matching.TODAY,
        description="PAYBACK",
    )
    session.add_all(
        ReimbursementAllocation(
            workspace_id=workspace, anchor_id=debit.id, counterpart_id=payback.id, amount=Decimal(10)
        )
        for debit in debits
    )
    await session.commit()

    resp = await client.post(f"/api/reconciliation/suggestions/{question.id}/accept", headers=auth_headers)

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "reimbursement_linked"
    await session.refresh(arriving)
    assert arriving.transfer_pair_id is None
