"""Company membership mutations serialize on the workspace row.

Never derive membership from an email domain or trust an unverified profile email.
"""

from datetime import UTC, datetime
from uuid import UUID
from urllib.parse import quote
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import NotFoundError, UpstreamError
from app.core.http_client import managed_http_client
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceAuditEvent, WorkspaceMember
from app.services.authorization import require_workspace_member


def audit(
    session: AsyncSession,
    workspace_id: UUID,
    actor_id: UUID,
    action: str,
    resource_type: str,
    resource_id: UUID,
    **details: Any,
) -> None:
    session.add(
        WorkspaceAuditEvent(
            workspace_id=workspace_id,
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id),
            details=details,
        )
    )


async def lock_workspace(
    session: AsyncSession, workspace_id: UUID, user_id: UUID, *, admin: bool = True
) -> WorkspaceMember:
    # Authorize both before and after waiting for another mutation's transaction.
    await require_workspace_member(session, workspace_id, user_id, admin=admin)
    found = await session.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    if found is None:
        raise NotFoundError(message="Workspace not found")
    return await require_workspace_member(session, workspace_id, user_id, admin=admin)


async def verified_emails(user: User) -> set[str]:
    settings = get_settings()
    provider = (
        settings.resolved_auth_provider
        if hasattr(settings, "resolved_auth_provider")
        else (getattr(settings, "auth_provider", "clerk") or "clerk").strip().lower()
    )
    if provider != "clerk":
        email = (user.email or "").strip().casefold()
        return {email} if email else set()

    secret = settings.clerk_secret_key
    if not secret:
        raise UpstreamError(message="Invitation acceptance requires Clerk server configuration")
    try:
        async with managed_http_client(httpx.AsyncClient, timeout=10.0) as client:
            response = await client.get(
                f"https://api.clerk.com/v1/users/{quote(user.clerk_user_id, safe='')}",
                headers={"Authorization": f"Bearer {secret}"},
            )
            response.raise_for_status()
            record = response.json()
            return {
                entry["email_address"].strip().casefold()
                for entry in record.get("email_addresses", [])
                if (entry.get("verification") or {}).get("status") == "verified"
            }
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise UpstreamError(message="Could not verify your email. Please try again.") from exc


def utcnow() -> datetime:
    return datetime.now(UTC)
