from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api.v1.routes.ai_settings import router as ai_settings_router
from app.auth.dependencies import get_current_user
from app.core.config import Settings
from app.core.errors import register_error_handlers
from app.db.session import get_db_session
from app.models.ai_settings import AIProviderSettings
from app.services.ai_settings import (
    apply_ai_settings_record,
    decrypt_stored_api_keys,
    encrypt_api_keys_dict,
)


class _InMemoryAISettingsSession:
    def __init__(self) -> None:
        self.record: AIProviderSettings | None = None
        self.audits: list[dict[str, object]] = []

    async def scalar(self, _stmt):
        return self.record

    def add(self, obj) -> None:
        if isinstance(obj, AIProviderSettings):
            if obj.id is None:
                obj.id = uuid4()
            self.record = obj
        else:
            self.audits.append({"obj": obj})

    async def flush(self) -> None:
        if self.record is not None and getattr(self.record, "id", None) is None:
            self.record.id = uuid4()

    async def commit(self) -> None:
        return None

    async def refresh(self, obj) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = datetime.now(UTC)


def _make_app(
    *,
    fake_session: _InMemoryAISettingsSession,
    user_id,
) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(ai_settings_router, prefix="/api/v1")

    user = SimpleNamespace(id=user_id, email="admin@example.com")
    app.dependency_overrides[get_current_user] = lambda: user

    async def _db():
        yield fake_session

    app.dependency_overrides[get_db_session] = _db
    return app


def test_ai_settings_encrypt_decrypt_and_runtime_apply() -> None:
    base = Settings(OPENROUTER_API_KEY="", OPENAI_API_KEY="", ANTHROPIC_API_KEY="")
    encrypted = encrypt_api_keys_dict(
        {"anthropic": "sk-ant-secret-999", "cohere": "co-secret-111"},
        settings=base,
    )
    assert encrypted is not None
    assert "sk-ant-secret-999" not in encrypted

    record = AIProviderSettings(
        id=uuid4(),
        user_id=uuid4(),
        workspace_id=None,
        llm_provider="anthropic",
        llm_model="claude-3-5-sonnet-latest",
        llm_base_url="https://proxy.example.com",
        reranker_provider="cohere",
        default_verification_mode="strict",
        retrieval_top_k=12,
        encrypted_api_keys_json=encrypted,
    )
    decrypted = decrypt_stored_api_keys(record, settings=base)
    assert decrypted == {"anthropic": "sk-ant-secret-999", "cohere": "co-secret-111"}

    eff_settings, eff_cfg, has_override = apply_ai_settings_record(record, base_settings=base)
    assert has_override is True
    assert eff_settings.anthropic_api_key == "sk-ant-secret-999"
    assert eff_settings.cohere_api_key == "co-secret-111"
    assert eff_settings.anthropic_base_url == "https://proxy.example.com"
    assert eff_cfg.llm.nodes["answer_generator"].provider == "anthropic"
    assert eff_cfg.llm.nodes["answer_generator"].model == "claude-3-5-sonnet-latest"
    assert eff_cfg.pipeline.default_verification_mode == "strict"
    assert eff_cfg.pipeline.retrieval.top_k_per_namespace == 12
    assert eff_cfg.pipeline.retrieval.reranker_provider == "cohere"


def test_ai_settings_routes_personal_crud_and_secret_masking() -> None:
    fake_session = _InMemoryAISettingsSession()
    user_id = uuid4()
    client = TestClient(_make_app(fake_session=fake_session, user_id=user_id))

    resp = client.get("/api/v1/settings/ai")
    assert resp.status_code == 200
    body = resp.json()
    assert body["scope"] == "personal"
    assert body["can_manage"] is True
    assert body["configured_keys"]["anthropic"] is False

    # Save provider, mode, top_k, and two encrypted keys
    put_resp = client.put(
        "/api/v1/settings/ai",
        json={
            "llm_provider": "gemini",
            "llm_model": "gemini-2.5-flash",
            "reranker_provider": "lexical",
            "default_verification_mode": "strict",
            "retrieval_top_k": 9,
            "api_keys": {
                "gemini": "AIza-super-secret",
                "openai": "sk-openai-secret",
            },
        },
    )
    assert put_resp.status_code == 200
    updated = put_resp.json()
    assert updated["effective_llm_provider"] == "gemini"
    assert updated["effective_llm_model"] == "gemini-2.5-flash"
    assert updated["default_verification_mode"] == "strict"
    assert updated["effective_retrieval_top_k"] == 9
    assert updated["configured_keys"]["gemini"] is True
    assert updated["configured_keys"]["openai"] is True
    # Plaintext secrets must NEVER appear in serialized HTTP responses
    assert "AIza-super-secret" not in put_resp.text
    assert "sk-openai-secret" not in put_resp.text

    # Clear one key via "" while preserving the other omitted key
    clear_resp = client.put(
        "/api/v1/settings/ai",
        json={"api_keys": {"openai": ""}},
    )
    assert clear_resp.status_code == 200
    cleared = clear_resp.json()
    assert cleared["configured_keys"]["openai"] is False
    assert cleared["configured_keys"]["gemini"] is True


def test_ai_settings_workspace_rbac_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_session = _InMemoryAISettingsSession()
    user_id = uuid4()
    ws_id = uuid4()
    client = TestClient(_make_app(fake_session=fake_session, user_id=user_id))

    # Viewer/editor can read, cannot update
    monkeypatch.setattr(
        "app.api.v1.routes.ai_settings.require_workspace_member",
        AsyncMock(return_value=SimpleNamespace(role="editor")),
    )
    get_res = client.get("/api/v1/settings/ai", headers={"X-Workspace-ID": str(ws_id)})
    assert get_res.status_code == 200
    assert get_res.json()["can_manage"] is False

    put_forbidden = client.put(
        "/api/v1/settings/ai",
        headers={"X-Workspace-ID": str(ws_id)},
        json={"default_verification_mode": "fast"},
    )
    assert put_forbidden.status_code == 403

    # Admin can update and audit event is recorded without secrets
    audit_mock = MagicMock()
    monkeypatch.setattr(
        "app.api.v1.routes.ai_settings.require_workspace_member",
        AsyncMock(return_value=SimpleNamespace(role="admin")),
    )
    monkeypatch.setattr("app.api.v1.routes.ai_settings.audit", audit_mock)

    bad_url = client.put(
        "/api/v1/settings/ai",
        headers={"X-Workspace-ID": str(ws_id)},
        json={"llm_base_url": "ftp://evil.example.com"},
    )
    assert bad_url.status_code == 400

    ok_res = client.put(
        "/api/v1/settings/ai",
        headers={"X-Workspace-ID": str(ws_id)},
        json={
            "llm_provider": "openai_compatible",
            "llm_base_url": "http://localhost:8001/v1",
            "api_keys": {"openai_compatible": "local-secret"},
        },
    )
    assert ok_res.status_code == 200
    audit_mock.assert_called_once()
    audit_kwargs = audit_mock.call_args.kwargs
    assert audit_kwargs["action"] == "ai_settings.updated"
    assert audit_kwargs["updated_key_providers"] == ["openai_compatible"]
    assert "local-secret" not in str(audit_kwargs)


def test_validate_provider_base_url_blocks_ssrf_and_metadata() -> None:
    from app.core.errors import BadRequestError
    from app.services.ai_settings import validate_provider_base_url

    prod_settings = Settings(
        APP_ENV="production",
        OLLAMA_BASE_URL="http://ollama-internal:11434",
        OPENAI_COMPATIBLE_BASE_URL="http://vllm.local:8001/v1",
    )

    # Cloud metadata endpoints always rejected (even for ollama/openai_compatible)
    for meta_url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://[fe80::1]/v1",
    ):
        with pytest.raises(BadRequestError):
            validate_provider_base_url(meta_url, provider="ollama", settings=prod_settings)

    # Arbitrary private IP rejected even for openai_compatible
    with pytest.raises(BadRequestError):
        validate_provider_base_url("http://10.0.0.5:8080/v1", provider="openai_compatible", settings=prod_settings)

    # Internal host rejected for cloud providers like openai/anthropic
    with pytest.raises(BadRequestError):
        validate_provider_base_url("http://ollama-internal:11434", provider="openai", settings=prod_settings)

    # Configured local/internal host allowed for ollama & openai_compatible
    assert (
        validate_provider_base_url("http://ollama-internal:11434/", provider="ollama", settings=prod_settings)
        == "http://ollama-internal:11434"
    )
    assert (
        validate_provider_base_url("http://vllm.local:8001/v1/", provider="openai_compatible", settings=prod_settings)
        == "http://vllm.local:8001/v1"
    )

    # Public HTTPS proxy allowed for any provider
    assert (
        validate_provider_base_url("https://proxy.example.com/v1/", provider="openai", settings=prod_settings)
        == "https://proxy.example.com/v1"
    )
