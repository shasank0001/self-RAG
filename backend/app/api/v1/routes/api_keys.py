from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.auth.principal import generate_api_key
from app.core.errors import ForbiddenError, NotFoundError
from app.db.session import get_db_session
from app.models.api_key import ApiKey
from app.models.user import User
from app.models.workspace import WorkspaceAuditEvent
from app.services.authorization import list_accessible_bins, list_writable_bins, require_workspace_member
from app.services.workspaces import audit

router = APIRouter(prefix="/api-keys", tags=["api-keys"])

ApiKeyName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
AllowedScope = Literal["read", "write", "a2a:delegate"]


def _default_scopes() -> list[AllowedScope]:
    return ["read"]


class ApiKeyCreateRequest(BaseModel):
    name: ApiKeyName
    scopes: list[AllowedScope] = Field(default_factory=_default_scopes, min_length=1)
    allowed_bin_ids: list[UUID] | None = Field(default=None, min_length=1)
    expires_in_days: int | None = Field(default=None, ge=1, le=365)
    max_requests_per_day: int | None = Field(default=None, ge=1, le=1_000_000)
    max_cost_usd_per_day: float | None = Field(default=None, gt=0, le=100_000.0)


class ApiKeyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID | None = None
    created_by: UUID
    name: str
    key_prefix: str
    scopes: list[str]
    allowed_bin_ids: list[UUID] | None = None
    max_requests_per_day: int | None = None
    max_cost_usd_per_day: float | None = None
    requests_today: int = 0
    cost_usd_today: float = 0.0
    usage_window_date: date | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None
    created_at: datetime | None = None


class ApiKeyCreatedResponse(ApiKeyResponse):
    api_key: str


class AgentAuditEventResponse(BaseModel):
    id: UUID
    actor_id: UUID | None = None
    action: str
    resource_type: str
    resource_id: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


def _escape_like_prefix(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _serialize_api_key(record: ApiKey) -> ApiKeyResponse:
    allowed = (
        [UUID(str(bid)) for bid in record.allowed_bin_ids]
        if record.allowed_bin_ids is not None
        else None
    )
    today = datetime.now(UTC).date()
    is_current_window = record.usage_window_date == today
    requests_today = int(record.requests_today or 0) if is_current_window else 0
    cost_usd_today = float(record.cost_usd_today or 0.0) if is_current_window else 0.0
    max_cost = float(record.max_cost_usd_per_day) if record.max_cost_usd_per_day is not None else None
    return ApiKeyResponse(
        id=record.id,
        workspace_id=record.workspace_id,
        created_by=record.created_by,
        name=record.name,
        key_prefix=record.key_prefix,
        scopes=list(record.scopes or ["read"]),
        allowed_bin_ids=allowed,
        max_requests_per_day=record.max_requests_per_day,
        max_cost_usd_per_day=max_cost,
        requests_today=requests_today,
        cost_usd_today=cost_usd_today,
        usage_window_date=record.usage_window_date,
        expires_at=record.expires_at,
        revoked_at=record.revoked_at,
        last_used_at=record.last_used_at,
        created_at=record.created_at,
    )


@router.get("/audit", response_model=list[AgentAuditEventResponse])
async def list_agent_audit_events(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
    action_prefix: Annotated[str | None, Query(max_length=64)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[AgentAuditEventResponse]:
    if workspace_id is None:
        return []
    member = await require_workspace_member(session, workspace_id, current_user.id)
    stmt = select(WorkspaceAuditEvent).where(
        WorkspaceAuditEvent.workspace_id == workspace_id,
        or_(
            WorkspaceAuditEvent.action.like("mcp.%"),
            WorkspaceAuditEvent.action.like("a2a.%"),
            WorkspaceAuditEvent.action.like("api_key.%"),
        ),
    )
    if member.role not in {"owner", "admin"}:
        stmt = stmt.where(WorkspaceAuditEvent.actor_id == current_user.id)
    if action_prefix and action_prefix.strip():
        escaped = _escape_like_prefix(action_prefix.strip())
        stmt = stmt.where(WorkspaceAuditEvent.action.like(f"{escaped}%", escape="\\"))

    records = list(
        await session.scalars(
            stmt.order_by(WorkspaceAuditEvent.created_at.desc(), WorkspaceAuditEvent.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )
    return [
        AgentAuditEventResponse(
            id=record.id,
            actor_id=record.actor_id,
            action=record.action,
            resource_type=record.resource_type,
            resource_id=record.resource_id,
            details=dict(record.details or {}),
            created_at=record.created_at,
        )
        for record in records
    ]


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
    unique_scopes = sorted(set(payload.scopes)) or ["read"]
    requests_write_scope = "write" in unique_scopes
    requests_delegate_scope = "a2a:delegate" in unique_scopes

    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        if member.role == "viewer" and (requests_write_scope or requests_delegate_scope):
            raise ForbiddenError(
                message="Workspace viewers cannot create API keys with write or a2a:delegate scopes"
            )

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
            if requests_write_scope:
                writable_bins = await list_writable_bins(
                    session,
                    user_id=current_user.id,
                    bin_ids=deduped,
                )
                if len(writable_bins) != len(deduped):
                    raise ForbiddenError(
                        message="You must have write access to every selected bin to create a write-scoped API key"
                    )
        normalized_bin_ids = [str(bid) for bid in deduped] if deduped else None

    raw_key, key_prefix, key_hash = generate_api_key()
    expires_at = (
        datetime.now(UTC) + timedelta(days=payload.expires_in_days)
        if payload.expires_in_days is not None
        else None
    )
    max_cost_decimal = (
        Decimal(str(payload.max_cost_usd_per_day)).quantize(Decimal("0.000001"))
        if payload.max_cost_usd_per_day is not None
        else None
    )

    record = ApiKey(
        workspace_id=workspace_id,
        created_by=current_user.id,
        name=payload.name,
        key_prefix=key_prefix,
        key_hash=key_hash,
        scopes=unique_scopes,
        allowed_bin_ids=normalized_bin_ids,
        max_requests_per_day=payload.max_requests_per_day,
        max_cost_usd_per_day=max_cost_decimal,
        requests_today=0,
        cost_usd_today=Decimal("0"),
        usage_window_date=datetime.now(UTC).date(),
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
            max_requests_per_day=payload.max_requests_per_day,
            max_cost_usd_per_day=payload.max_cost_usd_per_day,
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
