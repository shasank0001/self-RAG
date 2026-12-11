from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.services.authorization import list_accessible_bin_ids, require_session_owner, validate_session_bins
from app.db.session import get_db_session
from app.models.chat_message import ChatMessage, MessageRole, RetrievalMode
from app.models.chat_session import ChatSession
from app.models.user import User

router = APIRouter(prefix="/sessions/{session_id}/messages", tags=["messages"])


class MessageCreateRequest(BaseModel):
    role: MessageRole
    content: str
    bin_ids_used: list[UUID] = Field(default_factory=list, max_length=500)
    retrieval_mode: RetrievalMode | None = None
    citations: dict | list[dict] = Field(default_factory=list)
    provider_metadata: dict = Field(default_factory=dict)
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    user_id: UUID | None = None


class MessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    session_id: UUID
    user_id: UUID
    role: MessageRole
    content: str
    bin_ids_used: list[UUID]
    retrieval_mode: RetrievalMode | None
    citations: dict | list[dict]
    provider_metadata: dict
    prompt_versions: dict[str, str]
    access_changed: bool = False


async def _require_owned_session(session: AsyncSession, session_id: UUID, current_user: User) -> ChatSession:
    return await require_session_owner(session, session_id=session_id, owner_user_id=current_user.id)


@router.get(
    "",
    response_model=list[MessageResponse],
    summary="List chat messages",
    description="Lists messages for an owned chat session.",
)
async def list_messages(
    session_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> list[MessageResponse]:
    chat_session = await _require_owned_session(session, session_id, current_user)

    result = await session.execute(
        select(ChatMessage)
        .where(ChatMessage.session_id == session_id, ChatMessage.user_id == current_user.id)
        .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        .offset(offset)
        .limit(limit)
    )
    messages = list(result.scalars().all())
    workspace_id = getattr(chat_session, "workspace_id", None)
    accessible_bin_ids: set[UUID] = set()
    if workspace_id is not None:
        referenced_bin_ids: set[UUID] = set()
        for item in messages:
            if item.role == MessageRole.ASSISTANT and item.bin_ids_used:
                referenced_bin_ids.update(item.bin_ids_used)
        if referenced_bin_ids:
            accessible_bin_ids = await list_accessible_bin_ids(
                session,
                user_id=current_user.id,
                bin_ids=referenced_bin_ids,
                workspace_id=workspace_id,
            )

    responses = []
    for item in messages:
        response = MessageResponse.model_validate(item)
        if workspace_id is not None and item.role == MessageRole.ASSISTANT:
            used_bins = item.bin_ids_used or []
            if any(bid not in accessible_bin_ids for bid in used_bins):
                response = response.model_copy(
                    update={
                        "content": "This answer is unavailable because source access changed.",
                        "bin_ids_used": [],
                        "citations": [],
                        "provider_metadata": {},
                        "prompt_versions": {},
                        "retrieval_mode": None,
                        "access_changed": True,
                    }
                )
        responses.append(response)
    return responses


@router.post(
    "",
    response_model=MessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create chat message",
    description="Creates a message on an owned chat session.",
)
async def create_message(
    session_id: UUID,
    payload: MessageCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> MessageResponse:
    chat_session = await _require_owned_session(session, session_id, current_user)
    await validate_session_bins(
        session,
        user_id=current_user.id,
        bin_ids=payload.bin_ids_used,
        workspace_id=getattr(chat_session, "workspace_id", None),
    )

    message = ChatMessage(
        session_id=session_id,
        user_id=current_user.id,
        role=payload.role,
        content=payload.content,
        bin_ids_used=payload.bin_ids_used,
        retrieval_mode=payload.retrieval_mode,
        citations=payload.citations,
        provider_metadata=payload.provider_metadata,
        prompt_versions=payload.prompt_versions,
    )
    session.add(message)
    await session.commit()
    await session.refresh(message)
    return MessageResponse.model_validate(message)
