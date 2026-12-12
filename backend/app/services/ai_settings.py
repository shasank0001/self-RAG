from __future__ import annotations

import ipaddress
import logging
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.crypto import CredentialCipherError, decrypt_secret_payload, encrypt_secret_payload
from app.core.errors import BadRequestError
from app.core.pipeline_config import (
    DEFAULT_EMBEDDING_SPECS,
    DEFAULT_LLM_MODELS,
    DEFAULT_RERANKER_MODELS,
    LLMNodeConfig,
    SelfRagConfig,
    load_pipeline_config,
)
from app.models.ai_settings import AIProviderSettings

logger = logging.getLogger(__name__)

ALLOWED_LLM_PROVIDERS: frozenset[str] = frozenset(
    {"openrouter", "openai", "anthropic", "gemini", "cerebras", "ollama", "openai_compatible"}
)
ALLOWED_EMBEDDING_PROVIDERS: frozenset[str] = frozenset(
    {"openrouter", "openai", "ollama", "fastembed", "deterministic_test"}
)
ALLOWED_RERANKER_PROVIDERS: frozenset[str] = frozenset(
    {"none", "lexical", "cohere", "jina", "onnx", "flashrank"}
)
ALLOWED_VERIFICATION_MODES: frozenset[str] = frozenset({"fast", "balanced", "strict"})

API_KEY_PROVIDERS: tuple[str, ...] = (
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "cerebras",
    "cohere",
    "jina",
    "openai_compatible",
)

_PROVIDER_KEY_FIELD: dict[str, str] = {
    "openai": "openai_api_key",
    "anthropic": "anthropic_api_key",
    "gemini": "gemini_api_key",
    "openrouter": "openrouter_api_key",
    "cerebras": "cerebras_api_key",
    "cohere": "cohere_api_key",
    "jina": "jina_api_key",
    "openai_compatible": "openai_compatible_api_key",
}

_PROVIDER_BASE_URL_FIELD: dict[str, str] = {
    "openai": "openai_base_url",
    "anthropic": "anthropic_base_url",
    "gemini": "gemini_base_url",
    "openrouter": "openrouter_base_url",
    "cerebras": "cerebras_base_url",
    "ollama": "ollama_base_url",
    "openai_compatible": "openai_compatible_base_url",
}


_METADATA_HOSTS: frozenset[str] = frozenset(
    {"metadata.google.internal", "metadata.goog", "instance-data", "metadata"}
)
_INTERNAL_LOCAL_PROVIDERS: frozenset[str] = frozenset({"ollama", "openai_compatible"})


def _allowed_internal_provider_hosts(settings: Settings) -> set[str]:
    allowed: set[str] = set()
    for raw_url in (settings.ollama_base_url, settings.openai_compatible_base_url):
        parsed = urlparse((raw_url or "").strip())
        if parsed.hostname:
            allowed.add(parsed.hostname.strip().lower().rstrip("."))
    for host in (settings.a2a_allowed_internal_hosts or "").split(","):
        cleaned = host.strip().lower().rstrip(".")
        if cleaned:
            allowed.add(cleaned)
    if settings.app_env.strip().lower() in {"development", "dev", "local", "test"}:
        allowed.update({"localhost", "127.0.0.1", "::1", "ollama"})
    return allowed


def validate_provider_base_url(
    raw_url: str | None,
    *,
    provider: str | None = None,
    settings: Settings | None = None,
) -> str | None:
    if raw_url is None:
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise BadRequestError(
            code="invalid_base_url",
            message="Base URL must use http:// or https:// and include a valid hostname.",
        )
    if parsed.username or parsed.password:
        raise BadRequestError(
            code="invalid_base_url",
            message="Base URL must not embed credentials; use the API Keys section instead.",
        )

    host = parsed.hostname.strip().lower().rstrip(".")
    if host in _METADATA_HOSTS:
        raise BadRequestError(
            code="invalid_base_url",
            message="Base URL cannot target cloud metadata endpoints.",
        )

    resolved = settings or get_settings()
    normalized_provider = (provider or "").strip().lower()
    allowed_internal = _allowed_internal_provider_hosts(resolved)

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise BadRequestError(
                code="invalid_base_url",
                message="Base URL cannot target link-local, multicast, or unspecified IP addresses.",
            )
        if ip.is_private or ip.is_loopback or ip.is_reserved:
            if not (normalized_provider in _INTERNAL_LOCAL_PROVIDERS and host in allowed_internal):
                raise BadRequestError(
                    code="invalid_base_url",
                    message=(
                        "Base URL targeting a private or loopback IP is only permitted for allowlisted "
                        "ollama or openai_compatible endpoints."
                    ),
                )
    else:
        is_internal_name = (
            "." not in host
            or host == "localhost"
            or host.endswith((".local", ".internal", ".localhost"))
        )
        if is_internal_name:
            if not (normalized_provider in _INTERNAL_LOCAL_PROVIDERS and host in allowed_internal):
                raise BadRequestError(
                    code="invalid_base_url",
                    message=(
                        "Base URL targeting a local or internal hostname is only permitted for allowlisted "
                        "ollama or openai_compatible endpoints."
                    ),
                )

    return cleaned.rstrip("/")


async def get_ai_settings_record(
    session: AsyncSession,
    *,
    user_id: UUID,
    workspace_id: UUID | None,
) -> AIProviderSettings | None:
    if workspace_id is not None:
        stmt = select(AIProviderSettings).where(AIProviderSettings.workspace_id == workspace_id)
    else:
        stmt = select(AIProviderSettings).where(
            AIProviderSettings.user_id == user_id,
            AIProviderSettings.workspace_id.is_(None),
        )
    return await session.scalar(stmt)


def decrypt_stored_api_keys(
    record: AIProviderSettings | None,
    *,
    settings: Settings | None = None,
) -> dict[str, str]:
    if record is None or not record.encrypted_api_keys_json:
        return {}
    try:
        payload = decrypt_secret_payload(record.encrypted_api_keys_json, settings=settings or get_settings())
    except CredentialCipherError:
        logger.warning("Failed to decrypt stored AI provider API keys for settings %s", record.id)
        return {}
    result: dict[str, str] = {}
    for provider in API_KEY_PROVIDERS:
        val = payload.get(provider)
        if isinstance(val, str) and val.strip():
            result[provider] = val.strip()
    return result


def encrypt_api_keys_dict(
    keys: dict[str, str],
    *,
    settings: Settings | None = None,
) -> str | None:
    cleaned = {
        provider: value.strip()
        for provider, value in keys.items()
        if provider in _PROVIDER_KEY_FIELD and isinstance(value, str) and value.strip()
    }
    if not cleaned:
        return None
    return encrypt_secret_payload(cleaned, settings=settings or get_settings())


def build_key_presence_flags(
    stored_keys: dict[str, str],
    *,
    settings: Settings | None = None,
) -> tuple[dict[str, bool], dict[str, bool]]:
    resolved = settings or get_settings()
    configured = {provider: bool(stored_keys.get(provider)) for provider in API_KEY_PROVIDERS}
    env_present = {
        provider: bool(str(getattr(resolved, field_name, "") or "").strip())
        for provider, field_name in _PROVIDER_KEY_FIELD.items()
    }
    return configured, env_present


def apply_ai_settings_record(
    record: AIProviderSettings | None,
    *,
    base_settings: Settings | None = None,
    base_config: SelfRagConfig | None = None,
) -> tuple[Settings, SelfRagConfig, bool]:
    """Apply an AIProviderSettings row onto cloned Settings & SelfRagConfig objects."""
    settings = base_settings or get_settings()
    config = (base_config or load_pipeline_config(settings)).model_copy(deep=True)
    if record is None:
        return settings, config, False

    settings_updates: dict[str, Any] = {}
    stored_keys = decrypt_stored_api_keys(record, settings=settings)
    for provider, secret_value in stored_keys.items():
        field_name = _PROVIDER_KEY_FIELD.get(provider)
        if field_name:
            settings_updates[field_name] = secret_value

    effective_llm_provider = (
        record.llm_provider.strip().lower()
        if record.llm_provider and record.llm_provider.strip()
        else config.llm.nodes["answer_generator"].provider
    )
    if record.llm_base_url and record.llm_base_url.strip():
        base_url_field = _PROVIDER_BASE_URL_FIELD.get(effective_llm_provider)
        if base_url_field:
            settings_updates[base_url_field] = record.llm_base_url.strip().rstrip("/")

    effective_settings = settings.model_copy(update=settings_updates) if settings_updates else settings

    if record.llm_provider or record.llm_model:
        provider = effective_llm_provider
        model = (
            record.llm_model.strip()
            if record.llm_model and record.llm_model.strip()
            else DEFAULT_LLM_MODELS.get(provider, config.llm.nodes["answer_generator"].model)
        )
        config.llm.nodes = {
            node_name: LLMNodeConfig(provider=provider, model=model)
            for node_name in config.llm.nodes
        }
        config.llm.fallback_chain = [provider]
        config.llm.fallback_models = {**config.llm.fallback_models, provider: model}

    if record.embedding_provider or record.embedding_model or record.embedding_dimensions is not None:
        emb_provider = (
            record.embedding_provider.strip().lower()
            if record.embedding_provider and record.embedding_provider.strip()
            else config.embedding.active_provider
        )
        config.embedding.active_provider = emb_provider
        if record.embedding_model and record.embedding_model.strip():
            config.embedding.active_model = record.embedding_model.strip()
        elif record.embedding_provider:
            default_model, default_dims = DEFAULT_EMBEDDING_SPECS.get(
                emb_provider, (config.embedding.active_model, config.embedding.dimensions)
            )
            config.embedding.active_model = default_model
            if record.embedding_dimensions is None:
                config.embedding.dimensions = default_dims
        if record.embedding_dimensions is not None:
            config.embedding.dimensions = int(record.embedding_dimensions)

    if record.reranker_provider:
        rp = record.reranker_provider.strip().lower()
        if rp in ALLOWED_RERANKER_PROVIDERS:
            config.pipeline.retrieval.reranker_provider = rp  # type: ignore[assignment]
            config.pipeline.retrieval.reranker_enabled = rp != "none"
            if not record.reranker_model:
                config.pipeline.retrieval.reranker_model = DEFAULT_RERANKER_MODELS.get(
                    rp, config.pipeline.retrieval.reranker_model
                )
    if record.reranker_model and record.reranker_model.strip():
        config.pipeline.retrieval.reranker_model = record.reranker_model.strip()

    if record.default_verification_mode in ALLOWED_VERIFICATION_MODES:
        config.pipeline.default_verification_mode = record.default_verification_mode  # type: ignore[assignment]

    if record.retrieval_top_k is not None:
        top_k = max(1, min(50, int(record.retrieval_top_k)))
        config.pipeline.retrieval.top_k_per_namespace = top_k
        config.pipeline.retrieval.merged_top_n = max(top_k, config.pipeline.retrieval.merged_top_n)

    return effective_settings, config, True


async def resolve_effective_ai_config(
    session: AsyncSession,
    *,
    user_id: UUID,
    workspace_id: UUID | None,
    base_settings: Settings | None = None,
    base_config: SelfRagConfig | None = None,
) -> tuple[Settings, SelfRagConfig, bool]:
    record = await get_ai_settings_record(session, user_id=user_id, workspace_id=workspace_id)
    return apply_ai_settings_record(
        record,
        base_settings=base_settings,
        base_config=base_config,
    )
