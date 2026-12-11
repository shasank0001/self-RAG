from __future__ import annotations

import re
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthContext, get_auth_context
from app.auth.local import hash_password, issue_local_access_token, verify_password_or_dummy
from app.core.config import get_settings
from app.core.errors import AppError, BadRequestError, ForbiddenError, UnauthorizedError
from app.db.session import get_db_session
from app.models.user import User

router = APIRouter(prefix="/auth", tags=["auth"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AuthConfigResponse(BaseModel):
    provider: str
    registration_enabled: bool


class AuthMeResponse(BaseModel):
    user_id: UUID
    clerk_user_id: str
    email: str | None
    subject: str
    auth_provider: str = "clerk"


class LocalAuthCredentials(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not _EMAIL_RE.match(cleaned):
            raise ValueError("Invalid email address")
        return cleaned


class LocalLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not _EMAIL_RE.match(cleaned):
            raise ValueError("Invalid email address")
        return cleaned


class LocalAuthTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: AuthMeResponse


def _require_local_auth_enabled() -> None:
    if get_settings().resolved_auth_provider != "local":
        raise ForbiddenError(
            code="local_auth_disabled",
            message="Local email/password authentication is disabled for the active AUTH_PROVIDER.",
        )


@router.get(
    "/config",
    response_model=AuthConfigResponse,
    summary="Get active authentication configuration",
    description="Returns the active authentication provider so clients can render the appropriate sign-in UI.",
)
async def auth_config() -> AuthConfigResponse:
    provider = get_settings().resolved_auth_provider
    return AuthConfigResponse(
        provider=provider,
        registration_enabled=provider == "local",
    )


@router.post(
    "/register",
    response_model=LocalAuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a local user account",
    description="Creates a new local user with a scrypt-hashed password and returns a signed bearer JWT.",
)
async def auth_register(
    payload: LocalAuthCredentials,
    session: AsyncSession = Depends(get_db_session),
) -> LocalAuthTokenResponse:
    _require_local_auth_enabled()

    existing_result = await session.execute(
        select(User).where(
            func.lower(User.email) == payload.email,
            User.auth_provider == "local",
        )
    )
    if existing_result.scalar_one_or_none() is not None:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="email_already_exists",
            message="An account with this email already exists.",
        )

    user_id = uuid4()
    subject = f"local:{user_id}"
    user = User(
        id=user_id,
        clerk_user_id=subject,
        email=payload.email,
        auth_provider="local",
        password_hash=hash_password(payload.password),
        is_active=True,
    )
    try:
        async with session.begin_nested():
            session.add(user)
            await session.flush()
    except IntegrityError as exc:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="email_already_exists",
            message="An account with this email already exists.",
        ) from exc

    await session.commit()
    token, expires_in = issue_local_access_token(user)
    return LocalAuthTokenResponse(
        access_token=token,
        expires_in=expires_in,
        user=AuthMeResponse(
            user_id=user.id,
            clerk_user_id=user.clerk_user_id,
            email=user.email,
            subject=user.clerk_user_id,
            auth_provider=user.auth_provider,
        ),
    )


@router.post(
    "/login",
    response_model=LocalAuthTokenResponse,
    summary="Sign in with a local user account",
    description="Verifies email and password and returns a signed bearer JWT.",
)
async def auth_login(
    payload: LocalLoginRequest,
    session: AsyncSession = Depends(get_db_session),
) -> LocalAuthTokenResponse:
    _require_local_auth_enabled()

    if not payload.password:
        raise BadRequestError(code="invalid_credentials", message="Email and password are required.")

    result = await session.execute(
        select(User).where(
            func.lower(User.email) == payload.email,
            User.auth_provider == "local",
        )
    )
    user = result.scalar_one_or_none()

    password_valid = verify_password_or_dummy(payload.password, user.password_hash if user is not None else None)
    if user is None or not password_valid:
        raise UnauthorizedError(code="invalid_credentials", message="Invalid email or password.")

    if not user.is_active or user.deleted_at is not None:
        raise UnauthorizedError(code="user_inactive", message="User account is inactive or deleted.")

    token, expires_in = issue_local_access_token(user)
    return LocalAuthTokenResponse(
        access_token=token,
        expires_in=expires_in,
        user=AuthMeResponse(
            user_id=user.id,
            clerk_user_id=user.clerk_user_id,
            email=user.email,
            subject=user.clerk_user_id,
            auth_provider=user.auth_provider,
        ),
    )


@router.get(
    "/me",
    response_model=AuthMeResponse,
    summary="Get authenticated principal",
    description="Returns the authenticated subject and mapped local user.",
)
async def auth_me(context: AuthContext = Depends(get_auth_context)) -> AuthMeResponse:
    return AuthMeResponse(
        user_id=context.user.id,
        clerk_user_id=context.user.clerk_user_id,
        email=context.user.email,
        subject=context.claims.sub,
        auth_provider=getattr(context.user, "auth_provider", "clerk") or "clerk",
    )
