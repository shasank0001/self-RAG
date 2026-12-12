from __future__ import annotations

import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from app.core.config import Settings
from app.core.crypto import CredentialCipherError, decrypt_secret_payload, encrypt_secret_payload
from app.models.memory_and_digest import DigestCadence
from app.services.connectors.base import ConnectorError
from app.services.connectors.web_crawler import validate_public_http_url, validate_public_http_url_async
from app.services.digests import _synthesize_digest_with_llm
from app.services.ingestion.embeddings import build_embedding_provider_from_values
from app.services.ingestion.errors import ExternalDependencyError
from app.services.memory_service import compute_memory_embedding
from app.services.storage import build_object_store


@pytest.mark.asyncio
async def test_compute_memory_embedding_uses_real_embedding_config_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class _FakeProvider:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            captured["texts"] = texts
            return [[0.25, 0.75]]

    def _fake_builder(*, provider_name: str, model_name: str, dimensions: int, settings: Settings):
        captured["provider_name"] = provider_name
        captured["model_name"] = model_name
        captured["dimensions"] = dimensions
        return _FakeProvider()

    monkeypatch.setattr("app.services.ingestion.embeddings.build_embedding_provider_from_values", _fake_builder)
    settings = Settings(OPENROUTER_API_KEY="or-test-key", OPENAI_API_KEY="oa-test-key")

    vec = await compute_memory_embedding("User prefers concise Rust answers", settings=settings)

    assert vec == [0.25, 0.75]
    assert captured["provider_name"] == "openrouter"
    assert isinstance(captured["model_name"], str) and captured["model_name"]
    assert captured["texts"] == ["User prefers concise Rust answers"]


@pytest.mark.asyncio
async def test_compute_memory_embedding_does_not_swallow_programming_errors() -> None:
    class _BrokenProvider:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            raise AttributeError("unexpected programming bug")

    with pytest.raises(AttributeError, match="unexpected programming bug"):
        await compute_memory_embedding("hello", embedding_provider=_BrokenProvider())


@pytest.mark.asyncio
async def test_digest_synthesis_constructs_real_llm_router_with_pipeline_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.router.llm_router import LLMRouter, RouterCallResult

    called: dict[str, object] = {}

    async def _fake_call_node(self, *, node_name: str, messages, timeout_ms: int | None = None, **kwargs):
        called["node_name"] = node_name
        called["pipeline_config"] = self._pipeline_config
        return RouterCallResult(
            provider="openrouter",
            model="test-model",
            content="## Executive Summary\nUpdated architecture [1].",
            raw_payload={},
            trace=[],
        )

    monkeypatch.setattr(LLMRouter, "call_node", _fake_call_node)
    item = SimpleNamespace(
        id=uuid4(),
        source_name="architecture.md",
        current_version=2,
        change_note="Added pgvector HNSW",
        raw_text="Hybrid search now uses HNSW.",
    )
    now = datetime.now(UTC)
    output = await _synthesize_digest_with_llm(
        schedule_name="Weekly Eng Digest",
        cadence=DigestCadence.WEEKLY,
        window_start=now - timedelta(days=7),
        window_end=now,
        items=[(item, "Platform")],
        excerpts_by_item={item.id: "Hybrid search now uses HNSW."},
        citations=[{"index": 1, "item_name": "architecture.md", "version": 2, "bin_title": "Platform"}],
        settings=Settings(OPENROUTER_API_KEY="or-test-key"),
    )

    assert output is not None
    assert "Updated architecture [1]." in output
    assert called["node_name"] == "answer_generator"
    assert called["pipeline_config"] is not None


def test_unknown_embedding_provider_fails_fast() -> None:
    with pytest.raises(ExternalDependencyError, match="Unsupported embedding provider"):
        build_embedding_provider_from_values(
            provider_name="opanai-typo",
            model_name="text-embedding-3-small",
            dimensions=1536,
            settings=Settings(),
        )


def test_unsupported_storage_backend_fails_fast() -> None:
    with pytest.raises(ValueError, match="Unsupported STORAGE_BACKEND"):
        build_object_store(Settings(STORAGE_BACKEND="gcs"))


def test_ssrf_dns_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        raise socket.gaierror("DNS lookup failed")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    with pytest.raises(ConnectorError, match="could not resolve"):
        validate_public_http_url("https://nonexistent.invalid/docs", resolve_dns=True)


@pytest.mark.asyncio
async def test_ssrf_async_dns_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    loop = asyncio.get_running_loop()

    async def _boom(*args, **kwargs):
        raise socket.gaierror("DNS lookup failed")

    monkeypatch.setattr(loop, "getaddrinfo", _boom)
    with pytest.raises(ConnectorError, match="could not resolve"):
        await validate_public_http_url_async("https://nonexistent.invalid/docs", resolve_dns=True)


def test_crypto_rejects_missing_key_on_non_local_host_and_supports_key_rotation() -> None:
    prod_like_settings = Settings(
        APP_ENV="development",
        API_BASE_URL="https://atlas.example.com",
        CONNECTOR_ENCRYPTION_KEY="",
    )
    with pytest.raises(CredentialCipherError, match="CONNECTOR_ENCRYPTION_KEY"):
        encrypt_secret_payload({"token": "secret"}, settings=prod_like_settings)

    old_key = Fernet.generate_key().decode("ascii")
    new_key = Fernet.generate_key().decode("ascii")
    ciphertext = encrypt_secret_payload({"token": "rotated-secret"}, key=old_key)

    rotated_settings = Settings(CONNECTOR_ENCRYPTION_KEY=f"{new_key},{old_key}")
    assert decrypt_secret_payload(ciphertext, settings=rotated_settings) == {"token": "rotated-secret"}
