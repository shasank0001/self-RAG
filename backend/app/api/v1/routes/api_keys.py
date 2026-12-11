from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.auth.principal import generate_api_key
from app.core.errors import ForbiddenError, NotFoundError
from app.db.session import get_db_session
from app.models.api_key import ApiKey
from app.models.user import User
from app.services.authorization import list_accessible_bins, require_workspace_member
from app.services.workspaces import audit

router = APIRouter(prefix="/api-keys", tags=["api-keys"])

ApiKeyName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
AllowedScope = Literal["read"]


def _default_scopes() -> list[AllowedScope]:
    return ["read"]


class ApiKeyCreateRequest(BaseModel):
    name: ApiKeyName
    scopes: list[AllowedScope] = Field(default_factory=_default_scopes, min_length=1)
    allowed_bin_ids: list[UUID] | None = Field(default=None, min_length=1)
    expires_in_days: int | None = Field(default=None, ge=1, le=365)


class ApiKeyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID | None = None
    created_by: UUID
    name: str
    key_prefix: str
    scopes: list[str]
    allowed_bin_ids: list[UUID] | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None
    created_at: datetime | None = None


class ApiKeyCreatedResponse(ApiKeyResponse):
    api_key: str


def _serialize_api_key(record: ApiKey) -> ApiKeyResponse:
    allowed = (
        [UUID(str(bid)) for bid in record.allowed_bin_ids]
        if record.allowed_bin_ids is not None
        else None
    )
    return ApiKeyResponse(
        id=record.id,
        workspace_id=record.workspace_id,
        created_by=record.created_by,
        name=record.name,
        key_prefix=record.key_prefix,
        scopes=list(record.scopes or ["read"]),
        allowed_bin_ids=allowed,
        expires_at=record.expires_at,
        revoked_at=record.revoked_at,
        last_used_at=record.last_used_at,
        created_at=record.created_at,
    )


@router.get("", response_model=list[ApiKeyResponse])
async def list_api_keys(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[ApiKeyResponse]:
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        stmt = select(ApiKey).where(ApiKey.workspace_id == workspace_id)
        if member.role not in {"owner", "admin"}:
            stmt = stmt.where(ApiKey.created_by == current_user.id)
    else:
        stmt = select(ApiKey).where(
            ApiKey.workspace_id.is_(None),
            ApiKey.created_by == current_user.id,
        )

    records = list(
        await session.scalars(stmt.order_by(ApiKey.created_at.desc(), ApiKey.id.desc()).offset(offset).limit(limit))
    )
    return [_serialize_api_key(record) for record in records]


@router.post("", response_model=ApiKeyCreatedResponse, status_code=status.HTTP_201_CREATED)
async def create_api_key(
    payload: ApiKeyCreateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> ApiKeyCreatedResponse:
    if workspace_id is not None:
        await require_workspace_member(session, workspace_id, current_user.id)

    normalized_bin_ids: list[str] | None = None
    if payload.allowed_bin_ids is not None:
        deduped: list[UUID] = []
        for bid in payload.allowed_bin_ids:
            if bid not in deduped:
                deduped.append(bid)
        if deduped:
            accessible_bins = await list_accessible_bins(
                session,
                user_id=current_user.id,
                bin_ids=deduped,
            )
            if len(accessible_bins) != len(deduped):
                raise NotFoundError(message="Bin not found")
            if any(target_bin.workspace_id != workspace_id for target_bin in accessible_bins):
                raise ForbiddenError(message="Selected bin does not belong to the active workspace")
        normalized_bin_ids = [str(bid) for bid in deduped] if deduped else None

    raw_key, key_prefix, key_hash = generate_api_key()
    expires_at = (
        datetime.now(UTC) + timedelta(days=payload.expires_in_days)
        if payload.expires_in_days is not None
        else None
    )
    unique_scopes = sorted(set(payload.scopes)) or ["read"]

    record = ApiKey(
        workspace_id=workspace_id,
        created_by=current_user.id,
        name=payload.name,
        key_prefix=key_prefix,
        key_hash=key_hash,
        scopes=unique_scopes,
        allowed_bin_ids=normalized_bin_ids,
        expires_at=expires_at,
    )
    session.add(record)
    await session.flush()

    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "api_key.created",
            "api_key",
            record.id,
            key_prefix=key_prefix,
            scopes=unique_scopes,
            bin_count=len(normalized_bin_ids) if normalized_bin_ids is not None else "all",
        )

    await session.commit()
    base = _serialize_api_key(record)
    return ApiKeyCreatedResponse(**base.model_dump(), api_key=raw_key)


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(
    key_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> Response:
    is_workspace_admin = False
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        is_workspace_admin = member.role in {"owner", "admin"}

    record = await session.scalar(select(ApiKey).where(ApiKey.id == key_id))
    if record is None or record.workspace_id != workspace_id:
        raise NotFoundError(message="API key not found")
    if record.created_by != current_user.id and not is_workspace_admin:
        raise ForbiddenError(message="You can only revoke your own API keys")

    if record.revoked_at is None:
        record.revoked_at = datetime.now(UTC)
        if workspace_id is not None:
            audit(
                session,
                workspace_id,
                current_user.id,
                "api_key.revoked",
                "api_key",
                record.id,
                key_prefix=record.key_prefix,
            )
        await session.commit()

    return Response(status_code=status.HTTP_204_NO_CONTENT)
