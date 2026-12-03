from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.a2a.client import delegate_to_a2a_peer, discover_agent_card, validate_a2a_url
from app.auth.dependencies import get_current_user
from app.core.config import get_settings
from app.core.crypto import CredentialCipherError, build_key_hint, decrypt_secret_payload, encrypt_secret_payload
from app.core.errors import AppError, BadRequestError, ForbiddenError, NotFoundError
from app.db.session import get_db_session
from app.models.a2a import A2APeer
from app.models.user import User
from app.services.authorization import require_workspace_member
from app.services.workspaces import audit

router = APIRouter(prefix="/a2a/peers", tags=["a2a-peers"])

PeerName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class A2APeerCreateRequest(BaseModel):
    name: PeerName | None = None
    agent_card_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=1024)]
    auth_header: str | None = Field(default=None, max_length=2048)
    enabled: bool = True
    require_approval: bool = True
    discover: bool = True


class A2APeerUpdateRequest(BaseModel):
    name: PeerName | None = None
    agent_card_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=1024)] | None = None
    auth_header: str | None = Field(default=None, max_length=2048)
    enabled: bool | None = None
    require_approval: bool | None = None
    refresh_card: bool = False


class A2APeerResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID | None = None
    name: str
    agent_card_url: str
    endpoint_url: str | None = None
    has_auth_header: bool = False
    key_hint: str | None = None
    enabled: bool
    require_approval: bool
    capabilities: dict[str, Any] = Field(default_factory=dict)
    skills: list[dict[str, Any]] = Field(default_factory=list)
    can_manage: bool = False
    last_discovered_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class A2ADelegateRequest(BaseModel):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    approved: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class A2ADelegateResponse(BaseModel):
    peer_id: UUID
    peer_name: str
    task_id: str
    state: str
    text: str
    data: list[dict[str, Any]] = Field(default_factory=list)


def _serialize_peer(peer: A2APeer, *, can_manage: bool = False) -> A2APeerResponse:
    return A2APeerResponse(
        id=peer.id,
        workspace_id=peer.workspace_id,
        name=peer.name,
        agent_card_url=peer.agent_card_url,
        endpoint_url=peer.endpoint_url,
        has_auth_header=bool(peer.encrypted_auth_header),
        key_hint=peer.key_hint,
        enabled=peer.enabled,
        require_approval=peer.require_approval,
        capabilities=dict(peer.capabilities_json or {}),
        skills=list(peer.skills_json or []),
        can_manage=can_manage,
        last_discovered_at=peer.last_discovered_at,
        created_at=peer.created_at,
        updated_at=peer.updated_at,
    )


def _decrypt_auth_header_safe(encrypted_auth_header: str | None) -> str | None:
    if not encrypted_auth_header:
        return None
    try:
        payload = decrypt_secret_payload(encrypted_auth_header, settings=get_settings())
    except CredentialCipherError as exc:
        raise BadRequestError(
            code="credential_decrypt_failed",
            message="Stored A2A auth header could not be decrypted; please re-save it.",
        ) from exc
    return str(payload.get("authorization") or "") or None


async def _load_peer_for_user(
    session: AsyncSession,
    *,
    peer_id: UUID,
    user: User,
    workspace_id: UUID | None,
    write: bool = False,
) -> A2APeer:
    is_ws_admin = False
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, user.id)
        is_ws_admin = member.role in {"owner", "admin"}
        if write and member.role == "viewer":
            raise ForbiddenError(message="Workspace viewers cannot manage A2A peers.")

    peer = await session.scalar(select(A2APeer).where(A2APeer.id == peer_id))
    if peer is None or peer.workspace_id != workspace_id:
        raise NotFoundError(message="A2A peer not found")
    if workspace_id is None and peer.created_by != user.id:
        raise NotFoundError(message="A2A peer not found")
    if write and workspace_id is not None and peer.created_by != user.id and not is_ws_admin:
        raise ForbiddenError(message="Only the peer creator or a workspace admin can modify this peer.")
    return peer


@router.get("", response_model=list[A2APeerResponse])
async def list_a2a_peers(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> list[A2APeerResponse]:
    is_ws_admin = False
    is_viewer = False
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        is_ws_admin = member.role in {"owner", "admin"}
        is_viewer = member.role == "viewer"
        stmt = select(A2APeer).where(A2APeer.workspace_id == workspace_id)
    else:
        stmt = select(A2APeer).where(
            A2APeer.workspace_id.is_(None),
            A2APeer.created_by == current_user.id,
        )
    peers = list(await session.scalars(stmt.order_by(A2APeer.created_at.desc())))
    return [
        _serialize_peer(
            peer,
            can_manage=(not is_viewer) and (workspace_id is None or is_ws_admin or peer.created_by == current_user.id),
        )
        for peer in peers
    ]


@router.post("", response_model=A2APeerResponse, status_code=status.HTTP_201_CREATED)
async def create_a2a_peer(
    payload: A2APeerCreateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> A2APeerResponse:
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        if member.role == "viewer":
            raise ForbiddenError(message="Workspace viewers cannot register A2A peers.")

    settings = get_settings()
    validated_card_url = await validate_a2a_url(payload.agent_card_url, settings=settings, resolve_dns=False)
    clean_auth = payload.auth_header.strip() if payload.auth_header and payload.auth_header.strip() else None

    endpoint_url: str | None = None
    capabilities: dict[str, Any] = {}
    skills: list[dict[str, Any]] = []
    discovered_at: datetime | None = None
    resolved_name = payload.name

    if payload.discover:
        card = await discover_agent_card(validated_card_url, auth_header=clean_auth, settings=settings)
        endpoint_url = card.endpoint_url
        capabilities = card.capabilities
        skills = card.skills
        discovered_at = datetime.now(UTC)
        resolved_name = resolved_name or card.name

    if not resolved_name:
        raise BadRequestError(code="invalid_a2a_peer", message="Peer name is required when discovery is skipped.")

    encrypted_auth: str | None = None
    key_hint: str | None = None
    if clean_auth:
        try:
            encrypted_auth = encrypt_secret_payload({"authorization": clean_auth}, settings=settings)
        except CredentialCipherError as exc:
            raise BadRequestError(code="encryption_unavailable", message=str(exc)) from exc
        key_hint = build_key_hint({"token": clean_auth})

    peer = A2APeer(
        workspace_id=workspace_id,
        created_by=current_user.id,
        name=resolved_name,
        agent_card_url=validated_card_url,
        endpoint_url=endpoint_url,
        encrypted_auth_header=encrypted_auth,
        key_hint=key_hint,
        enabled=payload.enabled,
        require_approval=payload.require_approval,
        capabilities_json=capabilities,
        skills_json=skills,
        last_discovered_at=discovered_at,
    )
    session.add(peer)
    await session.flush()

    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "a2a_peer.created",
            "a2a_peer",
            peer.id,
            name=peer.name,
            require_approval=peer.require_approval,
        )
    await session.commit()
    return _serialize_peer(peer, can_manage=True)


@router.patch("/{peer_id}", response_model=A2APeerResponse)
async def update_a2a_peer(
    peer_id: UUID,
    payload: A2APeerUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> A2APeerResponse:
    peer = await _load_peer_for_user(
        session,
        peer_id=peer_id,
        user=current_user,
        workspace_id=workspace_id,
        write=True,
    )
    settings = get_settings()

    if payload.name is not None:
        peer.name = payload.name
    if payload.agent_card_url is not None:
        new_url = await validate_a2a_url(payload.agent_card_url, settings=settings, resolve_dns=False)
        if new_url != peer.agent_card_url:
            peer.agent_card_url = new_url
            # Clear cached endpoint/card metadata and prior credentials so secrets are never sent to a swapped URL.
            peer.endpoint_url = None
            peer.capabilities_json = {}
            peer.skills_json = []
            peer.last_discovered_at = None
            if payload.auth_header is None:
                peer.encrypted_auth_header = None
                peer.key_hint = None
    if payload.enabled is not None:
        peer.enabled = payload.enabled
    if payload.require_approval is not None:
        peer.require_approval = payload.require_approval
    if payload.auth_header is not None:
        clean_auth = payload.auth_header.strip()
        if clean_auth:
            try:
                peer.encrypted_auth_header = encrypt_secret_payload({"authorization": clean_auth}, settings=settings)
            except CredentialCipherError as exc:
                raise BadRequestError(code="encryption_unavailable", message=str(exc)) from exc
            peer.key_hint = build_key_hint({"token": clean_auth})
        else:
            peer.encrypted_auth_header = None
            peer.key_hint = None

    if payload.refresh_card:
        auth_val = _decrypt_auth_header_safe(peer.encrypted_auth_header)
        card = await discover_agent_card(peer.agent_card_url, auth_header=auth_val, settings=settings)
        peer.endpoint_url = card.endpoint_url
        peer.capabilities_json = card.capabilities
        peer.skills_json = card.skills
        peer.last_discovered_at = datetime.now(UTC)

    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "a2a_peer.updated",
            "a2a_peer",
            peer.id,
            enabled=peer.enabled,
            require_approval=peer.require_approval,
        )
    await session.commit()
    return _serialize_peer(peer, can_manage=True)


@router.delete("/{peer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_a2a_peer(
    peer_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> Response:
    peer = await _load_peer_for_user(
        session,
        peer_id=peer_id,
        user=current_user,
        workspace_id=workspace_id,
        write=True,
    )
    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "a2a_peer.deleted",
            "a2a_peer",
            peer.id,
            name=peer.name,
        )
    await session.delete(peer)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{peer_id}/delegate", response_model=A2ADelegateResponse)
async def delegate_to_peer_endpoint(
    peer_id: UUID,
    payload: A2ADelegateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> A2ADelegateResponse:
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        if member.role == "viewer":
            raise ForbiddenError(message="Workspace viewers cannot delegate tasks to external A2A peers.")

    peer = await _load_peer_for_user(
        session,
        peer_id=peer_id,
        user=current_user,
        workspace_id=workspace_id,
        write=False,
    )
    if not peer.enabled:
        raise BadRequestError(code="a2a_peer_disabled", message="This external A2A peer is paused.")
    if peer.require_approval and not payload.approved:
        raise AppError(
            status_code=409,
            code="approval_required",
            message=f"Explicit user approval is required before delegating context to '{peer.name}'.",
            details={"peer_id": str(peer.id), "peer_name": peer.name},
        )

    settings = get_settings()
    auth_val = _decrypt_auth_header_safe(peer.encrypted_auth_header)

    endpoint_url = peer.endpoint_url
    if not endpoint_url:
        card = await discover_agent_card(peer.agent_card_url, auth_header=auth_val, settings=settings)
        endpoint_url = card.endpoint_url
        peer.endpoint_url = endpoint_url
        peer.capabilities_json = card.capabilities
        peer.skills_json = card.skills
        peer.last_discovered_at = datetime.now(UTC)

    delegated = await delegate_to_a2a_peer(
        endpoint_url=endpoint_url,
        message=payload.message,
        auth_header=auth_val,
        metadata=payload.metadata,
        settings=settings,
    )

    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "a2a_peer.delegated",
            "a2a_peer",
            peer.id,
            peer_name=peer.name,
            remote_state=delegated["state"],
        )
    await session.commit()

    return A2ADelegateResponse(
        peer_id=peer.id,
        peer_name=peer.name,
        task_id=delegated["task_id"],
        state=delegated["state"],
        text=delegated["text"],
        data=delegated["data"],
    )
