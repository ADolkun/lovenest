"""Undoing an evidence import writes holdings, so it needs the assets module."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.import_log import ImportLog
from app.models.user import User
from app.models.workspace import Workspace
from app.services import module_limit_service
from app.services.module_service import ModuleId


async def test_undoing_an_evidence_import_needs_the_assets_module(
    monkeypatch: pytest.MonkeyPatch,
    client: AsyncClient,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    auth_headers: dict[str, str],
) -> None:
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    log = ImportLog(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        entity="asset_evidence",
        filename="evidence.csv",
        format="csv",
        transaction_count=0,
    )
    session.add(log)
    await module_limit_service.set_limit(
        session, test_user.id, [module.value for module in ModuleId if module != ModuleId.ASSETS]
    )
    await session.commit()

    refused = await client.delete(f"/api/import-logs/{log.id}", headers=auth_headers)

    assert refused.status_code == 404
    assert await session.get(ImportLog, log.id) is not None
