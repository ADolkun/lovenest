import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.database import get_async_session
from app.core.module_gate import require_module
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.schemas.asset_contribution import (
    AssetContributionCreate,
    AssetContributionRead,
    AssetContributionUpdate,
    ContributionSummaryRead,
)
from app.schemas.contribution_import import (
    ContributionImportPreview,
    ContributionImportResult,
)
from app.services import contribution_import_service, contribution_service
from app.services.module_service import ModuleId

router = APIRouter(
    prefix="/api/contributions",
    tags=["contributions"],
    dependencies=[Depends(require_module(ModuleId.ASSETS))],
)


@router.get("", response_model=list[AssetContributionRead])
async def list_contributions(
    group_id: uuid.UUID | None = Query(None),
    tax_year: int | None = Query(None, ge=1900, le=2200),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> list[AssetContributionRead]:
    return await contribution_service.list_contributions(
        session, ctx.workspace.id, group_id=group_id, tax_year=tax_year, as_of=app_today()
    )


@router.get("/summary", response_model=list[ContributionSummaryRead])
async def contribution_summary(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> list[ContributionSummaryRead]:
    """Net Contribution per wallet, with the employer and vesting split and the
    per-year totals annual limits are measured against.
    """
    return await contribution_service.summaries(session, ctx.workspace.id, ctx.user_id, as_of=app_today())


@router.post("", response_model=AssetContributionRead, status_code=status.HTTP_201_CREATED)
async def create_contribution(
    data: AssetContributionCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> AssetContributionRead:
    return await contribution_service.create_contribution(session, ctx.workspace.id, data, as_of=app_today())


@router.patch("/{contribution_id}", response_model=AssetContributionRead)
async def update_contribution(
    contribution_id: uuid.UUID,
    data: AssetContributionUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> AssetContributionRead:
    row = await contribution_service.update_contribution(
        session, contribution_id, ctx.workspace.id, data, as_of=app_today()
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contribution not found")
    return row


@router.delete("/{contribution_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_contribution(
    contribution_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> None:
    deleted = await contribution_service.delete_contribution(session, contribution_id, ctx.workspace.id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contribution not found")


@router.post("/import/preview", response_model=ContributionImportPreview)
async def preview_contribution_import(
    file: UploadFile = File(...),
    group_id: uuid.UUID = Form(...),
    account: str | None = Form(None),
    date_format: str | None = Form(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> ContributionImportPreview:
    """Read an account history and say what importing it would do. Writes nothing.

    Read-gated like the order-import preview: a viewer may look at a file
    without being able to commit it.
    """
    return await contribution_import_service.preview(
        session,
        ctx.workspace.id,
        await file.read(),
        group_id=group_id,
        account=account,
        date_format=date_format,
    )


@router.post("/import", response_model=ContributionImportResult)
async def import_contributions(
    file: UploadFile = File(...),
    group_id: uuid.UUID = Form(...),
    account: str | None = Form(None),
    date_format: str | None = Form(None),
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> ContributionImportResult:
    return await contribution_import_service.import_contributions(
        session,
        ctx.workspace.id,
        ctx.user_id,
        await file.read(),
        group_id=group_id,
        account=account,
        filename=file.filename,
        date_format=date_format,
    )
