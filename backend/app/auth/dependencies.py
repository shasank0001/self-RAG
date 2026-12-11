import asyncio
import logging
from dataclasses import dataclass

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.clerk import ClerkClaims, verify_clerk_token as _default_verify_clerk_token
from app.auth.local import verify_local_token
from app.auth.oidc import verify_oidc_token
from app.core.config import get_settings
from app.core.errors import UnauthorizedError
from app.db.session import get_db_session
from app.models.user import User
from app.services.user_sync import get_or_create_user_from_claims

logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False)
verify_clerk_token = _default_verify_clerk_token


def verify_access_token(token: str) -> ClerkClaims:
    # Preserve monkeypatches on verify_clerk_token in existing Clerk unit tests.
    if verify_clerk_token is not _default_verify_clerk_token:
        return verify_clerk_token(token)

    provider = get_settings().resolved_auth_provider
    if provider == "local":
        return verify_local_token(token)
    if provider == "oidc":
        return verify_oidc_token(token)
    return verify_clerk_token(token)


@dataclass
class AuthContext:
    claims: ClerkClaims
    user: User


async def get_current_claims(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> ClerkClaims:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise UnauthorizedError(code="missing_token", message="Authentication token missing")

    token = credentials.credentials
    try:
        return await asyncio.to_thread(verify_access_token, token)
    except UnauthorizedError:
        logger.warning("token verification failed")
        raise


async def get_current_user(
    claims: ClerkClaims = Depends(get_current_claims),
    session: AsyncSession = Depends(get_db_session),
) -> User:
    sync_result = await get_or_create_user_from_claims(session, claims)
    await session.commit()
    return sync_result.user


async def get_auth_context(
    claims: ClerkClaims = Depends(get_current_claims),
    session: AsyncSession = Depends(get_db_session),
) -> AuthContext:
    sync_result = await get_or_create_user_from_claims(session, claims)
    await session.commit()
    return AuthContext(claims=claims, user=sync_result.user)


async def require_operator(user: User = Depends(get_current_user)) -> User:
    from app.core.config import get_settings
    from app.core.errors import ForbiddenError
    allowed = {value.strip() for value in get_settings().operator_clerk_user_ids.split(",") if value.strip()}
    if user.clerk_user_id not in allowed:
        raise ForbiddenError(message="Operator access required")
    return user
