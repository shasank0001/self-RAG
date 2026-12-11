from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from hashlib import sha256
import importlib
import logging
import threading
from typing import Any, Protocol
import warnings

import httpx

from app.core.config import Settings
from app.core.http_client import managed_http_client
from app.services.ingestion.errors import ExternalDependencyError

logger = logging.getLogger(__name__)
_FASTEMBED_MODEL_CACHE: dict[str, Any] = {}
_FASTEMBED_MODEL_LOCK = threading.Lock()
_TEST_ENVS = {"test", "testing"}
_NON_PROD_ENVS = {"test", "testing", "development", "dev", "local"}


class EmbeddingProvider(Protocol):
    model_name: str

    async def embed(self, texts: list[str]) -> list[list[float]]:
        ...


@dataclass(slots=True)
class DeterministicTestEmbeddingProvider:
    """Test-only SHA-256 deterministic vector generator (NOT semantic embeddings)."""

    model_name: str
    dimensions: int = 64

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            digest = sha256(text.encode("utf-8")).digest()
            buffer = digest
            while len(buffer) < self.dimensions:
                buffer += sha256(buffer).digest()
            vectors.append([((value / 255.0) * 2.0) - 1.0 for value in buffer[: self.dimensions]])
        await asyncio.sleep(0)
        return vectors


# Backward-compatible class alias for existing tests and imports.
DeterministicEmbeddingProvider = DeterministicTestEmbeddingProvider


def _load_fastembed_model(model_name: str) -> Any:
    with _FASTEMBED_MODEL_LOCK:
        if model_name in _FASTEMBED_MODEL_CACHE:
            return _FASTEMBED_MODEL_CACHE[model_name]
        try:
            fastembed_mod = importlib.import_module("fastembed")
            text_embedding_cls = fastembed_mod.TextEmbedding
        except ImportError as exc:
            raise ExternalDependencyError(
                stage="embed",
                message=(
                    "FastEmbed local embeddings require the optional 'local-models' dependency "
                    "(install with: pip install 'fastembed>=0.5.0' or uv sync --extra local-models)."
                ),
                retriable=False,
            ) from exc
        instance = text_embedding_cls(model_name=model_name)
        _FASTEMBED_MODEL_CACHE[model_name] = instance
        return instance


def _is_fastembed_available() -> bool:
    try:
        importlib.import_module("fastembed")
        return True
    except ImportError:
        return False


@dataclass(slots=True)
class FastEmbedEmbeddingProvider:
    """Real local ONNX CPU embedding provider backed by fastembed.TextEmbedding."""

    model_name: str = "BAAI/bge-base-en-v1.5"
    dimensions: int = 768

    def _embed_sync(self, texts: list[str]) -> list[list[float]]:
        model = _load_fastembed_model(self.model_name)
        raw_vectors = list(model.embed(texts))
        vectors: list[list[float]] = []
        for vec in raw_vectors:
            values = [float(v) for v in (vec.tolist() if hasattr(vec, "tolist") else vec)]
            vectors.append(values)
        return vectors

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            vectors = await asyncio.to_thread(self._embed_sync, texts)
        except ExternalDependencyError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ExternalDependencyError(
                stage="embed",
                message=f"FastEmbed inference failed for model {self.model_name!r}: {exc}",
                retriable=False,
            ) from exc
        validate_embedding_dimensions(
            vectors=vectors,
            expected_dimensions=self.dimensions,
            stage="embed",
        )
        return vectors


@dataclass(slots=True)
class OpenAIEmbeddingProvider:
    model_name: str
    provider_name: str
    api_key: str
    base_url: str = "https://api.openai.com/v1"
    extra_headers: dict[str, str] | None = None

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not self.api_key:
            raise ExternalDependencyError(
                stage="embed",
                message=f"{self.provider_name.upper()}_API_KEY is required",
                retriable=False,
            )

        async with managed_http_client(httpx.AsyncClient, timeout=30.0) as client:
            response = await client.post(
                f"{self.base_url.rstrip('/')}/embeddings",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    **(self.extra_headers or {}),
                },
                json={"model": self.model_name, "input": texts},
            )

        if response.status_code == 429 or response.status_code >= 500:
            raise ExternalDependencyError(
                stage="embed",
                message="Embedding provider rate limited" if response.status_code == 429 else "Embedding provider unavailable",
                retriable=True,
            )
        if response.status_code >= 400:
            raise ExternalDependencyError(stage="embed", message=response.text, retriable=False)

        payload = response.json()
        data = payload.get("data")
        if not isinstance(data, list):
            raise ExternalDependencyError(stage="embed", message="Invalid embedding response payload", retriable=True)

        vectors: list[list[float]] = []
        for row in data:
            if not isinstance(row, dict) or not isinstance(row.get("embedding"), list):
                raise ExternalDependencyError(stage="embed", message="Malformed embedding row", retriable=True)
            vectors.append([float(value) for value in row["embedding"]])
        return vectors


@dataclass(slots=True)
class OllamaEmbeddingProvider:
    model_name: str
    dimensions: int
    base_url: str = "http://localhost:11434"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        async with managed_http_client(httpx.AsyncClient, timeout=30.0) as client:
            response = await client.post(
                f"{self.base_url.rstrip('/')}/api/embed",
                json={
                    "model": self.model_name,
                    "input": texts,
                    "truncate": True,
                    "dimensions": self.dimensions,
                },
            )

        if response.status_code == 429 or response.status_code >= 500:
            raise ExternalDependencyError(
                stage="embed",
                message="Ollama rate limited" if response.status_code == 429 else "Ollama unavailable",
                retriable=True,
            )
        if response.status_code >= 400:
            raise ExternalDependencyError(stage="embed", message=response.text, retriable=False)

        payload = response.json()
        embeddings = payload.get("embeddings")
        if not isinstance(embeddings, list):
            raise ExternalDependencyError(stage="embed", message="Invalid Ollama embedding payload", retriable=True)

        vectors: list[list[float]] = []
        for row in embeddings:
            if not isinstance(row, list):
                raise ExternalDependencyError(stage="embed", message="Malformed Ollama embedding row", retriable=True)
            vectors.append([float(value) for value in row])
        return vectors


@dataclass(slots=True)
class RouterEmbeddingProvider:
    """Deprecated test-only hash embedder kept only for legacy test compatibility."""

    model_name: str
    dimensions: int = 64

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            digest = sha256(text.encode("utf-8")).digest()
            encoded = base64.b64encode(digest).decode("utf-8")
            buffer = encoded
            while len(buffer) < self.dimensions:
                buffer += base64.b64encode(sha256(buffer.encode("utf-8")).digest()).decode("utf-8")
            numbers = [ord(ch) for ch in buffer[: self.dimensions]]
            vectors.append([((value / 127.0) * 2.0) - 1.0 for value in numbers])
        await asyncio.sleep(0)
        return vectors


def validate_embedding_dimensions(
    *,
    vectors: list[list[float]],
    expected_dimensions: int,
    stage: str,
) -> None:
    if expected_dimensions <= 0:
        raise ExternalDependencyError(stage=stage, message="Expected embedding dimensions must be positive", retriable=False)

    for index, vector in enumerate(vectors):
        if len(vector) != expected_dimensions:
            raise ExternalDependencyError(
                stage=stage,
                message=(
                    f"Embedding vector at index {index} has {len(vector)} dimensions; "
                    f"expected {expected_dimensions}"
                ),
                retriable=False,
            )


def build_embedding_provider_from_values(
    *,
    provider_name: str,
    model_name: str,
    dimensions: int,
    settings: Settings,
) -> EmbeddingProvider:
    normalized_provider = provider_name.strip().lower()
    env_name = settings.app_env.strip().lower()

    if normalized_provider == "openai":
        return OpenAIEmbeddingProvider(
            model_name=model_name,
            provider_name="openai",
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
        )

    if normalized_provider == "openrouter":
        return OpenAIEmbeddingProvider(
            model_name=model_name,
            provider_name="openrouter",
            api_key=settings.openrouter_api_key,
            base_url=settings.openrouter_base_url,
            extra_headers={
                "HTTP-Referer": settings.api_base_url,
                "X-Title": settings.app_name,
            },
        )

    if normalized_provider == "ollama":
        return OllamaEmbeddingProvider(
            model_name=model_name,
            dimensions=dimensions,
            base_url=settings.ollama_base_url,
        )

    if normalized_provider == "fastembed":
        return FastEmbedEmbeddingProvider(model_name=model_name, dimensions=dimensions)

    if normalized_provider == "local":
        if _is_fastembed_available():
            return FastEmbedEmbeddingProvider(model_name=model_name, dimensions=dimensions)
        if env_name in _TEST_ENVS:
            warnings.warn(
                "Embedding provider 'local' without fastembed is deprecated; use 'fastembed' for real local "
                "embeddings or 'deterministic_test' in tests.",
                DeprecationWarning,
                stacklevel=2,
            )
            logger.warning("Deprecated embedding provider 'local' falling back to DeterministicTestEmbeddingProvider in test env")
            return DeterministicTestEmbeddingProvider(model_name=model_name, dimensions=dimensions)
        raise ExternalDependencyError(
            stage="embed",
            message=(
                "Embedding provider 'local' requires the optional 'fastembed' package (install extra 'local-models') "
                "or switch EMBEDDING_PROVIDER to 'ollama' / 'fastembed'. "
                "For non-semantic test vectors, explicitly set 'deterministic_test'."
            ),
            retriable=False,
        )

    if normalized_provider == "router":
        if env_name in _TEST_ENVS:
            warnings.warn(
                "Embedding provider 'router' is deprecated; use 'deterministic_test' in tests.",
                DeprecationWarning,
                stacklevel=2,
            )
            return RouterEmbeddingProvider(model_name=model_name, dimensions=dimensions)
        raise ExternalDependencyError(
            stage="embed",
            message=(
                "Deprecated hash embedding provider 'router' is only allowed in test environments. "
                "Use 'openai', 'openrouter', 'ollama', or 'fastembed'."
            ),
            retriable=False,
        )

    if normalized_provider in {"deterministic_test", "deterministic", "test"}:
        if env_name not in _NON_PROD_ENVS:
            logger.warning(
                "DeterministicTestEmbeddingProvider (%r) is non-semantic and should not be used in %r",
                normalized_provider,
                env_name,
            )
        return DeterministicTestEmbeddingProvider(model_name=model_name, dimensions=dimensions)

    raise ExternalDependencyError(
        stage="embed",
        message=f"Unsupported embedding provider: {provider_name!r}",
        retriable=False,
    )


def build_embedding_provider(settings: Settings) -> EmbeddingProvider:
    from app.core.pipeline_config import load_pipeline_config

    emb_cfg = load_pipeline_config(settings).embedding
    return build_embedding_provider_from_values(
        provider_name=emb_cfg.active_provider,
        model_name=emb_cfg.active_model,
        dimensions=emb_cfg.dimensions,
        settings=settings,
    )
