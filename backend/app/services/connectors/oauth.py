from __future__ import annotations

from collections import OrderedDict
import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Literal
from urllib.parse import urlencode
from uuid import UUID

import httpx

from app.core.config import Settings, get_settings
from app.core.http_client import managed_http_client
from app.services.connectors.base import ConnectorError

OAuthProviderKey = Literal["google", "notion"]

_OAUTH_STATE_TTL_SECONDS = 600  # 10 minutes
_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_SCOPES = "https://www.googleapis.com/auth/drive.readonly"

_NOTION_AUTH_URL = "https://api.notion.com/v1/oauth/authorize"
_NOTION_TOKEN_URL = "https://api.notion.com/v1/oauth/token"
_MAX_CONSUMED_NONCES = 4096
_CONSUMED_OAUTH_NONCES: OrderedDict[str, int] = OrderedDict()


def _prune_consumed_nonces(now_ts: int) -> None:
    expired = [nonce for nonce, exp in _CONSUMED_OAUTH_NONCES.items() if exp < now_ts]
    for nonce in expired:
        _CONSUMED_OAUTH_NONCES.pop(nonce, None)
    while len(_CONSUMED_OAUTH_NONCES) > _MAX_CONSUMED_NONCES:
        _CONSUMED_OAUTH_NONCES.popitem(last=False)


def reset_consumed_oauth_nonces() -> None:
    """Clear the in-process OAuth nonce replay cache (for tests)."""
    _CONSUMED_OAUTH_NONCES.clear()


class OAuthStateError(ConnectorError):
    """Raised when an OAuth2 state token is missing, tampered, expired, or mismatched."""


def normalize_oauth_provider(raw: str) -> OAuthProviderKey:
    cleaned = (raw or "").strip().lower()
    if cleaned in {"google", "gdrive", "google_drive"}:
        return "google"
    if cleaned == "notion":
        return "notion"
    raise ConnectorError(f"Unsupported OAuth provider: {raw!r}")


def get_oauth_provider_status(settings: Settings | None = None) -> dict[str, bool]:
    resolved = settings or get_settings()
    return {
        "google": bool(resolved.google_oauth_client_id.strip() and resolved.google_oauth_client_secret.strip()),
        "notion": bool(resolved.notion_oauth_client_id.strip() and resolved.notion_oauth_client_secret.strip()),
    }


def _resolve_state_signing_key(settings: Settings) -> bytes:
    secret = (
        settings.connector_encryption_key.strip()
        or settings.local_auth_jwt_secret.strip()
    )
    if secret:
        # Derive a dedicated domain-separated HMAC key
        return hashlib.sha256(f"atlas-oauth-state-v1:{secret}".encode("utf-8")).digest()
    if settings.app_env.strip().lower() in {"development", "dev", "local", "test"}:
        return hashlib.sha256(f"atlas-dev-oauth-state:{settings.app_name}".encode("utf-8")).digest()
    raise OAuthStateError(
        "CONNECTOR_ENCRYPTION_KEY or LOCAL_AUTH_JWT_SECRET must be set to sign OAuth state tokens."
    )


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * ((4 - len(encoded) % 4) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


def create_signed_oauth_state(
    *,
    user_id: UUID,
    workspace_id: UUID | None,
    provider: OAuthProviderKey,
    bin_id: UUID,
    connector_name: str,
    config: dict[str, Any] | None = None,
    sync_schedule: str = "manual",
    ttl_seconds: int = _OAUTH_STATE_TTL_SECONDS,
    now_ts: int | None = None,
    settings: Settings | None = None,
) -> str:
    resolved = settings or get_settings()
    key = _resolve_state_signing_key(resolved)
    issued_at = int(time.time()) if now_ts is None else int(now_ts)
    payload = {
        "user_id": str(user_id),
        "workspace_id": str(workspace_id) if workspace_id is not None else None,
        "provider": provider,
        "bin_id": str(bin_id),
        "name": connector_name[:255],
        "config": config or {},
        "sync_schedule": sync_schedule,
        "nonce": secrets.token_urlsafe(16),
        "iat": issued_at,
        "exp": issued_at + max(30, ttl_seconds),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_signed_oauth_state(
    state: str,
    *,
    expected_provider: OAuthProviderKey,
    now_ts: int | None = None,
    settings: Settings | None = None,
    consume_nonce: bool = True,
) -> dict[str, Any]:
    resolved = settings or get_settings()
    key = _resolve_state_signing_key(resolved)
    raw = (state or "").strip()
    if "." not in raw:
        raise OAuthStateError("Invalid OAuth state format.")

    payload_b64, sig_b64 = raw.split(".", 1)
    expected_sig = _b64url_encode(
        hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig_b64, expected_sig):
        raise OAuthStateError("OAuth state signature verification failed.")

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise OAuthStateError("OAuth state payload is corrupted.") from exc

    if not isinstance(payload, dict):
        raise OAuthStateError("OAuth state payload must be a JSON object.")

    if payload.get("provider") != expected_provider:
        raise OAuthStateError("OAuth state provider mismatch.")

    current = int(time.time()) if now_ts is None else int(now_ts)
    exp = payload.get("exp")
    if not isinstance(exp, int) or current > exp:
        raise OAuthStateError("OAuth state token has expired; please restart authorization.")

    for required_key in ("user_id", "bin_id", "nonce"):
        if not payload.get(required_key):
            raise OAuthStateError(f"OAuth state missing required field: {required_key}")

    if consume_nonce:
        nonce = str(payload["nonce"])
        _prune_consumed_nonces(current)
        if nonce in _CONSUMED_OAUTH_NONCES:
            raise OAuthStateError("OAuth state token has already been used; please restart authorization.")
        _CONSUMED_OAUTH_NONCES[nonce] = exp

    return payload


def oauth_callback_url(provider: OAuthProviderKey, *, settings: Settings | None = None) -> str:
    resolved = settings or get_settings()
    base = (resolved.oauth_redirect_base_url or resolved.api_base_url).strip().rstrip("/")
    return f"{base}/api/v1/connectors/oauth/{provider}/callback"


def build_oauth_authorization_url(
    *,
    provider: OAuthProviderKey,
    state: str,
    settings: Settings | None = None,
) -> str:
    resolved = settings or get_settings()
    status = get_oauth_provider_status(resolved)
    if not status.get(provider):
        raise ConnectorError(
            f"OAuth2 is not configured for {provider}. Set client ID and secret environment variables."
        )
    redirect_uri = oauth_callback_url(provider, settings=resolved)
    if provider == "google":
        params = {
            "client_id": resolved.google_oauth_client_id.strip(),
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": _GOOGLE_SCOPES,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{_GOOGLE_AUTH_URL}?{urlencode(params)}"

    params = {
        "client_id": resolved.notion_oauth_client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "owner": "user",
        "state": state,
    }
    return f"{_NOTION_AUTH_URL}?{urlencode(params)}"


async def exchange_oauth_code(
    *,
    provider: OAuthProviderKey,
    code: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    resolved = settings or get_settings()
    cleaned_code = (code or "").strip()
    if not cleaned_code:
        raise ConnectorError("Missing OAuth authorization code.")

    redirect_uri = oauth_callback_url(provider, settings=resolved)

    async with managed_http_client(httpx.AsyncClient, timeout=15.0) as client:
        if provider == "google":
            client_id = resolved.google_oauth_client_id.strip()
            client_secret = resolved.google_oauth_client_secret.strip()
            if not client_id or not client_secret:
                raise ConnectorError("Google OAuth2 client credentials are not configured.")
            try:
                response = await client.post(
                    _GOOGLE_TOKEN_URL,
                    data={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "code": cleaned_code,
                        "redirect_uri": redirect_uri,
                        "grant_type": "authorization_code",
                    },
                )
            except httpx.RequestError as exc:
                raise ConnectorError(f"Google OAuth token exchange failed: {exc}", retriable=True) from exc

            if response.status_code >= 400:
                raise ConnectorError(
                    f"Google OAuth token exchange returned HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            data = response.json()
            access_token = str(data.get("access_token") or "").strip()
            refresh_token = str(data.get("refresh_token") or "").strip()
            if not access_token and not refresh_token:
                raise ConnectorError("Google OAuth token response missing access_token/refresh_token.")
            result: dict[str, Any] = {}
            if access_token:
                result["access_token"] = access_token
            if refresh_token:
                result["refresh_token"] = refresh_token
            if data.get("expires_in"):
                result["expires_in"] = int(data["expires_in"])
            return result

        # Notion OAuth2 token exchange (HTTP Basic client_id:client_secret)
        client_id = resolved.notion_oauth_client_id.strip()
        client_secret = resolved.notion_oauth_client_secret.strip()
        if not client_id or not client_secret:
            raise ConnectorError("Notion OAuth2 client credentials are not configured.")
        try:
            response = await client.post(
                _NOTION_TOKEN_URL,
                auth=(client_id, client_secret),
                headers={"Notion-Version": "2022-06-28"},
                json={
                    "grant_type": "authorization_code",
                    "code": cleaned_code,
                    "redirect_uri": redirect_uri,
                },
            )
        except httpx.RequestError as exc:
            raise ConnectorError(f"Notion OAuth token exchange failed: {exc}", retriable=True) from exc

        if response.status_code >= 400:
            raise ConnectorError(
                f"Notion OAuth token exchange returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        data = response.json()
        access_token = str(data.get("access_token") or "").strip()
        if not access_token:
            raise ConnectorError("Notion OAuth token response missing access_token.")
        result = {
            "token": access_token,
            "access_token": access_token,
        }
        if data.get("workspace_name"):
            result["workspace_name"] = str(data["workspace_name"])
        if data.get("bot_id"):
            result["bot_id"] = str(data["bot_id"])
        return result
