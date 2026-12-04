from __future__ import annotations

import base64
import hashlib
import json
import logging
from typing import Any
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)
_DEV_KEY_WARNING_LOGGED = False
_LOCAL_ENVS = {"development", "test", "local"}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "testserver", ""}


class CredentialCipherError(RuntimeError):
    """Raised when connector credentials cannot be encrypted or decrypted safely."""


def _normalize_fernet_key(raw_key: str) -> bytes:
    encoded = raw_key.strip().encode("utf-8")
    try:
        Fernet(encoded)
        return encoded
    except (TypeError, ValueError):
        digest = hashlib.sha256(encoded).digest()
        return base64.urlsafe_b64encode(digest)


def _is_local_api_base(api_base_url: str) -> bool:
    host = (urlparse(api_base_url or "").hostname or "").strip().lower()
    return host in _LOCAL_HOSTS


def _resolve_fernet(settings: Settings | None = None, explicit_key: str | None = None) -> Fernet | MultiFernet:
    global _DEV_KEY_WARNING_LOGGED
    resolved = settings or get_settings()
    raw = (explicit_key if explicit_key is not None else resolved.connector_encryption_key).strip()
    if raw:
        keys = [part.strip() for part in raw.split(",") if part.strip()]
        if len(keys) > 1:
            return MultiFernet([Fernet(_normalize_fernet_key(k)) for k in keys])
        return Fernet(_normalize_fernet_key(keys[0]))

    if resolved.app_env.lower() in _LOCAL_ENVS and _is_local_api_base(resolved.api_base_url):
        if not _DEV_KEY_WARNING_LOGGED:
            logger.warning(
                "CONNECTOR_ENCRYPTION_KEY is unset in %s mode; using deterministic local fallback key. "
                "Set CONNECTOR_ENCRYPTION_KEY before deploying.",
                resolved.app_env,
            )
            _DEV_KEY_WARNING_LOGGED = True
        fallback = f"dev-only-local-key:{resolved.app_name}"
        return Fernet(_normalize_fernet_key(fallback))

    raise CredentialCipherError(
        "CONNECTOR_ENCRYPTION_KEY must be configured outside local/development environments."
    )


def encrypt_secret_payload(
    payload: dict[str, Any],
    *,
    settings: Settings | None = None,
    key: str | None = None,
) -> str:
    fernet = _resolve_fernet(settings=settings, explicit_key=key)
    serialized = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return fernet.encrypt(serialized).decode("ascii")


def decrypt_secret_payload(
    token: str,
    *,
    settings: Settings | None = None,
    key: str | None = None,
) -> dict[str, Any]:
    fernet = _resolve_fernet(settings=settings, explicit_key=key)
    try:
        raw = fernet.decrypt(token.encode("ascii"))
    except (InvalidToken, ValueError, UnicodeEncodeError) as exc:
        raise CredentialCipherError("Failed to decrypt connector credentials.") from exc
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise CredentialCipherError("Decrypted connector credentials payload is malformed.")
    return decoded


def build_key_hint(payload: dict[str, Any]) -> str | None:
    """Return a safe non-sensitive masked suffix for UI display, never the raw secret."""
    for field in ("token", "access_token", "api_key", "refresh_token"):
        value = payload.get(field)
        if isinstance(value, str):
            trimmed = value.strip()
            if len(trimmed) >= 4:
                return f"••••{trimmed[-4:]}"
            if trimmed:
                return "••••"
    return None
