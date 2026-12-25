"""The contribution and recovery routes belong to the assets module."""

from __future__ import annotations

import re
import uuid

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.api.contributions import router as contributions_router
from app.api.recovery_evidence import router as recovery_router
from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember

ROUTES = [
    (router, method, re.sub(r"\{[^}]+\}", str(uuid.UUID(int=1)), route.path))
    for router in (contributions_router, recovery_router)
    for route in router.routes
    if isinstance(route, APIRoute)
    for method in sorted(route.methods or ())
]


@pytest.mark.parametrize(("router", "method", "path"), ROUTES, ids=[f"{method} {path}" for _, method, path in ROUTES])
async def test_a_workspace_without_assets_gets_not_found(
    router: APIRouter, method: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    user = User(id=uuid.uuid4(), email="gate@example.com", hashed_password="x")
    workspace = Workspace(id=uuid.uuid4(), name="ws", kind="personal", module_allowlist=[])
    member = WorkspaceMember(id=uuid.uuid4(), workspace_id=workspace.id, user_id=user.id, role="owner")
    context = WorkspaceContext(workspace=workspace, member=member, user=user)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[current_workspace] = lambda: context
    app.dependency_overrides[current_writable_workspace] = lambda: context
    app.dependency_overrides[get_async_session] = lambda: None

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path)

    assert (response.status_code, response.json()) == (404, {"detail": "Not found"})
