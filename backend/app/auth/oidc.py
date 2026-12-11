from __future__ import annotations

import logging

import httpx
import jwt
from jwt import InvalidTokenError
from jwt.exceptions import PyJWKClientError

from app.auth.clerk import ClerkClaims
from app.core.config import get_settings
from app.core.errors import UnauthorizedError

logger = logging.getLogger(__name__)

_OIDC_ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512"]


class OIDCTokenVerifier:
    def __init__(self) -> None:
        self._jwks_clients: dict[str, jwt.PyJWKClient] = {}
        self._discovered_jwks: dict[str, str] = {}

    def _resolve_jwks_url(self) -> str:
        settings = get_settings()
        if settings.oidc_jwks_url.strip():
            return settings.oidc_jwks_url.strip()

        issuer = settings.oidc_issuer.strip().rstrip("/")
        if not issuer:
            raise UnauthorizedError(code="auth_config_error", message="OIDC verifier misconfigured")

        if issuer in self._discovered_jwks:
            return self._discovered_jwks[issuer]

        discovery_url = f"{issuer}/.well-known/openid-configuration"
        try:
            response = httpx.get(discovery_url, timeout=5.0)
            response.raise_for_status()
            jwks_uri = response.json().get("jwks_uri")
            if isinstance(jwks_uri, str) and jwks_uri.strip():
                self._discovered_jwks[issuer] = jwks_uri.strip()
                return self._discovered_jwks[issuer]
        except (httpx.HTTPError, ValueError, TypeError):
            logger.debug("OIDC discovery failed for %s; falling back to .well-known/jwks.json", issuer)

        fallback = f"{issuer}/.well-known/jwks.json"
        self._discovered_jwks[issuer] = fallback
        return fallback

    def _get_jwks_client(self) -> jwt.PyJWKClient:
        jwks_url = self._resolve_jwks_url()
        if jwks_url not in self._jwks_clients:
            self._jwks_clients[jwks_url] = jwt.PyJWKClient(jwks_url)
        return self._jwks_clients[jwks_url]

    def verify_oidc_token(self, token: str) -> ClerkClaims:
        settings = get_settings()

        if not token:
            raise UnauthorizedError(code="missing_token", message="Authentication token missing")

        issuer = settings.oidc_issuer.strip() or None
        audience = settings.oidc_audience.strip() or None

        try:
            signing_key = self._get_jwks_client().get_signing_key_from_jwt(token).key
            payload = jwt.decode(
                token,
                signing_key,
                algorithms=_OIDC_ALGORITHMS,
                issuer=issuer,
                audience=audience,
                options={"verify_aud": bool(audience), "require": ["sub"]},
            )
        except UnauthorizedError:
            raise
        except PyJWKClientError as exc:
            logger.warning("unable to fetch OIDC jwks during token verification")
            raise UnauthorizedError(code="invalid_token", message="Invalid authentication token") from exc
        except InvalidTokenError as exc:
            raise UnauthorizedError(code="invalid_token", message="Invalid authentication token") from exc

        sub = payload.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            raise UnauthorizedError(code="invalid_token", message="Invalid authentication token")

        email = payload.get("email")
        if not isinstance(email, str) or not email.strip():
            preferred = payload.get("preferred_username")
            email = preferred if isinstance(preferred, str) and "@" in preferred else None

        return ClerkClaims(sub=sub, email=email, raw=dict(payload))


oidc_verifier = OIDCTokenVerifier()


def verify_oidc_token(token: str) -> ClerkClaims:
    return oidc_verifier.verify_oidc_token(token)
