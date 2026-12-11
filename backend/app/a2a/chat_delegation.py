from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.a2a.client import delegate_to_a2a_peer, discover_agent_card
from app.core.config import Settings, get_settings
from app.core.crypto import CredentialCipherError, decrypt_secret_payload
from app.core.errors import AppError, BadRequestError, ForbiddenError, NotFoundError
from app.models.a2a import A2APeer
from app.services.authorization import require_workspace_member
from app.services.workspaces import audit

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ChatDelegationOutcome:
    peer_id: UUID
    peer_name: str
    status: str
    text: str
    summary: str
    error_message: str | None = None


def _decrypt_peer_auth(encrypted: str | None, *, settings: Settings) -> str | None:
    if not encrypted:
        return None
    try:
        data = decrypt_secret_payload(encrypted, settings=settings)
    except CredentialCipherError as exc:
        raise BadRequestError(
            code="peer_credential_unreadable",
            message="Stored peer authentication header could not be decrypted. Re-save it in Settings.",
        ) from exc
    token = str(data.get("authorization") or "").strip()
    return token or None


async def load_accessible_peer_for_chat(
    session: AsyncSession,
    *,
    peer_id: UUID,
    user_id: UUID,
    workspace_id: UUID | None,
) -> A2APeer:
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, user_id)
        if member.role == "viewer":
            raise ForbiddenError(message="Workspace viewers cannot invoke outbound A2A peers.")

    peer = await session.scalar(select(A2APeer).where(A2APeer.id == peer_id))
    if peer is None or peer.workspace_id != workspace_id:
        raise NotFoundError(message="A2A peer not found")
    if workspace_id is None and peer.created_by != user_id:
        raise NotFoundError(message="A2A peer not found")
    if not peer.enabled:
        raise BadRequestError(code="peer_disabled", message="This A2A peer is currently disabled.")
    return peer


async def execute_chat_peer_delegation(
    session: AsyncSession,
    *,
    peer: A2APeer,
    user_id: UUID,
    workspace_id: UUID | None,
    prompt: str,
    settings: Settings | None = None,
    source: str = "chat",
    record_audit: bool = True,
) -> ChatDelegationOutcome:
    resolved = settings or get_settings()
    try:
        auth_val = _decrypt_peer_auth(peer.encrypted_auth_header, settings=resolved)
        endpoint = peer.endpoint_url
        if not endpoint:
            card = await discover_agent_card(peer.agent_card_url, auth_header=auth_val, settings=resolved)
            endpoint = card.endpoint_url
            peer.endpoint_url = endpoint
            peer.capabilities_json = card.capabilities
            peer.skills_json = card.skills
            peer.last_discovered_at = datetime.now(UTC)

        result = await delegate_to_a2a_peer(
            endpoint_url=endpoint,
            message=prompt,
            auth_header=auth_val,
            metadata={"workspace_id": str(workspace_id) if workspace_id else None, "source": source},
            settings=resolved,
        )
        if record_audit and workspace_id is not None:
            audit(
                session,
                workspace_id,
                user_id,
                "a2a_peer.delegated",
                "a2a_peer",
                peer.id,
                remote_state=result["state"],
                via=source,
            )
        await session.commit()
        text = str(result.get("text") or "").strip()
        summary = text[:220] + ("…" if len(text) > 220 else "") if text else f"Completed ({result['state']})"
        return ChatDelegationOutcome(
            peer_id=peer.id,
            peer_name=peer.name,
            status="ok",
            text=text,
            summary=summary,
        )
    except AppError as exc:
        return ChatDelegationOutcome(
            peer_id=peer.id,
            peer_name=peer.name,
            status="error",
            text="",
            summary=exc.message,
            error_message=exc.message,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Unexpected error during chat A2A delegation to peer %s", peer.id)
        return ChatDelegationOutcome(
            peer_id=peer.id,
            peer_name=peer.name,
            status="error",
            text="",
            summary="Delegation to external agent failed.",
            error_message="Delegation to external agent failed.",
        )
