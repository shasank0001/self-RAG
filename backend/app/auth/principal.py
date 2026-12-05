from __future__ import annotations

import asyncio
import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import Depends, Header
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.clerk import verify_clerk_token
from app.auth.dependencies import bearer_scheme
from app.core.errors import ForbiddenError, UnauthorizedError
from app.db.session import get_db_session
from app.models.api_key import ApiKey
from app.models.bin import Bin
from app.models.user import User
from app.services.authorization import bin_access_clause, require_workspace_member
from app.services.user_sync import get_or_create_user_from_claims

API_KEY_PREFIX = "srk_"


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Generate a new API key and return (plaintext_key, key_prefix, sha256_hash)."""
    token = f"{API_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    prefix = token[:12]
    return token, prefix, hash_api_key(token)


@dataclass(frozen=True, slots=True)
class Principal:
    kind: Literal["user", "api_key"]
    user_id: UUID
    workspace_id: UUID | None
    scopes: frozenset[str]
    allowed_bin_ids: frozenset[UUID] | None = None
    api_key_id: UUID | None = None
    actor_label: str = ""

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


async def resolve_principal_from_bearer(
    session: AsyncSession,
    *,
    raw_token: str,
    workspace_id_header: UUID | None = None,
) -> Principal:
    token = (raw_token or "").strip()
    if not token:
        raise UnauthorizedError(code="missing_token", message="Authentication token missing")

    if token.startswith(API_KEY_PREFIX):
        key_hash = hash_api_key(token)
        api_key = await session.scalar(select(ApiKey).where(ApiKey.key_hash == key_hash))
        if api_key is None or api_key.revoked_at is not None:
            raise UnauthorizedError(code="invalid_api_key", message="API key is invalid or revoked")
        now = datetime.now(UTC)
        if api_key.expires_at is not None and api_key.expires_at <= now:
            raise UnauthorizedError(code="expired_api_key", message="API key has expired")

        creator = await session.scalar(
            select(User).where(
                User.id == api_key.created_by,
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
        )
        if creator is None:
            raise UnauthorizedError(code="inactive_key_owner", message="API key owner is no longer active")

        if api_key.workspace_id is not None:
            await require_workspace_member(session, api_key.workspace_id, api_key.created_by)

        if workspace_id_header is not None and api_key.workspace_id != workspace_id_header:
            raise ForbiddenError(message="API key is not scoped to the requested workspace")

        if api_key.last_used_at is None or (now - api_key.last_used_at).total_seconds() >= 60:
            api_key.last_used_at = now
            await session.commit()

        allowed_bins: frozenset[UUID] | None = None
        if api_key.allowed_bin_ids is not None:
            allowed_bins = frozenset(UUID(str(bid)) for bid in api_key.allowed_bin_ids)

        return Principal(
            kind="api_key",
            user_id=api_key.created_by,
            workspace_id=api_key.workspace_id,
            scopes=frozenset(api_key.scopes or ["read"]),
            allowed_bin_ids=allowed_bins,
            api_key_id=api_key.id,
            actor_label=f"api_key:{api_key.key_prefix}",
        )

    claims = await asyncio.to_thread(verify_clerk_token, token)
    sync_result = await get_or_create_user_from_claims(session, claims)
    if sync_result.created or session.dirty:
        await session.commit()
    user = sync_result.user

    if workspace_id_header is not None:
        await require_workspace_member(session, workspace_id_header, user.id)

    return Principal(
        kind="user",
        user_id=user.id,
        workspace_id=workspace_id_header,
        scopes=frozenset({"read", "write"}),
        allowed_bin_ids=None,
        api_key_id=None,
        actor_label=f"user:{user.id}",
    )


async def get_current_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> Principal:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise UnauthorizedError(code="missing_token", message="Authentication token missing")
    return await resolve_principal_from_bearer(
        session,
        raw_token=credentials.credentials,
        workspace_id_header=workspace_id,
    )


async def resolve_principal_bins(
    session: AsyncSession,
    principal: Principal,
    *,
    requested_bin_ids: list[UUID] | None = None,
) -> list[Bin]:
    if not principal.has_scope("read"):
        raise ForbiddenError(message="Principal lacks read scope")

    workspace_clause = (
        Bin.workspace_id == principal.workspace_id
        if principal.workspace_id is not None
        else Bin.workspace_id.is_(None)
    )
    stmt = select(Bin).where(workspace_clause, bin_access_clause(principal.user_id))
    if principal.allowed_bin_ids is not None:
        if not principal.allowed_bin_ids:
            if requested_bin_ids:
                raise ForbiddenError(message="One or more requested bins are outside your authorized scope")
            return []
        stmt = stmt.where(Bin.id.in_(principal.allowed_bin_ids))
    if requested_bin_ids is not None:
        if not requested_bin_ids:
            return []
        stmt = stmt.where(Bin.id.in_(requested_bin_ids))

    bins = list(await session.scalars(stmt.order_by(Bin.created_at.desc())))
    if requested_bin_ids is not None:
        found_ids = {b.id for b in bins}
        missing = [bid for bid in requested_bin_ids if bid not in found_ids]
        if missing:
            raise ForbiddenError(message="One or more requested bins are outside your authorized scope")
    return bins
