from __future__ import annotations

import asyncio
import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
import math
from typing import Literal
from uuid import UUID

from fastapi import Depends, Header
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import bearer_scheme, verify_access_token
from app.core.errors import ForbiddenError, TooManyRequestsError, UnauthorizedError
from app.db.session import get_db_session
from app.models.api_key import ApiKey
from app.models.bin import Bin
from app.models.user import User
from app.services.authorization import bin_access_clause, require_bin_access, require_workspace_member
from app.services.user_sync import get_or_create_user_from_claims

API_KEY_PREFIX = "srk_"
ALLOWED_API_KEY_SCOPES: frozenset[str] = frozenset({"read", "write", "a2a:delegate"})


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

        raw_scopes = api_key.scopes
        resolved_scopes = frozenset(raw_scopes) if raw_scopes is not None else frozenset({"read"})
        return Principal(
            kind="api_key",
            user_id=api_key.created_by,
            workspace_id=api_key.workspace_id,
            scopes=resolved_scopes,
            allowed_bin_ids=allowed_bins,
            api_key_id=api_key.id,
            actor_label=f"api_key:{api_key.key_prefix}",
        )

    claims = await asyncio.to_thread(verify_access_token, token)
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
        scopes=frozenset({"read", "write", "a2a:delegate"}),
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


async def resolve_principal_bin_write_access(
    session: AsyncSession,
    principal: Principal,
    *,
    bin_id: UUID,
) -> Bin:
    """Verify principal has 'write' scope, bin allowlist permission, and live write RBAC."""
    if not principal.has_scope("write"):
        raise ForbiddenError(
            code="scope_denied",
            message="Principal lacks 'write' scope for mutating operations",
        )
    if principal.allowed_bin_ids is not None and bin_id not in principal.allowed_bin_ids:
        raise ForbiddenError(message="Requested bin is outside your authorized scope")

    target_bin = await require_bin_access(
        session,
        bin_id=bin_id,
        user_id=principal.user_id,
        write=True,
    )
    if target_bin.workspace_id != principal.workspace_id:
        raise ForbiddenError(message="Requested bin is outside your authorized workspace")
    return target_bin


async def check_and_record_api_key_usage(
    session: AsyncSession,
    principal: Principal,
    *,
    increment_request: bool = True,
    estimated_cost_usd: float | Decimal = 0.0,
    today: date | None = None,
) -> None:
    """Enforce daily per-API-key request & USD cost budgets and persist updated counters.

    Uses a row-level lock (`FOR UPDATE`) and commits immediately so concurrent agent loops
    cannot race past configured caps and locks are never held across downstream LLM calls.
    """
    if principal.kind != "api_key" or principal.api_key_id is None:
        return
    if not hasattr(session, "scalar"):
        return

    api_key = await session.scalar(
        select(ApiKey).where(ApiKey.id == principal.api_key_id).with_for_update()
    )
    if not isinstance(api_key, ApiKey):
        return

    window_date = today or datetime.now(UTC).date()
    if api_key.usage_window_date != window_date:
        api_key.usage_window_date = window_date
        api_key.requests_today = 0
        api_key.cost_usd_today = Decimal("0")

    current_requests = int(api_key.requests_today or 0)
    current_cost = Decimal(str(api_key.cost_usd_today or 0))
    raw_cost = float(estimated_cost_usd)
    if not math.isfinite(raw_cost) or raw_cost < 0.0:
        raw_cost = 0.0
    delta_cost = Decimal(f"{min(raw_cost, 999999.0):.6f}")

    if increment_request:
        if api_key.max_requests_per_day is not None and current_requests >= api_key.max_requests_per_day:
            await session.commit()
            raise TooManyRequestsError(
                code="api_key_budget_exceeded",
                message="Daily request budget exceeded for this API key",
                details={
                    "limit_type": "max_requests_per_day",
                    "limit": api_key.max_requests_per_day,
                    "used": current_requests,
                },
            )
        if api_key.max_cost_usd_per_day is not None and current_cost >= Decimal(str(api_key.max_cost_usd_per_day)):
            await session.commit()
            raise TooManyRequestsError(
                code="api_key_budget_exceeded",
                message="Daily USD cost budget exceeded for this API key",
                details={
                    "limit_type": "max_cost_usd_per_day",
                    "limit": float(api_key.max_cost_usd_per_day),
                    "used": float(current_cost),
                },
            )
        api_key.requests_today = current_requests + 1

    if delta_cost > 0:
        max_numeric_cost = Decimal("999999.999999")
        api_key.cost_usd_today = min(max_numeric_cost, (current_cost + delta_cost).quantize(Decimal("0.000001")))

    await session.commit()
