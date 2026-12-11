from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.core.errors import BadRequestError, NotFoundError
from app.db.session import get_db_session
from app.models.memory_and_digest import MemoryKind, UserMemory
from app.models.user import User
from app.services.authorization import require_workspace_member
from app.services.memory_service import compute_memory_embedding, contains_secret_like_content

router = APIRouter(prefix="/memories", tags=["memories"])

MemoryContent = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


class MemoryCreateRequest(BaseModel):
    kind: MemoryKind = MemoryKind.SEMANTIC
    content: MemoryContent
    enabled: bool = True


class MemoryUpdateRequest(BaseModel):
    content: MemoryContent | None = None
    enabled: bool | None = None


class MemoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    workspace_id: UUID | None = None
    kind: MemoryKind
    content: str
    source_session_id: UUID | None = None
    enabled: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None


@router.get("", response_model=list[MemoryResponse])
async def list_memories(
    kind: MemoryKind | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[MemoryResponse]:
    if workspace_id is not None:
        await require_workspace_member(session, workspace_id, current_user.id)
        ws_clause = UserMemory.workspace_id == workspace_id
    else:
        ws_clause = UserMemory.workspace_id.is_(None)

    stmt = select(UserMemory).where(UserMemory.user_id == current_user.id, ws_clause)
    if kind is not None:
        stmt = stmt.where(UserMemory.kind == kind)
    rows = list(
        await session.scalars(
            stmt.order_by(UserMemory.updated_at.desc(), UserMemory.id.desc()).offset(offset).limit(limit)
        )
    )
    return [MemoryResponse.model_validate(row) for row in rows]


@router.post("", response_model=MemoryResponse, status_code=status.HTTP_201_CREATED)
async def create_memory(
    payload: MemoryCreateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> MemoryResponse:
    if workspace_id is not None:
        await require_workspace_member(session, workspace_id, current_user.id)
    if contains_secret_like_content(payload.content):
        raise BadRequestError(
            code="memory_contains_secret",
            message="Memories cannot store API keys, tokens, or passwords.",
        )

    vector = await compute_memory_embedding(payload.content)
    record = UserMemory(
        user_id=current_user.id,
        workspace_id=workspace_id,
        kind=payload.kind,
        content=payload.content,
        enabled=payload.enabled,
        embedding=vector,
    )
    session.add(record)
    await session.commit()
    return MemoryResponse.model_validate(record)


@router.patch("/{memory_id}", response_model=MemoryResponse)
async def update_memory(
    memory_id: UUID,
    payload: MemoryUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> MemoryResponse:
    if workspace_id is not None:
        await require_workspace_member(session, workspace_id, current_user.id)

    record = await session.scalar(select(UserMemory).where(UserMemory.id == memory_id))
    if record is None or record.user_id != current_user.id or record.workspace_id != workspace_id:
        raise NotFoundError(message="Memory not found")

    if payload.content is not None:
        if contains_secret_like_content(payload.content):
            raise BadRequestError(
                code="memory_contains_secret",
                message="Memories cannot store API keys, tokens, or passwords.",
            )
        record.content = payload.content
        record.embedding = await compute_memory_embedding(payload.content)
    if payload.enabled is not None:
        record.enabled = payload.enabled

    await session.commit()
    return MemoryResponse.model_validate(record)


@router.delete("/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_memory(
    memory_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> Response:
    if workspace_id is not None:
        await require_workspace_member(session, workspace_id, current_user.id)

    record = await session.scalar(select(UserMemory).where(UserMemory.id == memory_id))
    if record is None or record.user_id != current_user.id or record.workspace_id != workspace_id:
        raise NotFoundError(message="Memory not found")

    await session.delete(record)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
