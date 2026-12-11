from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.v1.routes.auth as auth_routes
import app.auth.dependencies as auth_dependencies
import app.auth.local as local_auth
import app.auth.oidc as oidc_auth
import app.services.workspaces as workspaces_service
from app.auth.local import hash_password, issue_local_access_token, verify_local_token, verify_password
from app.auth.principal import resolve_principal_from_bearer
from app.core.config import Settings
from app.core.errors import UnauthorizedError
from app.core.pipeline_config import load_pipeline_config
from app.db.session import get_db_session
from app.main import create_app
from app.models.user import User
from app.router.embedding_router import EmbeddingRouter
from app.router.llm_router import LLMRouter
from app.services.ingestion.embeddings import OllamaEmbeddingProvider, OpenAIEmbeddingProvider, build_embedding_provider
from app.services.memory_service import compute_memory_embedding


class _ScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        if self._value is None:
            raise RuntimeError("No row found")
        return self._value


class _NestedTx:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _InMemoryAuthSession:
    def __init__(self) -> None:
        self.users_by_subject: dict[str, User] = {}
        self.users_by_email: dict[str, User] = {}
        self.bins: list[Any] = []
        self.dirty = False

    def begin_nested(self) -> _NestedTx:
        return _NestedTx()

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if isinstance(obj, User):
            self.users_by_subject[obj.clerk_user_id] = obj
            if obj.email:
                self.users_by_email[obj.email.lower()] = obj
        else:
            self.bins.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def refresh(self, _obj: Any) -> None:
        return None

    async def execute(self, statement: Any) -> _ScalarResult:
        criteria = getattr(statement, "_where_criteria", ())
        for criterion in criteria:
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            right_val = getattr(right, "value", None)
            if getattr(left, "name", None) == "clerk_user_id" and isinstance(right_val, str):
                return _ScalarResult(self.users_by_subject.get(right_val))
            # func.lower(User.email) == normalized_email
            if getattr(left, "name", None) == "lower" and isinstance(right_val, str):
                return _ScalarResult(self.users_by_email.get(right_val.lower()))
        return _ScalarResult(None)

    async def scalar(self, statement: Any) -> Any:
        result = await self.execute(statement)
        return result.scalar_one_or_none()


def _make_local_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "APP_ENV": "test",
        "API_BASE_URL": "http://localhost:8000",
        "AUTH_PROVIDER": "local",
        "LOCAL_AUTH_JWT_SECRET": "test-local-jwt-secret-with-plenty-of-entropy-123456",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def _patch_settings(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(auth_routes, "get_settings", lambda: settings)
    monkeypatch.setattr(auth_dependencies, "get_settings", lambda: settings)
    monkeypatch.setattr(local_auth, "get_settings", lambda: settings)
    monkeypatch.setattr("app.services.user_sync.get_settings", lambda: settings)


def _make_client(session: _InMemoryAuthSession) -> TestClient:
    app = create_app()

    async def override_db():
        yield session

    app.dependency_overrides[get_db_session] = override_db
    return TestClient(app)


def test_password_hashing_uses_scrypt_and_verifies_securely() -> None:
    hashed = hash_password("correct-horse-battery-staple")
    assert hashed.startswith("scrypt$")
    assert "correct-horse-battery-staple" not in hashed
    assert verify_password("correct-horse-battery-staple", hashed) is True
    assert verify_password("wrong-password", hashed) is False
    assert verify_password("anything", "malformed-hash") is False


def test_local_jwt_secret_fails_closed_outside_local_dev() -> None:
    prod_settings = Settings(
        _env_file=None,
        APP_ENV="production",
        API_BASE_URL="https://atlas.example.com",
        AUTH_PROVIDER="local",
        LOCAL_AUTH_JWT_SECRET="",
    )
    user = User(id=uuid4(), clerk_user_id="local:u1", email="alice@example.com", auth_provider="local", is_active=True)

    with pytest.raises(UnauthorizedError) as exc_info:
        issue_local_access_token(user, settings=prod_settings)
    assert exc_info.value.code == "auth_config_error"

    with pytest.raises(UnauthorizedError) as exc_info2:
        verify_local_token("some.jwt.token", settings=prod_settings)
    assert exc_info2.value.code == "auth_config_error"


def test_local_auth_register_login_me_and_protected_bin_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_local_settings()
    _patch_settings(monkeypatch, settings)
    session = _InMemoryAuthSession()

    with _make_client(session) as client:
        cfg_resp = client.get("/api/v1/auth/config")
        assert cfg_resp.status_code == 200
        assert cfg_resp.json() == {"provider": "local", "registration_enabled": True}

        reg_resp = client.post(
            "/api/v1/auth/register",
            json={"email": "Alice@Example.com", "password": "strong-password-123"},
        )
        assert reg_resp.status_code == 201
        reg_body = reg_resp.json()
        assert reg_body["token_type"] == "bearer"
        assert reg_body["access_token"]
        assert reg_body["user"]["email"] == "alice@example.com"
        assert reg_body["user"]["subject"].startswith("local:")
        assert reg_body["user"]["auth_provider"] == "local"

        # Duplicate email (case-insensitive) is rejected with 409.
        dup_resp = client.post(
            "/api/v1/auth/register",
            json={"email": "alice@example.com", "password": "another-password-456"},
        )
        assert dup_resp.status_code == 409
        assert dup_resp.json()["error"]["code"] == "email_already_exists"

        # Invalid password fails with 401.
        bad_login = client.post(
            "/api/v1/auth/login",
            json={"email": "alice@example.com", "password": "wrong-password"},
        )
        assert bad_login.status_code == 401
        assert bad_login.json()["error"]["code"] == "invalid_credentials"

        # Valid login issues fresh token.
        login_resp = client.post(
            "/api/v1/auth/login",
            json={"email": "ALICE@example.com", "password": "strong-password-123"},
        )
        assert login_resp.status_code == 200
        token = login_resp.json()["access_token"]

        # Token authenticates /api/v1/auth/me.
        me_resp = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me_resp.status_code == 200
        assert me_resp.json()["email"] == "alice@example.com"
        assert me_resp.json()["user_id"] == reg_body["user"]["user_id"]

        # Tampered token is rejected.
        bad_me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}tampered"})
        assert bad_me.status_code == 401
        assert bad_me.json()["error"]["code"] == "invalid_token"

        # Token authenticates protected /api/v1/bins creation.
        bin_resp = client.post(
            "/api/v1/bins",
            headers={"Authorization": f"Bearer {token}"},
            json={"title": "Local Auth Bin", "description": "Works without Clerk"},
        )
        assert bin_resp.status_code == 201
        assert bin_resp.json()["user_id"] == reg_body["user"]["user_id"]


@pytest.mark.asyncio
async def test_local_jwt_resolves_principal_for_mcp_and_a2a(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_local_settings()
    _patch_settings(monkeypatch, settings)
    session = _InMemoryAuthSession()

    uid = uuid4()
    user = User(
        id=uid,
        clerk_user_id=f"local:{uid}",
        email="mcp@example.com",
        auth_provider="local",
        password_hash=hash_password("password-12345"),
        is_active=True,
    )
    session.add(user)
    token, _ = issue_local_access_token(user, settings=settings)

    principal = await resolve_principal_from_bearer(session, raw_token=token)  # type: ignore[arg-type]
    assert principal.kind == "user"
    assert principal.user_id == uid
    assert principal.has_scope("read")


def test_local_auth_endpoints_disabled_when_clerk_active(monkeypatch: pytest.MonkeyPatch) -> None:
    clerk_settings = Settings(
        _env_file=None,
        AUTH_PROVIDER="clerk",
        CLERK_ISSUER="https://example.clerk.accounts.dev",
    )
    _patch_settings(monkeypatch, clerk_settings)
    session = _InMemoryAuthSession()

    with _make_client(session) as client:
        cfg_resp = client.get("/api/v1/auth/config")
        assert cfg_resp.status_code == 200
        assert cfg_resp.json() == {"provider": "clerk", "registration_enabled": False}

        reg_resp = client.post(
            "/api/v1/auth/register",
            json={"email": "blocked@example.com", "password": "strong-password-123"},
        )
        assert reg_resp.status_code == 403
        assert reg_resp.json()["error"]["code"] == "local_auth_disabled"


def test_oidc_verifier_validates_jwks_without_clerk(monkeypatch: pytest.MonkeyPatch) -> None:
    verifier = oidc_auth.OIDCTokenVerifier()
    captured: dict[str, Any] = {}

    class FakePyJWKClient:
        def __init__(self, url: str) -> None:
            captured["jwks_url"] = url

        def get_signing_key_from_jwt(self, _token: str) -> SimpleNamespace:
            return SimpleNamespace(key="oidc-public-key")

    oidc_settings = Settings(
        _env_file=None,
        AUTH_PROVIDER="oidc",
        OIDC_ISSUER="https://idp.example.com/realms/atlas",
        OIDC_JWKS_URL="https://idp.example.com/realms/atlas/protocol/openid-connect/certs",
        OIDC_AUDIENCE="self-rag-atlas",
    )
    monkeypatch.setattr(oidc_auth, "get_settings", lambda: oidc_settings)
    monkeypatch.setattr(oidc_auth.jwt, "PyJWKClient", FakePyJWKClient)

    def fake_decode(_token: str, key: str, **kwargs: Any) -> dict[str, Any]:
        captured["key"] = key
        captured["issuer"] = kwargs.get("issuer")
        captured["audience"] = kwargs.get("audience")
        return {"sub": "oidc-sub-42", "email": "oidc-user@example.com"}

    monkeypatch.setattr(oidc_auth.jwt, "decode", fake_decode)

    claims = verifier.verify_oidc_token("oidc-jwt-token")
    assert claims.sub == "oidc-sub-42"
    assert claims.email == "oidc-user@example.com"
    assert captured == {
        "jwks_url": "https://idp.example.com/realms/atlas/protocol/openid-connect/certs",
        "key": "oidc-public-key",
        "issuer": "https://idp.example.com/realms/atlas",
        "audience": "self-rag-atlas",
    }


@pytest.mark.asyncio
async def test_workspace_verified_emails_uses_local_db_record_without_clerk_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_http(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("Clerk API must not be called when AUTH_PROVIDER != clerk")

    monkeypatch.setattr(workspaces_service.httpx, "AsyncClient", _fail_http)

    for provider in ("local", "oidc"):
        settings = Settings(_env_file=None, AUTH_PROVIDER=provider, CLERK_SECRET_KEY="")
        monkeypatch.setattr(workspaces_service, "get_settings", lambda s=settings: s)
        user = User(id=uuid4(), clerk_user_id="local:u1", email="  Invite.User@Example.COM ", auth_provider=provider)
        assert await workspaces_service.verified_emails(user) == {"invite.user@example.com"}

        no_email_user = User(id=uuid4(), clerk_user_id="local:u2", email=None, auth_provider=provider)
        assert await workspaces_service.verified_emails(no_email_user) == set()


@pytest.mark.asyncio
async def test_zero_yaml_provider_and_embedding_env_alignment(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) OpenAI-only key auto-detects openai for both LLM and embeddings.
    openai_only = Settings(
        _env_file=None,
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="sk-test-openai-only",
        EMBEDDING_DIMENSIONS="",
    )
    cfg = load_pipeline_config(openai_only)
    assert cfg.llm.fallback_chain == ["openai"]
    assert all(node.provider == "openai" and node.model == "gpt-4o-mini" for node in cfg.llm.nodes.values())
    assert cfg.embedding.active_provider == "openai"
    assert cfg.embedding.active_model == "text-embedding-3-small"
    assert cfg.embedding.dimensions == 1536

    emb_provider = build_embedding_provider(openai_only)
    assert isinstance(emb_provider, OpenAIEmbeddingProvider)
    assert emb_provider.provider_name == "openai"
    assert emb_provider.model_name == "text-embedding-3-small"

    llm_router = LLMRouter(settings=openai_only)
    assert llm_router._resolve_node_config("answer_generator").provider == "openai"
    emb_router = EmbeddingRouter(settings=openai_only)
    assert emb_router.resolve([]).provider == "openai"

    # Memory embedding service aligns with explicit settings too.
    captured_mem: dict[str, Any] = {}

    class _FakeEmb:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            captured_mem["texts"] = texts
            return [[0.5, 0.5]]

    def _capture_builder(*, provider_name: str, model_name: str, dimensions: int, settings: Settings) -> _FakeEmb:
        captured_mem["provider"] = provider_name
        captured_mem["model"] = model_name
        captured_mem["dimensions"] = dimensions
        return _FakeEmb()

    with monkeypatch.context() as m:
        m.setattr("app.services.ingestion.embeddings.build_embedding_provider_from_values", _capture_builder)
        vec = await compute_memory_embedding("Remember we use FastAPI", settings=openai_only)
    assert vec == [0.5, 0.5]
    assert captured_mem["provider"] == "openai"
    assert captured_mem["model"] == "text-embedding-3-small"
    assert captured_mem["dimensions"] == 1536

    # 2) Explicit Ollama env overrides align across pipeline & embedding builder.
    ollama_explicit = Settings(
        _env_file=None,
        LLM_PROVIDER="ollama",
        LLM_MODEL="qwen2.5:7b",
        EMBEDDING_PROVIDER="ollama",
        EMBEDDING_MODEL="nomic-embed-text",
        EMBEDDING_DIMENSIONS=768,
        OLLAMA_BASE_URL="http://ollama:11434",
    )
    ollama_cfg = load_pipeline_config(ollama_explicit)
    assert ollama_cfg.llm.fallback_chain == ["ollama"]
    assert all(node.provider == "ollama" and node.model == "qwen2.5:7b" for node in ollama_cfg.llm.nodes.values())
    assert ollama_cfg.embedding.active_provider == "ollama"
    assert ollama_cfg.embedding.active_model == "nomic-embed-text"
    assert ollama_cfg.embedding.dimensions == 768

    ollama_emb = build_embedding_provider(ollama_explicit)
    assert isinstance(ollama_emb, OllamaEmbeddingProvider)
    assert ollama_emb.model_name == "nomic-embed-text"
    assert ollama_emb.dimensions == 768

    # 3) Custom OLLAMA_BASE_URL with no API keys auto-detects ollama.
    ollama_auto = Settings(
        _env_file=None,
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        CEREBRAS_API_KEY="",
        OLLAMA_BASE_URL="http://ollama:11434",
    )
    ollama_auto_cfg = load_pipeline_config(ollama_auto)
    assert ollama_auto_cfg.llm.fallback_chain == ["ollama"]
    assert ollama_auto_cfg.embedding.active_provider == "ollama"
    assert ollama_auto_cfg.embedding.active_model == "nomic-embed-text"
    assert ollama_auto_cfg.embedding.dimensions == 768
