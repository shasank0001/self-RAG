from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.db.session import get_db_session
from app.models.chat_session import ChatSession
from app.models.user import User
from app.services.authorization import require_session_owner, require_workspace_member, validate_session_bins

router = APIRouter(prefix="/sessions", tags=["sessions"])


class SessionCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    initial_bin_ids: list[UUID] = Field(default_factory=list, max_length=500)
    last_active_bin_ids: list[UUID] = Field(default_factory=list, max_length=500)
    user_id: UUID | None = None


class SessionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID | None = None
    user_id: UUID
    title: str
    initial_bin_ids: list[UUID]
    last_active_bin_ids: list[UUID]
    created_at: datetime | None = None
    updated_at: datetime | None = None


class SessionBinsUpdateRequest(BaseModel):
    bin_ids: list[UUID] = Field(default_factory=list, max_length=500)


@router.get(
    "",
    response_model=list[SessionResponse],
    summary="List chat sessions",
    description="Lists chat sessions owned by the authenticated user.",
)
async def list_sessions(
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[SessionResponse]:
    if workspace_id:
        await require_workspace_member(session, workspace_id, current_user.id)
    result = await session.execute(
        select(ChatSession)
        .where(ChatSession.user_id == current_user.id, ChatSession.workspace_id == workspace_id)
        .order_by(ChatSession.created_at.desc(), ChatSession.id.desc())
        .offset(offset)
        .limit(limit)
    )
    records = result.scalars().all()
    return [SessionResponse.model_validate(item) for item in records]


@router.post(
    "",
    response_model=SessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create chat session",
    description="Creates a chat session owned by the authenticated user.",
)
async def create_session(
    payload: SessionCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> SessionResponse:
    if workspace_id:
        await require_workspace_member(session, workspace_id, current_user.id)
    await validate_session_bins(
        session,
        user_id=current_user.id,
        bin_ids=payload.initial_bin_ids + payload.last_active_bin_ids,
        workspace_id=workspace_id,
    )
    session_record = ChatSession(
        workspace_id=workspace_id,
        user_id=current_user.id,
        title=payload.title,
        initial_bin_ids=payload.initial_bin_ids,
        last_active_bin_ids=payload.last_active_bin_ids,
    )
    session.add(session_record)
    await session.commit()
    await session.refresh(session_record)
    return SessionResponse.model_validate(session_record)


@router.get(
    "/{session_id}",
    response_model=SessionResponse,
    summary="Get chat session",
    description="Returns a chat session owned by the authenticated user.",
)
async def get_session(
    session_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> SessionResponse:
    session_record = await require_session_owner(session, session_id=session_id, owner_user_id=current_user.id)
    return SessionResponse.model_validate(session_record)


@router.delete(
    "/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete chat session",
    description="Deletes a chat session owned by the authenticated user.",
)
async def delete_session(
    session_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> None:
    session_record = await require_session_owner(session, session_id=session_id, owner_user_id=current_user.id)
    await session.delete(session_record)
    await session.commit()


@router.patch(
    "/{session_id}/bins",
    response_model=SessionResponse,
    summary="Update active session bins",
    description="Updates `last_active_bin_ids` for an owned session. Changes apply from the next message.",
)
async def update_session_bins(
    session_id: UUID,
    payload: SessionBinsUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> SessionResponse:
    session_record = await require_session_owner(session, session_id=session_id, owner_user_id=current_user.id)
    await validate_session_bins(
        session, user_id=current_user.id, bin_ids=payload.bin_ids, workspace_id=session_record.workspace_id
    )
    session_record.last_active_bin_ids = payload.bin_ids
    session.add(session_record)
    await session.commit()
    await session.refresh(session_record)
    return SessionResponse.model_validate(session_record)
