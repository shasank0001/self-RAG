from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
from datetime import UTC, datetime
from urllib.parse import urlparse

import jwt
from jwt import InvalidTokenError

from app.auth.clerk import ClerkClaims
from app.core.config import Settings, get_settings
from app.core.errors import UnauthorizedError
from app.models.user import User

logger = logging.getLogger(__name__)

_LOCAL_ENVS = {"development", "test", "local"}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "testserver", ""}
_DEV_JWT_WARNING_LOGGED = False

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024
LOCAL_JWT_ISSUER = "self-rag-local"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    derived_b64 = base64.urlsafe_b64encode(derived).decode("ascii")
    return f"scrypt$n={_SCRYPT_N},r={_SCRYPT_R},p={_SCRYPT_P}${salt_b64}${derived_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        parts = stored_hash.split("$")
        if len(parts) != 4 or parts[0] != "scrypt":
            return False
        params: dict[str, int] = {}
        for item in parts[1].split(","):
            key, raw_val = item.split("=", 1)
            params[key] = int(raw_val)
        n = params["n"]
        r = params["r"]
        p = params["p"]
        salt = base64.urlsafe_b64decode(parts[2].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[3].encode("ascii"))
        if n <= 1 or r <= 0 or p <= 0 or not salt or not expected:
            return False
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=max(_SCRYPT_MAXMEM, 128 * n * r * 2),
            dklen=len(expected),
        )
        return hmac.compare_digest(candidate, expected)
    except (ValueError, KeyError, TypeError):
        return False


_DUMMY_PASSWORD_HASH = hash_password("dummy-constant-time-password-placeholder")


def verify_password_or_dummy(password: str, stored_hash: str | None) -> bool:
    if not stored_hash:
        verify_password(password, _DUMMY_PASSWORD_HASH)
        return False
    return verify_password(password, stored_hash)


def _is_local_api_base(api_base_url: str) -> bool:
    host = (urlparse(api_base_url or "").hostname or "").strip().lower()
    return host in _LOCAL_HOSTS


def resolve_local_jwt_secret(settings: Settings | None = None) -> str:
    global _DEV_JWT_WARNING_LOGGED
    resolved = settings or get_settings()
    secret = resolved.local_auth_jwt_secret.strip()
    if secret:
        return secret

    if resolved.app_env.lower() in _LOCAL_ENVS and _is_local_api_base(resolved.api_base_url):
        if not _DEV_JWT_WARNING_LOGGED:
            logger.warning(
                "LOCAL_AUTH_JWT_SECRET is unset in %s mode; using deterministic local fallback secret. "
                "Set LOCAL_AUTH_JWT_SECRET before deploying.",
                resolved.app_env,
            )
            _DEV_JWT_WARNING_LOGGED = True
        return hashlib.sha256(f"dev-only-local-jwt:{resolved.app_name}".encode("utf-8")).hexdigest()

    raise UnauthorizedError(
        code="auth_config_error",
        message="LOCAL_AUTH_JWT_SECRET must be configured outside local/development environments.",
    )


def issue_local_access_token(user: User, *, settings: Settings | None = None) -> tuple[str, int]:
    resolved = settings or get_settings()
    secret = resolve_local_jwt_secret(resolved)
    now = int(datetime.now(UTC).timestamp())
    ttl = resolved.local_auth_jwt_ttl_seconds
    payload = {
        "sub": user.clerk_user_id,
        "uid": str(user.id),
        "email": user.email,
        "iss": LOCAL_JWT_ISSUER,
        "iat": now,
        "exp": now + ttl,
    }
    token = jwt.encode(payload, secret, algorithm="HS256")
    return token, ttl


def verify_local_token(token: str, *, settings: Settings | None = None) -> ClerkClaims:
    if not token:
        raise UnauthorizedError(code="missing_token", message="Authentication token missing")

    secret = resolve_local_jwt_secret(settings)
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            issuer=LOCAL_JWT_ISSUER,
            options={"require": ["sub", "exp", "iat"]},
        )
    except InvalidTokenError as exc:
        raise UnauthorizedError(code="invalid_token", message="Invalid authentication token") from exc

    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise UnauthorizedError(code="invalid_token", message="Invalid authentication token")

    email = payload.get("email")
    return ClerkClaims(
        sub=sub,
        email=str(email) if isinstance(email, str) and email.strip() else None,
        raw=dict(payload),
    )
