from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.core.config import get_settings
from app.core.errors import AppError, BadRequestError, ForbiddenError, NotFoundError
from app.core.pipeline_config import get_pipeline_config
from app.db.session import get_db_session
from app.models.bin import Bin
from app.models.item import Item
from app.models.item_version import ItemVersion
from app.models.user import User
from app.models.workspace import BinGrant, WorkspaceGroup
from app.services.ai_settings import resolve_effective_ai_config
from app.services.authorization import (
    bin_access_clause,
    bin_capabilities,
    require_bin_access,
    require_workspace_member,
    require_workspace_members,
)
from app.services.ingestion.vector_index import build_vector_index
from app.services.storage import build_object_store
from app.services.workspaces import audit, lock_workspace, utcnow

router = APIRouter(prefix="/bins", tags=["bins"])
Visibility = Literal["private", "workspace", "restricted"]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class BinCreateRequest(BaseModel):
    title: Title
    description: str | None = Field(default=None, max_length=2000)
    vector_namespace: str | None = None  # Accepted for legacy clients; the server chooses the namespace.
    user_id: UUID | None = None
    visibility: Visibility = "private"
    contextual_retrieval_enabled: bool = False


class BinUpdateRequest(BaseModel):
    title: Title | None = None
    description: str | None = Field(default=None, max_length=2000)
    contextual_retrieval_enabled: bool | None = None


class BinResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID
    title: str
    description: str | None
    vector_namespace: str
    workspace_id: UUID | None = None
    visibility: Visibility = "private"
    contextual_retrieval_enabled: bool = False
    can_edit: bool = False
    can_manage: bool = False


class OwnershipInput(BaseModel):
    user_id: UUID


class GrantInput(BaseModel):
    user_id: UUID | None = None
    group_id: UUID | None = None
    role: Literal["editor", "viewer"] = "viewer"


class AccessInput(BaseModel):
    visibility: Visibility
    expected_updated_at: datetime
    grants: list[GrantInput] = Field(default_factory=list, max_length=500)


async def response_for(session: AsyncSession, record: Bin, user: User) -> BinResponse:
    edit, manage = await bin_capabilities(session, record, user.id)
    return BinResponse.model_validate(record).model_copy(update={"can_edit": edit, "can_manage": manage})


@router.get("", response_model=list[BinResponse])
async def list_bins(
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
    q: str = Query(default="", max_length=120),
    visibility: Visibility | None = Query(default=None),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> list[BinResponse]:
    if workspace_id:
        await require_workspace_member(session, workspace_id, current_user.id)
    query = select(
        Bin, bin_access_clause(current_user.id, write=True), bin_access_clause(current_user.id, manage=True)
    ).where(Bin.workspace_id == workspace_id, bin_access_clause(current_user.id))
    if q.strip():
        query = query.where(
            or_(Bin.title.icontains(q.strip(), autoescape=True), Bin.description.icontains(q.strip(), autoescape=True))
        )
    if visibility:
        query = query.where(Bin.visibility == visibility)
    records = await session.execute(query.order_by(Bin.created_at.desc(), Bin.id).offset(offset).limit(limit))
    return [
        BinResponse.model_validate(record).model_copy(update={"can_edit": bool(edit), "can_manage": bool(manage)})
        for record, edit, manage in records
    ]


@router.post("", response_model=BinResponse, status_code=status.HTTP_201_CREATED)
async def create_bin(
    payload: BinCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> BinResponse:
    if workspace_id:
        member = await lock_workspace(session, workspace_id, current_user.id, admin=False)
        if member.role == "viewer":
            raise ForbiddenError(message="Your workspace role is read-only")
    elif payload.visibility != "private":
        raise BadRequestError(message="Create shared bins inside a company workspace")
    if isinstance(session, AsyncSession):
        _, pipeline_config, _ = await resolve_effective_ai_config(
            session,
            user_id=current_user.id,
            workspace_id=workspace_id,
        )
    else:
        pipeline_config = get_pipeline_config()
    bin_record = Bin(
        user_id=current_user.id,
        workspace_id=workspace_id,
        visibility=payload.visibility,
        title=payload.title,
        description=payload.description,
        vector_namespace=f"bin-{uuid4().hex}",
        embedding_provider=pipeline_config.embedding.active_provider,
        embedding_model=pipeline_config.embedding.active_model,
        embedding_dimensions=pipeline_config.embedding.dimensions,
        contextual_retrieval_enabled=payload.contextual_retrieval_enabled,
    )
    session.add(bin_record)
    await session.flush()
    if workspace_id:
        audit(
            session, workspace_id, current_user.id, "bin.created", "bin", bin_record.id, visibility=payload.visibility
        )
    await session.commit()
    await session.refresh(bin_record)
    return await response_for(session, bin_record, current_user)


@router.get("/{bin_id}", response_model=BinResponse)
async def get_bin(
    bin_id: UUID, session: AsyncSession = Depends(get_db_session), current_user: User = Depends(get_current_user)
) -> BinResponse:
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id)
    return await response_for(session, record, current_user)


@router.patch("/{bin_id}", response_model=BinResponse)
async def update_bin(
    bin_id: UUID,
    payload: BinUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> BinResponse:
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id, write=True)
    fields = payload.model_fields_set
    if "title" in fields and payload.title is not None:
        record.title = payload.title
    if "description" in fields:
        record.description = payload.description
    if "contextual_retrieval_enabled" in fields and payload.contextual_retrieval_enabled is not None:
        record.contextual_retrieval_enabled = payload.contextual_retrieval_enabled
    if record.workspace_id:
        audit(
            session,
            record.workspace_id,
            current_user.id,
            "bin.updated",
            "bin",
            record.id,
            contextual_retrieval_enabled=record.contextual_retrieval_enabled,
        )
    await session.commit()
    await session.refresh(record)
    return await response_for(session, record, current_user)


@router.get("/{bin_id}/access")
async def get_access(
    bin_id: UUID, session: AsyncSession = Depends(get_db_session), current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id, manage=True)
    grants = await session.scalars(select(BinGrant).where(BinGrant.bin_id == bin_id))
    return {
        "visibility": record.visibility,
        "updated_at": record.updated_at,
        "grants": [{"user_id": grant.user_id, "group_id": grant.group_id, "role": grant.role} for grant in grants],
    }


@router.put("/{bin_id}/access", response_model=BinResponse)
async def set_access(
    bin_id: UUID,
    payload: AccessInput,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> BinResponse:
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id, manage=True)
    if record.workspace_id is None:
        raise BadRequestError(message="Personal bins cannot be shared. Create a company bin first.")
    workspace_id = record.workspace_id
    await lock_workspace(session, workspace_id, current_user.id, admin=False)
    await session.execute(select(Bin.id).where(Bin.id == bin_id).with_for_update())
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id, manage=True)
    await session.refresh(record)
    if payload.expected_updated_at != record.updated_at:
        raise AppError(409, "conflict", "Access changed since you opened this panel. Refresh before saving.")
    if payload.visibility == "private" and record.user_id != current_user.id:
        raise ForbiddenError(message="Only the bin owner can make it private")
    if payload.visibility != "restricted" and payload.grants:
        raise BadRequestError(message="Individual grants apply only to restricted bins")
    principals = set()
    grant_user_ids: set[UUID] = set()
    grant_group_ids: set[UUID] = set()
    for grant in payload.grants:
        if (grant.user_id is None) == (grant.group_id is None):
            raise BadRequestError(message="Select exactly one person or group per grant")
        principal = (grant.user_id, grant.group_id)
        if principal in principals:
            raise BadRequestError(message="Duplicate access grant")
        principals.add(principal)
        if grant.user_id is not None:
            grant_user_ids.add(grant.user_id)
        elif grant.group_id is not None:
            grant_group_ids.add(grant.group_id)
    if grant_user_ids:
        await require_workspace_members(session, workspace_id, grant_user_ids)
    if grant_group_ids:
        found_groups = set(
            await session.scalars(
                select(WorkspaceGroup.id).where(
                    WorkspaceGroup.id.in_(grant_group_ids),
                    WorkspaceGroup.workspace_id == workspace_id,
                )
            )
        )
        if found_groups != grant_group_ids:
            raise NotFoundError(message="Group not found")
    await session.execute(delete(BinGrant).where(BinGrant.bin_id == bin_id))
    session.add_all([BinGrant(bin_id=bin_id, **grant.model_dump()) for grant in payload.grants])
    record.visibility = payload.visibility
    record.updated_at = utcnow()
    audit(
        session,
        workspace_id,
        current_user.id,
        "bin.access_changed",
        "bin",
        bin_id,
        visibility=payload.visibility,
        grant_count=len(payload.grants),
    )
    await session.commit()
    return await response_for(session, record, current_user)


@router.put("/{bin_id}/ownership", status_code=204)
async def transfer_ownership(
    bin_id: UUID,
    payload: OwnershipInput,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> None:
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id, manage=True)
    if record.workspace_id is None:
        raise BadRequestError(message="Personal bins cannot be transferred")
    workspace_id = record.workspace_id
    await lock_workspace(session, workspace_id, current_user.id, admin=False)
    await session.execute(select(Bin.id).where(Bin.id == bin_id).with_for_update())
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id, manage=True)
    target = await require_workspace_member(session, workspace_id, payload.user_id)
    if target.role == "viewer":
        raise BadRequestError(message="Choose a member who can maintain this bin: editor, admin, or owner")
    previous_owner = record.user_id
    record.user_id = payload.user_id
    audit(
        session,
        workspace_id,
        current_user.id,
        "bin.ownership_transferred",
        "bin",
        bin_id,
        previous_owner=str(previous_owner),
        new_owner=str(payload.user_id),
    )
    await session.commit()


@router.delete("/{bin_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bin(
    bin_id: UUID, session: AsyncSession = Depends(get_db_session), current_user: User = Depends(get_current_user)
) -> None:
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id, manage=True)
    if record.workspace_id:
        await lock_workspace(session, record.workspace_id, current_user.id, admin=False)
    await session.execute(select(Bin.id).where(Bin.id == bin_id).with_for_update())
    record = await require_bin_access(session, bin_id=bin_id, user_id=current_user.id, manage=True)
    item_paths = list(await session.scalars(select(Item.storage_path).where(Item.bin_id == bin_id)))
    version_paths = list(
        await session.scalars(
            select(ItemVersion.storage_path)
            .join(Item, Item.id == ItemVersion.item_id)
            .where(Item.bin_id == bin_id, ItemVersion.storage_path.is_not(None))
        )
    )
    paths = {path for path in [*item_paths, *version_paths] if path}
    settings = get_settings()
    await build_vector_index(settings).delete_namespace(namespace=record.vector_namespace)
    store = build_object_store(settings)
    for storage_path in paths:
        await store.delete_async(storage_path)
    if record.workspace_id:
        audit(session, record.workspace_id, current_user.id, "bin.deleted", "bin", bin_id)
    await session.delete(record)
    await session.commit()
