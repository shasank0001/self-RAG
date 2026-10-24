from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
import pytest

from app.auth.clerk import ClerkClaims
from app.core.errors import UnauthorizedError
from app.models.user import User
from app.services.user_sync import get_or_create_user_from_claims, UserSyncResult


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        if self._value is None:
            raise RuntimeError("no row found")
        return self._value


class _NestedTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _NormalSession:
    def __init__(self, user: User | None) -> None:
        self.user = user
        self.flushed = False

    def begin_nested(self) -> _NestedTransaction:
        return _NestedTransaction()

    async def execute(self, _statement: Any) -> _Result:
        return _Result(self.user)

    def add(self, obj: Any) -> None:
        self.user = obj

    async def flush(self) -> None:
        self.flushed = True


class _IntegritySession:
    def __init__(self, inactive_user: User) -> None:
        self.inactive_user = inactive_user
        self.execute_calls = 0
        self.flush_count = 0

    def begin_nested(self) -> _NestedTransaction:
        return _NestedTransaction()

    async def execute(self, _statement: Any) -> _Result:
        self.execute_calls += 1
        if self.execute_calls == 1:
            return _Result(None)
        return _Result(self.inactive_user)

    def add(self, _obj: Any) -> None:
        return None

    async def flush(self) -> None:
        self.flush_count += 1
        if self.flush_count == 1:
            raise IntegrityError("stmt", "params", Exception("duplicate"))


@pytest.mark.asyncio
async def test_active_user_sync_updates_email_without_reactivating() -> None:
    user = User(id=uuid4(), clerk_user_id="user_active", email="old@example.com", is_active=True)
    session = _NormalSession(user)
    claims = ClerkClaims(sub="user_active", email="new@example.com", raw={"sub": "user_active"})

    result = await get_or_create_user_from_claims(cast(Any, session), claims)

    assert isinstance(result, UserSyncResult)
    assert result.created is False
    assert result.user.email == "new@example.com"
    assert result.user.is_active is True
    assert result.user.deleted_at is None


@pytest.mark.asyncio
async def test_inactive_user_sync_is_refused_normal_path() -> None:
    deleted_at = datetime.now(UTC)
    user = User(
        id=uuid4(),
        clerk_user_id="user_inactive",
        email="inactive@example.com",
        is_active=False,
        deleted_at=deleted_at,
    )
    session = _NormalSession(user)
    claims = ClerkClaims(sub="user_inactive", email="new@example.com", raw={"sub": "user_inactive"})

    with pytest.raises(UnauthorizedError) as exc_info:
        await get_or_create_user_from_claims(cast(Any, session), claims)

    assert exc_info.value.code == "user_inactive"
    assert user.is_active is False
    assert user.deleted_at == deleted_at
    assert user.email == "inactive@example.com"
    assert session.flushed is False


@pytest.mark.asyncio
async def test_inactive_user_sync_is_refused_integrity_path() -> None:
    deleted_at = datetime.now(UTC)
    inactive_user = User(
        id=uuid4(),
        clerk_user_id="user_collision",
        email="inactive@example.com",
        is_active=False,
        deleted_at=deleted_at,
    )
    session = _IntegritySession(inactive_user)
    claims = ClerkClaims(sub="user_collision", email="new@example.com", raw={"sub": "user_collision"})

    with pytest.raises(UnauthorizedError) as exc_info:
        await get_or_create_user_from_claims(cast(Any, session), claims)

    assert exc_info.value.code == "user_inactive"
    assert inactive_user.is_active is False
    assert inactive_user.deleted_at == deleted_at
    assert inactive_user.email == "inactive@example.com"


@pytest.mark.asyncio
async def test_new_user_sync_creates_active_user() -> None:
    session = _NormalSession(None)
    claims = ClerkClaims(sub="user_new", email="new@example.com", raw={"sub": "user_new"})

    result = await get_or_create_user_from_claims(cast(Any, session), claims)

    assert result.created is True
    assert result.user.clerk_user_id == "user_new"
    assert result.user.email == "new@example.com"
    assert result.user.is_active is True
    assert session.flushed is True


@pytest.mark.asyncio
async def test_token_without_email_preserves_webhook_profile() -> None:
    user = User(id=uuid4(), clerk_user_id="profile", email="verified@example.com", is_active=True)
    result = await get_or_create_user_from_claims(cast(Any, _NormalSession(user)), ClerkClaims(sub="profile", email=None, raw={}))
    assert result.user.email == "verified@example.com"
