from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.api.v1.routes.connectors import router as connectors_router
from app.auth.dependencies import get_current_user
from app.core.config import Settings
from app.core.crypto import decrypt_secret_payload
from app.core.errors import ForbiddenError, register_error_handlers
from app.db.session import get_db_session
from app.models.connector import Connector, ConnectorCredential
from app.services.connectors.oauth import (
    OAuthStateError,
    create_signed_oauth_state,
    verify_signed_oauth_state,
)


class _FakeOAuthSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    async def scalar(self, _stmt):
        return None

    def add(self, obj) -> None:
        if isinstance(obj, Connector) and obj.id is None:
            obj.id = uuid4()
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if isinstance(obj, Connector) and obj.id is None:
                obj.id = uuid4()

    async def commit(self) -> None:
        return None


def _make_oauth_app(fake_session: _FakeOAuthSession, user_id) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(connectors_router, prefix="/api/v1")

    user = SimpleNamespace(id=user_id, email="dev@example.com")
    app.dependency_overrides[get_current_user] = lambda: user

    async def _db():
        yield fake_session

    app.dependency_overrides[get_db_session] = _db
    return app


def test_signed_oauth_state_roundtrip_tamper_and_expiry() -> None:
    settings = Settings(CONNECTOR_ENCRYPTION_KEY="test-secret-signing-key")
    uid = uuid4()
    bid = uuid4()
    ws_id = uuid4()

    token = create_signed_oauth_state(
        user_id=uid,
        workspace_id=ws_id,
        provider="google",
        bin_id=bid,
        connector_name="Eng Drive",
        now_ts=1_700_000_000,
        ttl_seconds=600,
        settings=settings,
    )

    verified = verify_signed_oauth_state(
        token,
        expected_provider="google",
        now_ts=1_700_000_100,
        settings=settings,
    )
    assert verified["user_id"] == str(uid)
    assert verified["bin_id"] == str(bid)
    assert verified["workspace_id"] == str(ws_id)

    # Tampered signature rejected
    tampered = token[:-4] + "AAAA"
    with pytest.raises(OAuthStateError, match="signature"):
        verify_signed_oauth_state(tampered, expected_provider="google", now_ts=1_700_000_100, settings=settings)

    # Provider mismatch rejected
    with pytest.raises(OAuthStateError, match="provider mismatch"):
        verify_signed_oauth_state(token, expected_provider="notion", now_ts=1_700_000_100, settings=settings)

    # Expired state rejected
    with pytest.raises(OAuthStateError, match="expired"):
        verify_signed_oauth_state(token, expected_provider="google", now_ts=1_700_001_000, settings=settings)

    # Replaying the exact same valid state token a second time is rejected
    with pytest.raises(OAuthStateError, match="already been used"):
        verify_signed_oauth_state(token, expected_provider="google", now_ts=1_700_000_105, settings=settings)


def test_oauth_authorize_rbac_and_google_notion_callbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_session = _FakeOAuthSession()
    user_id = uuid4()
    bin_id = uuid4()
    oauth_settings = Settings(
        CONNECTOR_ENCRYPTION_KEY="test-oauth-key",
        GOOGLE_OAUTH_CLIENT_ID="goog-client-id",
        GOOGLE_OAUTH_CLIENT_SECRET="goog-client-secret",
        NOTION_OAUTH_CLIENT_ID="notion-client-id",
        NOTION_OAUTH_CLIENT_SECRET="notion-client-secret",
        API_BASE_URL="http://localhost:8000",
        FRONTEND_BASE_URL="http://localhost:3000",
    )
    monkeypatch.setattr("app.api.v1.routes.connectors.get_settings", lambda: oauth_settings)

    client = TestClient(_make_oauth_app(fake_session, user_id))

    # 1. Providers endpoint reports both configured
    prov_resp = client.get("/api/v1/connectors/oauth/providers")
    assert prov_resp.status_code == 200
    assert prov_resp.json() == {"google": True, "notion": True}

    # 2. RBAC denial for non-writable bin
    monkeypatch.setattr(
        "app.api.v1.routes.connectors.require_bin_access",
        AsyncMock(side_effect=ForbiddenError(message="Read-only bin")),
    )
    denied = client.post(
        "/api/v1/connectors/oauth/google/authorize",
        json={"bin_id": str(bin_id)},
    )
    assert denied.status_code == 403

    # 3. Authorize Google Drive when bin writable
    target_bin = SimpleNamespace(id=bin_id, workspace_id=None, title="Docs")
    monkeypatch.setattr(
        "app.api.v1.routes.connectors.require_bin_access",
        AsyncMock(return_value=target_bin),
    )
    auth_resp = client.post(
        "/api/v1/connectors/oauth/google/authorize",
        json={"bin_id": str(bin_id), "name": "Drive Docs", "config": {"folder_id": "folder-123"}},
    )
    assert auth_resp.status_code == 200
    auth_body = auth_resp.json()
    assert "accounts.google.com/o/oauth2/v2/auth" in auth_body["authorization_url"]
    assert "goog-client-id" in auth_body["authorization_url"]

    # 4. Callback exchanges Google code, encrypts credentials, redirects to frontend
    def token_handler(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            return httpx.Response(
                200,
                json={"access_token": "ya29.live-google-tok", "refresh_token": "1//refresh-google", "expires_in": 3600},
            )
        if "api.notion.com/v1/oauth/token" in str(request.url):
            return httpx.Response(
                200,
                json={"access_token": "secret_notion_live_tok", "workspace_name": "Acme Wiki", "bot_id": "bot-1"},
            )
        return httpx.Response(404)

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.connectors.oauth.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(token_handler), **kw),
    )

    cb_resp = client.get(
        "/api/v1/connectors/oauth/google/callback",
        params={"code": "auth-code-goog", "state": auth_body["state"]},
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    assert cb_resp.headers["location"] == "http://localhost:3000/settings?tab=sources&oauth=connected&provider=google"

    # Replaying the exact same Google callback redirects cleanly with error reason
    replay_resp = client.get(
        "/api/v1/connectors/oauth/google/callback",
        params={"code": "auth-code-goog", "state": auth_body["state"]},
        follow_redirects=False,
    )
    assert replay_resp.status_code == 302
    assert replay_resp.headers["location"] == "http://localhost:3000/settings?tab=sources&oauth=error&reason=invalid_oauth_state"

    creds = [obj for obj in fake_session.added if isinstance(obj, ConnectorCredential)]
    assert len(creds) == 1
    assert "ya29.live-google-tok" not in creds[0].encrypted_payload
    decrypted_google = decrypt_secret_payload(creds[0].encrypted_payload, settings=oauth_settings)
    assert decrypted_google["access_token"] == "ya29.live-google-tok"
    assert decrypted_google["refresh_token"] == "1//refresh-google"

    # 5. Notion authorize + callback round-trip
    notion_auth = client.post(
        "/api/v1/connectors/oauth/notion/authorize",
        json={"bin_id": str(bin_id), "name": "Notion Wiki"},
    )
    assert notion_auth.status_code == 200
    assert "api.notion.com/v1/oauth/authorize" in notion_auth.json()["authorization_url"]

    notion_cb = client.get(
        "/api/v1/connectors/oauth/notion/callback",
        params={"code": "auth-code-notion", "state": notion_auth.json()["state"]},
        follow_redirects=False,
    )
    assert notion_cb.status_code == 302
    assert notion_cb.headers["location"] == "http://localhost:3000/settings?tab=sources&oauth=connected&provider=notion"
    creds_all = [obj for obj in fake_session.added if isinstance(obj, ConnectorCredential)]
    assert len(creds_all) == 2
    decrypted_notion = decrypt_secret_payload(creds_all[1].encrypted_payload, settings=oauth_settings)
    assert decrypted_notion["token"] == "secret_notion_live_tok"
    assert decrypted_notion["workspace_name"] == "Acme Wiki"
